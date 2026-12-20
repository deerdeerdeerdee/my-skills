"""Deterministic FFmpeg video composer: multi-clip + image-to-clip + voiceover + ducked BGM + SRT captions."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from media_forge_pkg.qa import IMAGE_EXTS, ffprobe_info, qa_video, require_bin

VIDEO_RATIOS: dict[str, tuple[int, int]] = {
    "16:9": (1920, 1080),
    "9:16": (1080, 1920),
    "1:1": (1080, 1080),
}


def _windows_creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _escape_ffmpeg_sub_path(path: Path) -> str:
    # FFmpeg subtitles filter requires forward slashes and escaped drive colon on Windows
    s = path.resolve().as_posix()
    return s.replace(":", r"\:").replace("'", r"\'")


def _normalize_clip_to_mp4(
    ffmpeg: str,
    src: Path,
    dest: Path,
    *,
    width: int,
    height: int,
    fps: int = 24,
    image_duration: float = 3.5,
    ken_burns: bool = True,
) -> None:
    is_image = src.suffix.lower() in IMAGE_EXTS
    flags = _windows_creationflags()
    if is_image:
        frames = max(12, int(round(image_duration * fps)))
        if ken_burns:
            # Gentle 5% slow zoom-in on a clean canvas preserving full content without cropping text
            vf = (
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=#f8f7f4,"
                f"zoompan=z='min(zoom+0.0005,1.05)':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={width}x{height}:fps={fps},"
                f"format=yuv420p"
            )
        else:
            vf = (
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=#f8f7f4,fps={fps},format=yuv420p"
            )
        cmd = [
            ffmpeg, "-y", "-loop", "1", "-i", str(src),
            "-t", f"{image_duration:.2f}",
            "-vf", vf,
            "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-an",
            str(dest),
        ]
    else:
        vf = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=#ffffff,"
            f"fps={fps},format=yuv420p"
        )
        cmd = [
            ffmpeg, "-y", "-i", str(src),
            "-vf", vf,
            "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-an",
            str(dest),
        ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=flags)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg normalize failed for {src.name}: {res.stderr[-400:]}")


def compose_video(
    *,
    inputs: list[Path],
    out_path: Path,
    ratio: str = "16:9",
    fps: int = 24,
    image_duration: float = 3.5,
    fit_audio: bool = True,
    audio_path: Path | None = None,
    bgm_path: Path | None = None,
    bgm_volume: float = 0.14,
    srt_path: Path | None = None,
    qa_sheet_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not inputs:
        raise ValueError("compose_video requires at least one input video or image.")
    if ratio not in VIDEO_RATIOS:
        raise ValueError(f"Unknown ratio '{ratio}'. Choices: {sorted(VIDEO_RATIOS)}")
    width, height = VIDEO_RATIOS[ratio]

    if dry_run:
        return {
            "dry_run": True,
            "inputs": [str(p) for p in inputs],
            "ratio": ratio,
            "resolution": f"{width}x{height}",
            "fps": fps,
            "image_duration": image_duration,
            "fit_audio": fit_audio,
            "audio": str(audio_path) if audio_path else None,
            "bgm": str(bgm_path) if bgm_path else None,
            "srt": str(srt_path) if srt_path else None,
            "out_path": str(out_path),
        }

    ffmpeg = require_bin("ffmpeg")
    flags = _windows_creationflags()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Auto-stretch static image durations so voiceover narration is never cut off mid-sentence
    eff_img_dur = image_duration
    if fit_audio and audio_path and audio_path.exists():
        img_inputs = [p for p in inputs if p.suffix.lower() in IMAGE_EXTS]
        vid_inputs = [p for p in inputs if p.suffix.lower() not in IMAGE_EXTS]
        if img_inputs:
            try:
                audio_dur = float(ffprobe_info(audio_path).get("duration_sec") or 0.0)
                vid_dur = sum(float(ffprobe_info(v).get("duration_sec") or 0.0) for v in vid_inputs)
                needed_for_imgs = max(0.0, (audio_dur + 0.6) - vid_dur)
                if needed_for_imgs > len(img_inputs) * image_duration:
                    eff_img_dur = round(needed_for_imgs / len(img_inputs), 2)
            except Exception:
                pass

    with tempfile.TemporaryDirectory(prefix="mf_compose_") as td:
        td_path = Path(td)
        norm_clips: list[Path] = []
        for idx, src in enumerate(inputs):
            if not src.exists():
                raise FileNotFoundError(f"Input asset not found: {src}")
            norm = td_path / f"clip_{idx:02d}.mp4"
            # Disable zoompan on spec/endcard slates so crisp text stays razor-sharp
            is_card = any(k in src.stem.lower() for k in ("card", "slate", "end", "spec", "title"))
            _normalize_clip_to_mp4(
                ffmpeg, src, norm, width=width, height=height, fps=fps,
                image_duration=eff_img_dur, ken_burns=not is_card,
            )
            norm_clips.append(norm)

        concat_txt = td_path / "concat.txt"
        concat_txt.write_text(
            "\n".join(f"file '{c.as_posix()}'" for c in norm_clips) + "\n",
            encoding="utf-8",
        )
        merged_video = td_path / "merged.mp4"
        res_cat = subprocess.run(
            [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(merged_video)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=flags,
        )
        if res_cat.returncode != 0:
            raise RuntimeError(f"FFmpeg concat failed: {res_cat.stderr[-400:]}")

        vid_meta = ffprobe_info(merged_video)
        total_dur = max(1.0, float(vid_meta["duration_sec"]))

        # Optional subtitles burn-in + audio/BGM mux
        cmd = [ffmpeg, "-y", "-i", str(merged_video)]
        audio_idx: int | None = None
        bgm_idx: int | None = None
        next_idx = 1
        if audio_path and audio_path.exists():
            cmd.extend(["-i", str(audio_path)])
            audio_idx = next_idx
            next_idx += 1
        if bgm_path and bgm_path.exists():
            cmd.extend(["-stream_loop", "-1", "-i", str(bgm_path)])
            bgm_idx = next_idx
            next_idx += 1

        vf_parts: list[str] = []
        if srt_path and srt_path.exists():
            esc = _escape_ffmpeg_sub_path(srt_path)
            style = "FontName=Segoe UI,FontSize=15,PrimaryColour=&H00FFFFFF,BackColour=&HB014181F,BorderStyle=4,Outline=0,Shadow=0,MarginV=16"
            vf_parts.append(f"subtitles='{esc}':force_style='{style}'")

        filter_complex: list[str] = []
        if audio_idx is not None and bgm_idx is not None:
            fade_start = max(0.0, total_dur - 1.2)
            filter_complex.append(
                f"[{bgm_idx}:a]volume={bgm_volume:.3f},afade=t=out:st={fade_start:.2f}:d=1.2[bgm];"
                f"[{audio_idx}:a][bgm]amix=inputs=2:duration=first:dropout_transition=2[aout]"
            )
            map_audio = ["-map", "[aout]"]
        elif audio_idx is not None:
            map_audio = ["-map", f"{audio_idx}:a"]
        elif bgm_idx is not None:
            fade_start = max(0.0, total_dur - 1.2)
            filter_complex.append(f"[{bgm_idx}:a]volume={bgm_volume:.3f},afade=t=out:st={fade_start:.2f}:d=1.2[aout]")
            map_audio = ["-map", "[aout]"]
        else:
            map_audio = []

        if vf_parts:
            cmd.extend(["-vf", ",".join(vf_parts)])
        if filter_complex:
            cmd.extend(["-filter_complex", ";".join(filter_complex)])

        cmd.extend(["-map", "0:v"])
        cmd.extend(map_audio)
        cmd.extend(["-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p"])
        if map_audio:
            cmd.extend(["-c:a", "aac", "-b:a", "192k", "-t", f"{total_dur:.2f}"])
        cmd.extend(["-movflags", "+faststart", str(out_path)])

        res_fin = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=flags)
        if res_fin.returncode != 0:
            raise RuntimeError(f"FFmpeg final mux failed: {res_fin.stderr[-500:]}")

    qa_res = qa_video(out_path, out_sheet_path=qa_sheet_path)
    return {
        "output_path": str(out_path),
        "ratio": ratio,
        "resolution": f"{width}x{height}",
        "clip_count": len(inputs),
        "has_voiceover": audio_path is not None and audio_path.exists(),
        "has_bgm": bgm_path is not None and bgm_path.exists(),
        "has_subtitles": srt_path is not None and srt_path.exists(),
        "qa": qa_res,
    }

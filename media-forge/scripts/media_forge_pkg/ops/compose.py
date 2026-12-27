"""Clean FFmpeg multi-clip composer (no Python sine-wave synth; uses optional static CC0 audio beds)."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from typing import Any

from media_forge_pkg.providers.base import windows_creationflags
from media_forge_pkg.qa.l1_image import IMAGE_EXTS
from media_forge_pkg.qa.l1_video import ffprobe_info, qa_video_l1, require_bin
from media_forge_pkg.qa.sheets import make_video_contact_sheet

VIDEO_RATIOS: dict[str, tuple[int, int]] = {
    "16:9": (1920, 1080),
    "9:16": (1080, 1920),
    "1:1": (1080, 1080),
}


def _scale_crop_filter(width: int, height: int, crop_mode: str, strip_corner_badge: bool) -> str:
    parts: list[str] = []
    if strip_corner_badge:
        parts.append("crop=iw*0.91:ih*0.91:iw*0.045:ih*0.075")
    if crop_mode.startswith("cover"):
        x_factor = 0.18 if ":left" in crop_mode else (0.82 if ":right" in crop_mode else 0.5)
        parts.append(f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos")
        parts.append(f"crop={width}:{height}:(iw-{width})*{x_factor:.2f}:(ih-{height})/2")
    else:
        parts.append(f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos")
        parts.append(f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=#f2f5f6")
    return ",".join(parts)


def _normalize_clip(
    ffmpeg: str, src: Path, dest: Path, *, width: int, height: int, fps: int,
    image_duration: float, crop_mode: str, strip_badge: bool, sharpen: bool,
    overlay_png: Path | None, trim_spec: str | None,
) -> float:
    is_img = src.suffix.lower() in IMAGE_EXTS
    sharp_f = ",unsharp=5:5:0.35:3:3:0.0,eq=contrast=1.03:saturation=1.03" if sharpen else ""
    crf = "18" if sharpen else "20"

    if is_img:
        frames = max(12, int(round(image_duration * fps)))
        sc = _scale_crop_filter(width, height, crop_mode, False)
        vf = f"{sc},zoompan=z='min(zoom+0.0005,1.05)':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={width}x{height}:fps={fps}{sharp_f}"
        base_cmd = [ffmpeg, "-y", "-loop", "1", "-t", f"{image_duration:.2f}", "-i", str(src)]
        clip_dur = image_duration
    else:
        trim_f = ""
        clip_dur = float(ffprobe_info(src).get("duration_sec") or 0.0)
        if trim_spec and ":" in trim_spec:
            s_raw, e_raw = trim_spec.split(":", 1)
            t_start = float(s_raw) if s_raw else 0.0
            t_end = float(e_raw) if e_raw else clip_dur
            trim_f = f"trim=start={t_start:.3f}:end={t_end:.3f},setpts=PTS-STARTPTS,"
            clip_dur = max(0.3, t_end - t_start)
        vf = f"{trim_f}{_scale_crop_filter(width, height, crop_mode, strip_badge)},fps={fps}{sharp_f}"
        base_cmd = [ffmpeg, "-y", "-i", str(src)]

    if overlay_png and overlay_png.exists():
        fade_st = max(0.3, clip_dur - 0.5)
        fc = (
            f"[0:v]{vf},format=rgba[base];"
            f"[1:v]scale={width}:{height}:flags=lanczos,format=rgba,"
            f"fade=t=in:st=0.25:d=0.35:alpha=1,fade=t=out:st={fade_st:.2f}:d=0.35:alpha=1[ov];"
            f"[base][ov]overlay=0:0:shortest=1,format=yuv420p[vout]"
        )
        cmd = [*base_cmd, "-loop", "1", "-t", f"{clip_dur:.2f}", "-i", str(overlay_png), "-filter_complex", fc, "-map", "[vout]", "-c:v", "libx264", "-preset", "medium", "-crf", crf, "-an", str(dest)]
    else:
        cmd = [*base_cmd, "-vf", f"{vf},format=yuv420p", "-c:v", "libx264", "-preset", "medium", "-crf", crf, "-an", str(dest)]

    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=windows_creationflags())
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg normalize failed ({src.name}): {res.stderr[-360:]}")
    return float(ffprobe_info(dest).get("duration_sec") or clip_dur)


def resolve_audio_bed(bgm: str | None, home_dir: Path) -> Path | None:
    """Resolve explicit audio file path or static CC0 bed name from ~/.media-forge/audio-beds/."""
    if not bgm:
        return None
    p = Path(bgm)
    if p.exists():
        return p.resolve()
    beds_dir = home_dir / "audio-beds"
    for ext in ("", ".mp3", ".wav", ".m4a", ".aac"):
        cand = beds_dir / f"{bgm}{ext}"
        if cand.is_file():
            return cand.resolve()
    raise FileNotFoundError(f"Audio bed '{bgm}' not found as file or inside {beds_dir}")


def compose_video(
    *,
    inputs: list[Path],
    out_path: Path,
    ratio: str = "16:9",
    fps: int = 30,
    image_duration: float = 3.5,
    audio_path: Path | None = None,
    bgm_path: Path | None = None,
    bgm_volume: float = 0.14,
    crop_mode: str = "cover",
    strip_corner_badge: bool = False,
    badged_names: set[str] | None = None,
    sharpen: bool = False,
    crossfade: float = 0.0,
    overlay_pngs: list[Path | None] | None = None,
    trim_specs: list[str | None] | None = None,
    qa_sheet_path: Path | None = None,
    motion_audio: str = "dynamic_social",
    dry_run: bool = False,
) -> dict[str, Any]:
    if not inputs:
        raise ValueError("compose_video requires at least one input asset.")
    if ratio not in VIDEO_RATIOS:
        raise ValueError(f"Unknown ratio '{ratio}'. Choices: {sorted(VIDEO_RATIOS)}")
    width, height = VIDEO_RATIOS[ratio]
    badged = badged_names or set()
    per_clip_strip = [
        False if src.suffix.lower() in IMAGE_EXTS else (strip_corner_badge or src.name in badged or str(src.resolve()) in badged)
        for src in inputs
    ]

    if dry_run:
        return {
            "dry_run": True, "inputs": [str(p) for p in inputs], "ratio": ratio,
            "resolution": f"{width}x{height}", "fps": fps, "crop_mode": crop_mode,
            "per_clip_strip_badge": per_clip_strip, "crossfade": crossfade, "sharpen": sharpen,
            "out_path": str(out_path),
        }

    ffmpeg = require_bin("ffmpeg")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    real_sec = static_sec = 0.0

    with tempfile.TemporaryDirectory(prefix="mf_compose_") as td:
        td_path = Path(td)
        norm_clips: list[tuple[Path, float]] = []
        for idx, src in enumerate(inputs):
            if not src.exists():
                raise FileNotFoundError(f"Input asset not found: {src}")
            norm = td_path / f"clip_{idx:02d}.mp4"
            ov = overlay_pngs[idx] if (overlay_pngs and idx < len(overlay_pngs)) else None
            ts = trim_specs[idx] if (trim_specs and idx < len(trim_specs)) else None
            cdur = _normalize_clip(
                ffmpeg, src, norm, width=width, height=height, fps=fps, image_duration=image_duration,
                crop_mode=crop_mode, strip_badge=per_clip_strip[idx], sharpen=sharpen, overlay_png=ov, trim_spec=ts,
            )
            norm_clips.append((norm, cdur))
            if src.suffix.lower() in IMAGE_EXTS:
                static_sec += cdur
            else:
                real_sec += cdur

        merged = td_path / "merged.mp4"
        if crossfade > 0.0 and len(norm_clips) > 1:
            cmd_m = [ffmpeg, "-y"]
            for cpath, _ in norm_clips:
                cmd_m.extend(["-i", str(cpath)])
            fc_parts: list[str] = []
            offset = norm_clips[0][1] - crossfade
            prev = "[0:v]"
            for i in range(1, len(norm_clips)):
                nxt = f"[{i}:v]"
                lbl = "[vout]" if i == len(norm_clips) - 1 else f"[x{i}]"
                fc_parts.append(f"{prev}{nxt}xfade=transition=fade:duration={crossfade:.2f}:offset={max(0.1, offset):.2f}{lbl}")
                offset += norm_clips[i][1] - crossfade
                prev = lbl
            cmd_m.extend(["-filter_complex", ";".join(fc_parts), "-map", "[vout]", "-c:v", "libx264", "-preset", "medium", "-crf", "18" if sharpen else "20", "-pix_fmt", "yuv420p", str(merged)])
        else:
            concat_txt = td_path / "concat.txt"
            concat_txt.write_text("\n".join(f"file '{c.as_posix()}'" for c, _ in norm_clips) + "\n", encoding="utf-8")
            cmd_m = [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(merged)]

        res_m = subprocess.run(cmd_m, capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=windows_creationflags())
        if res_m.returncode != 0:
            raise RuntimeError(f"FFmpeg merge failed: {res_m.stderr[-360:]}")

        total_dur = max(1.0, float(ffprobe_info(merged)["duration_sec"]))
        cmd = [ffmpeg, "-y", "-i", str(merged)]
        a_idx = b_idx = None
        nxt_idx = 1
        if audio_path and audio_path.exists():
            cmd.extend(["-i", str(audio_path)])
            a_idx, nxt_idx = nxt_idx, nxt_idx + 1
        if bgm_path and bgm_path.exists():
            cmd.extend(["-stream_loop", "-1", "-i", str(bgm_path)])
            b_idx, nxt_idx = nxt_idx, nxt_idx + 1

        fc_audio: list[str] = []
        map_audio: list[str] = []
        fade_st = max(0.0, total_dur - 1.2)
        if a_idx is not None and b_idx is not None:
            fc_audio.append(f"[{b_idx}:a]volume={bgm_volume:.3f},afade=t=out:st={fade_st:.2f}:d=1.2[bgm];[{a_idx}:a][bgm]amix=inputs=2:duration=first[aout]")
            map_audio = ["-map", "[aout]"]
        elif a_idx is not None:
            map_audio = ["-map", f"{a_idx}:a"]
        elif b_idx is not None:
            fc_audio.append(f"[{b_idx}:a]volume={bgm_volume:.3f},afade=t=out:st={fade_st:.2f}:d=1.2[aout]")
            map_audio = ["-map", "[aout]"]

        if fc_audio:
            cmd.extend(["-filter_complex", ";".join(fc_audio)])
        cmd.extend(["-map", "0:v", *map_audio, "-c:v", "libx264", "-preset", "medium", "-crf", "18" if sharpen else "20", "-pix_fmt", "yuv420p"])
        if map_audio:
            cmd.extend(["-c:a", "aac", "-b:a", "192k", "-t", f"{total_dur:.2f}"])
        cmd.extend(["-movflags", "+faststart", str(out_path)])
        res_f = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=windows_creationflags())
        if res_f.returncode != 0:
            raise RuntimeError(f"FFmpeg final mux failed: {res_f.stderr[-400:]}")

    src_motion = round(real_sec / max(0.01, real_sec + static_sec), 3)
    qa = qa_video_l1(out_path, motion_audio=motion_audio, source_motion_ratio=src_motion, require_web_compat=True)
    sheet = make_video_contact_sheet(out_path, qa_sheet_path) if qa_sheet_path else None
    return {"output_path": str(out_path), "resolution": f"{width}x{height}", "source_motion_ratio": src_motion, "qa": qa, "sheet": sheet}

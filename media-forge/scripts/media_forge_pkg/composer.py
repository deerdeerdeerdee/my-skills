"""Deterministic FFmpeg video composer + modular transparent overlays & ambient audio primitives."""

from __future__ import annotations

import html
import json
import math
import os
import struct
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any

from media_forge_pkg.cards import find_headless_browser
from media_forge_pkg.qa import IMAGE_EXTS, ffprobe_info, qa_video, require_bin

VIDEO_RATIOS: dict[str, tuple[int, int]] = {
    "16:9": (1920, 1080),
    "9:16": (1080, 1920),
    "1:1": (1080, 1080),
}

OVERLAY_STYLES = ("minimal", "industrial", "raw-tag")
AUDIO_BED_MOODS = ("horology", "industrial", "minimal")


def _windows_creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _escape_ffmpeg_sub_path(path: Path) -> str:
    s = path.resolve().as_posix()
    return s.replace(":", r"\:").replace("'", r"\'")


def render_editorial_overlay(
    *,
    title: str,
    out_path: Path,
    subtitle: str = "",
    eyebrow: str = "",
    cta: str = "",
    style: str = "minimal",
    position: str = "bottom-left",
    ratio: str = "16:9",
    browser_bin: str | None = None,
) -> dict[str, Any]:
    """Render a transparent-background PNG editorial title overlay via headless Edge/Chrome."""
    if style not in OVERLAY_STYLES:
        raise ValueError(f"Unknown overlay style '{style}'. Choices: {OVERLAY_STYLES}")
    if ratio not in VIDEO_RATIOS:
        raise ValueError(f"Unknown ratio '{ratio}'. Choices: {sorted(VIDEO_RATIOS)}")
    width, height = VIDEO_RATIOS[ratio]
    browser = find_headless_browser() if browser_bin is None else (browser_bin or None)
    if not browser:
        raise RuntimeError("Headless Edge/Chrome browser required for transparent editorial overlays.")

    accent = {"minimal": "#D4AF6A", "industrial": "#38BDF8", "raw-tag": "#E2E8F0"}[style]
    is_vert = height > width
    title_sz = 56 if is_vert else 46
    sub_sz = 28 if is_vert else 23
    eye_sz = 21 if is_vert else 16

    if style == "raw-tag":
        block = (
            f'<div style="position:absolute;left:48px;bottom:48px;background:rgba(15,18,24,0.72);'
            f'border-left:4px solid {accent};padding:14px 22px;border-radius:4px;max-width:78%;">'
            f'<div style="font-size:{title_sz - 14}px;font-weight:600;color:#fff;">{html.escape(title)}</div>'
            + (
                f'<div style="font-size:{sub_sz - 4}px;color:rgba(240,244,248,0.88);margin-top:4px;">{html.escape(subtitle)}</div>'
                if subtitle
                else ""
            )
            + "</div>"
        )
    else:
        scrim = {
            "bottom-left": '<div style="position:absolute;left:0;right:0;bottom:0;height:36%;background:linear-gradient(to top,rgba(10,12,16,0.74) 0%,rgba(10,12,16,0.30) 56%,rgba(10,12,16,0) 100%);"></div>',
            "top-right": '<div style="position:absolute;top:0;right:0;bottom:0;width:58%;background:linear-gradient(to left,rgba(10,12,16,0.78) 0%,rgba(10,12,16,0.34) 58%,rgba(10,12,16,0) 100%);"></div>',
            "top": '<div style="position:absolute;top:0;left:0;right:0;height:44%;background:linear-gradient(to bottom,rgba(10,12,16,0.78) 0%,rgba(10,12,16,0.32) 62%,rgba(10,12,16,0) 100%);"></div>',
            "bottom": '<div style="position:absolute;left:0;right:0;bottom:0;height:36%;background:linear-gradient(to top,rgba(10,12,16,0.76) 0%,rgba(10,12,16,0.30) 58%,rgba(10,12,16,0) 100%);"></div>',
        }.get(position, "")

        pos_css = {
            "bottom-left": f"left:64px;bottom:{160 if is_vert else 56}px;right:64px;align-items:flex-start;text-align:left;",
            "bottom": f"left:64px;bottom:{160 if is_vert else 56}px;right:64px;align-items:flex-start;text-align:left;",
            "top-right": "right:72px;top:27%;width:600px;align-items:flex-end;text-align:right;",
            "top": "left:64px;right:64px;top:14%;align-items:flex-start;text-align:left;",
        }.get(position, "left:64px;bottom:56px;align-items:flex-start;text-align:left;")

        rule_html = f'<div style="width:44px;height:3px;background:{accent};border-radius:2px;"></div>'
        eye_html = (
            f'<div style="font-size:{eye_sz}px;font-weight:600;letter-spacing:0.20em;color:{accent};'
            f'text-transform:uppercase;text-shadow:0 2px 10px rgba(0,0,0,0.68);">{html.escape(eyebrow)}</div>'
            if eyebrow
            else ""
        )
        title_html = (
            f'<div style="font-size:{title_sz}px;font-weight:700;line-height:1.12;letter-spacing:-0.015em;'
            f'color:#FFFFFF;text-shadow:0 4px 18px rgba(0,0,0,0.72);">{html.escape(title)}</div>'
        )
        sub_html = (
            f'<div style="font-size:{sub_sz}px;font-weight:400;line-height:1.35;color:rgba(242,245,248,0.92);'
            f'text-shadow:0 2px 12px rgba(0,0,0,0.72);">{html.escape(subtitle)}</div>'
            if subtitle
            else ""
        )
        cta_html = (
            f'<div style="margin-top:8px;padding:10px 22px;border:1.5px solid {accent};border-radius:6px;'
            f'background:rgba(14,17,22,0.56);font-size:{eye_sz + 3}px;font-weight:600;letter-spacing:0.10em;'
            f'color:#FFFFFF;text-transform:uppercase;">{html.escape(cta)}</div>'
            if cta
            else ""
        )
        block = (
            f"{scrim}"
            f'<div style="position:absolute;display:flex;flex-direction:column;gap:10px;{pos_css}">'
            f"{rule_html}{eye_html}{title_html}{sub_html}{cta_html}</div>"
        )

    doc = (
        f"<!doctype html><html><head><meta charset='utf-8'><style>"
        f"*{{box-sizing:border-box;margin:0;padding:0;}}"
        f"html,body{{width:{width}px;height:{height}px;background:transparent!important;overflow:hidden;"
        f"font-family:'Segoe UI',-apple-system,BlinkMacSystemFont,'Helvetica Neue',Arial,sans-serif;}}"
        f"</style></head><body>{block}</body></html>"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mf_ov_") as td:
        hf = Path(td) / "overlay.html"
        hf.write_text(doc, encoding="utf-8")
        ud = Path(td) / "profile"
        cmd = [
            browser, "--headless=new", "--disable-gpu", "--no-first-run",
            f"--user-data-dir={ud}",
            f"--window-size={width},{height}",
            "--default-background-color=00000000",
            "--hide-scrollbars",
            f"--screenshot={out_path}",
            hf.as_uri(),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, creationflags=_windows_creationflags(), timeout=30)
        if res.returncode != 0 or not out_path.exists():
            raise RuntimeError(f"Overlay render failed: {res.stderr[-300:]}")
    return {"output_path": str(out_path), "style": style, "position": position, "resolution": f"{width}x{height}"}


def generate_ambient_bed(
    *,
    out_path: Path,
    duration_sec: float = 15.0,
    mood: str = "minimal",
) -> dict[str, Any]:
    """Generate a clean, subtle, zero-dependency procedural ambient audio bed mastered via FFmpeg."""
    if mood not in AUDIO_BED_MOODS:
        raise ValueError(f"Unknown mood '{mood}'. Choices: {AUDIO_BED_MOODS}")
    ffmpeg = require_bin("ffmpeg")
    sr = 48000
    dur = max(3.0, float(duration_sec))
    n = int(sr * dur)
    seg = dur / 4.0
    chord_sets = {
        "horology": [
            [146.83, 220.00, 261.63, 329.63, 349.23],
            [116.54, 174.61, 220.00, 293.66, 349.23],
            [98.00, 146.83, 196.00, 233.08, 293.66],
            [110.00, 164.81, 220.00, 293.66, 329.63],
        ],
        "industrial": [
            [110.00, 164.81, 220.00, 261.63],
            [98.00, 146.83, 196.00, 246.94],
            [87.31, 130.81, 174.61, 220.00],
            [110.00, 164.81, 220.00, 293.66],
        ],
        "minimal": [
            [130.81, 196.00, 246.94, 293.66],
            [110.00, 164.81, 220.00, 261.63],
            [87.31, 130.81, 174.61, 220.00],
            [98.00, 146.83, 196.00, 246.94],
        ],
    }[mood]

    buf = bytearray(n * 4)
    for i in range(n):
        t = i / sr
        env = min(1.0, t / 0.5) * min(1.0, max(0.0, (dur - t) / 1.0))
        ci = min(3, int(t / seg))
        lt = t - ci * seg
        c_env = min(1.0, lt / 0.2) * (0.74 + 0.26 * math.exp(-max(0.0, lt - 0.2) * 0.9))
        freqs = chord_sets[ci]
        sl = 0.0
        sr_v = 0.0
        for idx, f in enumerate(freqs):
            w1 = math.sin(2 * math.pi * f * t)
            w2 = 0.16 * math.sin(2 * math.pi * (f * 2.0) * t) * math.exp(-lt * 1.6)
            pan = (idx - len(freqs) / 2.0) * 0.10
            sl += (w1 + w2) * (0.5 - pan) * c_env * 0.09
            sr_v += (w1 + w2) * (0.5 + pan) * c_env * 0.09

        # Soft pulse
        beat_step = 0.50 if mood == "industrial" else 0.95
        bt = t % beat_step
        if bt < 0.16:
            kf = 56.0 + 44.0 * math.exp(-bt * 34.0)
            kick = math.sin(2 * math.pi * kf * bt) * math.exp(-bt * 19.0) * (0.16 if mood == "industrial" else 0.13)
            sl += kick
            sr_v += kick

        # Subtle watch escapement tick for horology mood
        if mood == "horology":
            tidx = int(t / 0.2375)
            tt = t - tidx * 0.2375
            if tt < 0.012:
                tf = 3400.0 if (tidx % 2 == 0) else 2850.0
                tick = math.sin(2 * math.pi * tf * tt) * math.exp(-tt * 380.0) * 0.042
                sl += tick
                sr_v += tick

        sl = max(-0.95, min(0.95, sl * env))
        sr_v = max(-0.95, min(0.95, sr_v * env))
        struct.pack_into("<hh", buf, i * 4, int(sl * 32767), int(sr_v * 32767))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mf_bed_") as td:
        raw_wav = Path(td) / "raw.wav"
        with wave.open(str(raw_wav), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(buf)
        codec_args = ["-c:a", "pcm_s16le"] if out_path.suffix.lower() == ".wav" else ["-c:a", "aac", "-b:a", "192k"]
        cmd = [
            ffmpeg, "-y", "-i", str(raw_wav),
            "-af", "highpass=f=35,lowpass=f=6500,aecho=0.8:0.75:45|90:0.16|0.10,loudnorm=I=-17:TP=-2:LRA=9",
            *codec_args, str(out_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, creationflags=_windows_creationflags())
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg ambient bed mastering failed: {res.stderr[-300:]}")
    return {"output_path": str(out_path), "mood": mood, "duration_sec": round(dur, 2)}


def _build_scale_crop_filter(width: int, height: int, crop_mode: str, strip_corner_badge: bool) -> str:
    parts: list[str] = []
    if strip_corner_badge:
        # Clean 7.5% top / 4.5% horizontal safe trim removes platform corner stamps (e.g. top-left AI生成)
        parts.append("crop=iw*0.91:ih*0.91:iw*0.045:ih*0.075")
    if crop_mode.startswith("cover"):
        x_factor = 0.5
        if ":" in crop_mode:
            align = crop_mode.split(":", 1)[1].strip().lower()
            if align == "left":
                x_factor = 0.18
            elif align == "right":
                x_factor = 0.82
        parts.append(f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos")
        parts.append(f"crop={width}:{height}:(iw-{width})*{x_factor:.2f}:(ih-{height})/2")
    else:
        parts.append(f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos")
        parts.append(f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=#f8f7f4")
    return ",".join(parts)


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
    crop_mode: str = "pad",
    strip_corner_badge: bool = False,
    sharpen: bool = False,
    overlay_png: Path | None = None,
    trim_spec: str | None = None,
) -> float:
    is_image = src.suffix.lower() in IMAGE_EXTS
    flags = _windows_creationflags()
    sharp_f = ",unsharp=5:5:0.35:3:3:0.0,eq=contrast=1.03:saturation=1.03" if sharpen else ""
    crf = "18" if sharpen else "20"

    if is_image:
        frames = max(12, int(round(image_duration * fps)))
        base_sc = _build_scale_crop_filter(width, height, crop_mode, strip_corner_badge=False)
        if ken_burns:
            vf = (
                f"{base_sc},"
                f"zoompan=z='min(zoom+0.0005,1.05)':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={width}x{height}:fps={fps}"
                f"{sharp_f}"
            )
        else:
            vf = f"{base_sc},fps={fps}{sharp_f}"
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
        base_sc = _build_scale_crop_filter(width, height, crop_mode, strip_corner_badge=strip_corner_badge)
        vf = f"{trim_f}{base_sc},fps={fps}{sharp_f}"
        base_cmd = [ffmpeg, "-y", "-i", str(src)]

    if overlay_png and overlay_png.exists():
        fade_out_st = max(0.3, clip_dur - 0.55)
        fc = (
            f"[0:v]{vf},format=rgba[base];"
            f"[1:v]scale={width}:{height}:flags=lanczos,format=rgba,"
            f"fade=t=in:st=0.25:d=0.40:alpha=1,fade=t=out:st={fade_out_st:.2f}:d=0.35:alpha=1[ov];"
            f"[base][ov]overlay=0:0:shortest=1,format=yuv420p[vout]"
        )
        cmd = [
            *base_cmd, "-loop", "1", "-t", f"{clip_dur:.2f}", "-i", str(overlay_png),
            "-filter_complex", fc, "-map", "[vout]",
            "-c:v", "libx264", "-preset", "medium", "-crf", crf, "-an", str(dest),
        ]
    else:
        cmd = [
            *base_cmd, "-vf", f"{vf},format=yuv420p",
            "-c:v", "libx264", "-preset", "medium", "-crf", crf, "-an", str(dest),
        ]

    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=flags)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg normalize failed for {src.name}: {res.stderr[-400:]}")
    return float(ffprobe_info(dest).get("duration_sec") or clip_dur)


def compose_video(
    *,
    inputs: list[Path],
    out_path: Path,
    ratio: str = "16:9",
    fps: int = 30,
    image_duration: float = 3.5,
    fit_audio: bool = True,
    audio_path: Path | None = None,
    bgm_path: Path | None = None,
    bgm_volume: float = 0.14,
    srt_path: Path | None = None,
    qa_sheet_path: Path | None = None,
    crop_mode: str = "pad",
    strip_corner_badge: bool = False,
    sharpen: bool = False,
    crossfade: float = 0.0,
    overlay_pngs: list[Path | None] | None = None,
    trim_specs: list[str | None] | None = None,
    brief_path: Path | None = None,
    audio_mode: str | None = None,
    manifest_path: Path | None = None,
    auto_badge: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not inputs:
        raise ValueError("compose_video requires at least one input video or image.")
    if ratio not in VIDEO_RATIOS:
        raise ValueError(f"Unknown ratio '{ratio}'. Choices: {sorted(VIDEO_RATIOS)}")
    width, height = VIDEO_RATIOS[ratio]

    # Resolve per-clip corner-badge stripping from manifest.json when auto_badge=True
    badged_outputs: set[str] = set()
    resolved_manifest = manifest_path
    if resolved_manifest is None and auto_badge and inputs:
        cand_mf = inputs[0].resolve().parent.parent / "manifest.json"
        if cand_mf.exists():
            resolved_manifest = cand_mf
    if auto_badge and resolved_manifest and resolved_manifest.exists():
        try:
            mf_data = json.loads(resolved_manifest.read_text(encoding="utf-8"))
            for job in mf_data.get("jobs") or []:
                if isinstance(job, dict) and job.get("has_corner_badge") and job.get("output_path"):
                    badged_outputs.add(str(Path(str(job["output_path"])).resolve()))
                    badged_outputs.add(Path(str(job["output_path"])).name)
        except Exception:
            pass

    per_clip_strip: list[bool] = []
    auto_badged_clips: list[str] = []
    for src in inputs:
        is_img = src.suffix.lower() in IMAGE_EXTS
        if is_img:
            per_clip_strip.append(False)
        elif strip_corner_badge:
            per_clip_strip.append(True)
        elif auto_badge and (str(src.resolve()) in badged_outputs or src.name in badged_outputs):
            per_clip_strip.append(True)
            auto_badged_clips.append(src.name)
        else:
            per_clip_strip.append(False)

    if dry_run:
        return {
            "dry_run": True,
            "inputs": [str(p) for p in inputs],
            "ratio": ratio,
            "resolution": f"{width}x{height}",
            "fps": fps,
            "image_duration": image_duration,
            "fit_audio": fit_audio,
            "crop_mode": crop_mode,
            "strip_corner_badge": strip_corner_badge,
            "auto_badge": auto_badge,
            "auto_badged_clips": auto_badged_clips,
            "per_clip_strip_badge": per_clip_strip,
            "sharpen": sharpen,
            "crossfade": crossfade,
            "overlay_count": sum(1 for o in (overlay_pngs or []) if o),
            "audio": str(audio_path) if audio_path else None,
            "bgm": str(bgm_path) if bgm_path else None,
            "srt": str(srt_path) if srt_path else None,
            "brief_path": str(brief_path) if brief_path else None,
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

    real_video_sec = 0.0
    static_image_sec = 0.0
    max_single_static_sec = 0.0

    with tempfile.TemporaryDirectory(prefix="mf_compose_") as td:
        td_path = Path(td)
        norm_clips: list[tuple[Path, float]] = []
        for idx, src in enumerate(inputs):
            if not src.exists():
                raise FileNotFoundError(f"Input asset not found: {src}")
            norm = td_path / f"clip_{idx:02d}.mp4"
            is_img = src.suffix.lower() in IMAGE_EXTS
            is_card = any(k in src.stem.lower() for k in ("card", "slate", "end", "spec", "title"))
            ov = overlay_pngs[idx] if (overlay_pngs and idx < len(overlay_pngs)) else None
            tspec = trim_specs[idx] if (trim_specs and idx < len(trim_specs)) else None
            cdur = _normalize_clip_to_mp4(
                ffmpeg, src, norm, width=width, height=height, fps=fps,
                image_duration=eff_img_dur, ken_burns=not is_card,
                crop_mode=crop_mode, strip_corner_badge=per_clip_strip[idx],
                sharpen=sharpen, overlay_png=ov, trim_spec=tspec,
            )
            norm_clips.append((norm, cdur))
            if is_img:
                static_image_sec += cdur
                max_single_static_sec = max(max_single_static_sec, cdur)
            else:
                real_video_sec += cdur

        merged_video = td_path / "merged.mp4"
        if crossfade > 0.0 and len(norm_clips) > 1:
            cmd_xf = [ffmpeg, "-y"]
            for cpath, _ in norm_clips:
                cmd_xf.extend(["-i", str(cpath)])
            fc_parts: list[str] = []
            offset = norm_clips[0][1] - crossfade
            prev = "[0:v]"
            for idx in range(1, len(norm_clips)):
                nxt = f"[{idx}:v]"
                out_lbl = "[vout]" if idx == len(norm_clips) - 1 else f"[x{idx}]"
                fc_parts.append(f"{prev}{nxt}xfade=transition=fade:duration={crossfade:.2f}:offset={max(0.1, offset):.2f}{out_lbl}")
                offset += norm_clips[idx][1] - crossfade
                prev = out_lbl
            cmd_xf.extend([
                "-filter_complex", ";".join(fc_parts),
                "-map", "[vout]",
                "-c:v", "libx264", "-preset", "medium", "-crf", "18" if sharpen else "20", "-pix_fmt", "yuv420p",
                str(merged_video),
            ])
            res_cat = subprocess.run(cmd_xf, capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=flags)
        else:
            concat_txt = td_path / "concat.txt"
            concat_txt.write_text(
                "\n".join(f"file '{c.as_posix()}'" for c, _ in norm_clips) + "\n",
                encoding="utf-8",
            )
            res_cat = subprocess.run(
                [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(merged_video)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=flags,
            )
        if res_cat.returncode != 0:
            raise RuntimeError(f"FFmpeg merge failed: {res_cat.stderr[-400:]}")

        vid_meta = ffprobe_info(merged_video)
        total_dur = max(1.0, float(vid_meta["duration_sec"]))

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
        cmd.extend(["-c:v", "libx264", "-preset", "medium", "-crf", "18" if sharpen else "20", "-pix_fmt", "yuv420p"])
        if map_audio:
            cmd.extend(["-c:a", "aac", "-b:a", "192k", "-t", f"{total_dur:.2f}"])
        cmd.extend(["-movflags", "+faststart", str(out_path)])

        res_fin = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=flags)
        if res_fin.returncode != 0:
            raise RuntimeError(f"FFmpeg final mux failed: {res_fin.stderr[-500:]}")

    total_src = max(0.01, real_video_sec + static_image_sec)
    source_motion_ratio = round(real_video_sec / total_src, 3)
    inferred_audio = audio_mode or ("tts_vo" if (audio_path and audio_path.exists()) else ("ambient" if (bgm_path and bgm_path.exists()) else "none"))
    qa_res = qa_video(
        out_path,
        out_sheet_path=qa_sheet_path,
        brief_path=brief_path,
        source_motion_ratio=source_motion_ratio,
        max_static_hold_sec=round(max_single_static_sec, 2),
        audio_mode=inferred_audio,
    )
    return {
        "output_path": str(out_path),
        "ratio": ratio,
        "resolution": f"{width}x{height}",
        "clip_count": len(inputs),
        "source_motion_ratio": source_motion_ratio,
        "max_static_hold_sec": round(max_single_static_sec, 2),
        "auto_badged_clips": auto_badged_clips,
        "has_voiceover": audio_path is not None and audio_path.exists(),
        "has_bgm": bgm_path is not None and bgm_path.exists(),
        "has_subtitles": srt_path is not None and srt_path.exists(),
        "qa": qa_res,
    }

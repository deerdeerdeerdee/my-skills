"""Deterministic WebP/PNG packing, Web-MP4 faststart remuxing, poster extraction, and last-frame extraction."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from media_forge_pkg.providers.base import windows_creationflags
from media_forge_pkg.qa.l1_video import ffprobe_info, require_bin

IMAGE_PRESETS: dict[str, dict[str, Any]] = {
    "webp-1500kb": {"format": "WEBP", "max_bytes": 1_500_000, "max_edge": 1600, "crop": None},
    "webp-250kb": {"format": "WEBP", "max_bytes": 250_000, "max_edge": 1400, "crop": None},
    "ig-3x4": {"format": "WEBP", "max_bytes": 1_500_000, "crop": (1080, 1440)},
    "hero-16x9": {"format": "WEBP", "max_bytes": 1_500_000, "crop": (1600, 900)},
    "square-1x1": {"format": "WEBP", "max_bytes": 1_500_000, "crop": (1200, 1200)},
    "og-card": {"format": "PNG", "max_bytes": 1_500_000, "crop": (1200, 630)},
}


def pack_image(src_path: Path, out_path: Path, *, preset: str = "webp-1500kb") -> dict[str, Any]:
    if preset not in IMAGE_PRESETS:
        raise ValueError(f"Unknown preset '{preset}'. Available: {sorted(IMAGE_PRESETS)}")
    spec = IMAGE_PRESETS[preset]
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with Image.open(src_path) as im:
        im = ImageOps.exif_transpose(im)
        rgb = im.convert("RGB")
        if spec.get("crop"):
            tw, th = spec["crop"]
            rgb = ImageOps.fit(rgb, (tw, th), method=Image.Resampling.LANCZOS)
        elif spec.get("max_edge"):
            me = int(spec["max_edge"])
            if max(rgb.size) > me:
                rgb.thumbnail((me, me), Image.Resampling.LANCZOS)

        fmt = spec["format"]
        max_bytes = int(spec["max_bytes"])
        quality = 88
        if fmt == "WEBP":
            for q in (88, 82, 76, 68, 60, 50, 42):
                quality = q
                rgb.save(out_path, format="WEBP", quality=q, method=6)
                if out_path.stat().st_size <= max_bytes:
                    break
        else:
            rgb.save(out_path, format=fmt, optimize=True)
        w, h = rgb.size

    sz = out_path.stat().st_size
    return {
        "output_path": str(out_path),
        "preset": preset,
        "format": fmt,
        "width": w,
        "height": h,
        "quality": quality if fmt == "WEBP" else None,
        "size_bytes": sz,
        "size_mb": round(sz / (1024 * 1024), 3),
        "within_limit": sz <= max_bytes,
    }


def extract_poster(video_path: Path, out_path: Path, *, at_sec: float = 0.2) -> dict[str, Any]:
    ffmpeg = require_bin("ffmpeg")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_png = out_path.with_suffix(".tmp.png")
    try:
        subprocess.run(
            [ffmpeg, "-y", "-ss", f"{max(0.0, at_sec):.2f}", "-i", str(video_path), "-frames:v", "1", str(tmp_png)],
            capture_output=True, check=True, stdin=subprocess.DEVNULL, creationflags=windows_creationflags(),
        )
        if out_path.suffix.lower() == ".webp":
            return pack_image(tmp_png, out_path, preset="webp-250kb")
        tmp_png.replace(out_path)
        return {"output_path": str(out_path), "size_bytes": out_path.stat().st_size}
    finally:
        tmp_png.unlink(missing_ok=True)


def extract_last_frame(video_path: Path, out_path: Path) -> dict[str, Any]:
    ffmpeg = require_bin("ffmpeg")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [ffmpeg, "-y", "-sseof", "-0.1", "-i", str(video_path), "-update", "1", "-frames:v", "1", str(out_path)],
        capture_output=True, check=True, stdin=subprocess.DEVNULL, creationflags=windows_creationflags(),
    )
    return {"last_frame_path": str(out_path)}


def pack_web_mp4(
    src_video: Path,
    out_video: Path,
    *,
    silent: bool = True,
    max_width: int = 1280,
    crf: int = 23,
    poster_path: Path | None = None,
) -> dict[str, Any]:
    """Transcode/remux MP4 for universal web playback (H.264, yuv420p, +faststart, optional mute + poster)."""
    ffmpeg = require_bin("ffmpeg")
    out_video.parent.mkdir(parents=True, exist_ok=True)
    vf = f"scale='min({max_width},iw)':-2:flags=lanczos,format=yuv420p"
    cmd = [ffmpeg, "-y", "-i", str(src_video), "-vf", vf, "-c:v", "libx264", "-preset", "medium", "-crf", str(crf)]
    cmd.extend(["-an"] if silent else ["-c:a", "aac", "-b:a", "128k"])
    cmd.extend(["-movflags", "+faststart", str(out_video)])
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=windows_creationflags())
    if res.returncode != 0:
        raise RuntimeError(f"pack_web_mp4 failed: {res.stderr[-360:]}")

    poster_res = None
    if poster_path is not None:
        poster_res = extract_poster(out_video, poster_path)
    meta = ffprobe_info(out_video)
    return {"output_path": str(out_video), "meta": meta, "poster": poster_res}

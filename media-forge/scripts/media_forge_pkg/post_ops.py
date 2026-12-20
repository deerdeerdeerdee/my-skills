"""Deterministic post-production: <=1.5MB WebP packing, multi-ratio crops, white-bg cutout, last-frame extraction."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from media_forge_pkg.qa import require_bin

PRESETS: dict[str, dict[str, Any]] = {
    "webp-1500kb": {"format": "WEBP", "max_bytes": 1_500_000, "max_edge": 1600, "crop": None},
    "ig-3x4": {"format": "WEBP", "max_bytes": 1_500_000, "crop": (1080, 1440)},
    "hero-16x9": {"format": "WEBP", "max_bytes": 1_500_000, "crop": (1600, 900)},
    "square-1x1": {"format": "WEBP", "max_bytes": 1_500_000, "crop": (1200, 1200)},
    "og-card": {"format": "PNG", "max_bytes": 1_500_000, "crop": (1200, 630)},
}


def _windows_creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def pack_image(src_path: Path, out_path: Path, *, preset: str = "webp-1500kb") -> dict[str, Any]:
    if preset not in PRESETS:
        raise ValueError(f"Unknown preset '{preset}'. Available: {sorted(PRESETS)}")
    spec = PRESETS[preset]
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with Image.open(src_path) as im:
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
            for q in (88, 82, 76, 68, 60, 50):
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


def clean_white_bg(src_path: Path, out_path: Path, *, size: int = 1500, padding: float = 0.08) -> dict[str, Any]:
    try:
        from rembg import remove  # type: ignore
    except ImportError as exc:
        raise RuntimeError("Optional dependency 'rembg' not installed. Install with media-forge[clean].") from exc

    cutout_bytes = remove(src_path.read_bytes())
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp.write(cutout_bytes)
        tmp_path = Path(tmp.name)
    try:
        with Image.open(tmp_path) as im:
            fg = im.convert("RGBA")
        bbox = fg.getbbox()
        if bbox:
            fg = fg.crop(bbox)
        inner = int(size * (1.0 - 2 * padding))
        fg.thumbnail((inner, inner), Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", (size, size), (255, 255, 255))
        canvas.paste(fg, ((size - fg.width) // 2, (size - fg.height) // 2), fg)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(out_path, format="PNG")
    finally:
        if tmp_path.exists():
            tmp_path.unlink()
    return {"output_path": str(out_path), "width": size, "height": size, "mode": "deterministic_white_bg"}


def extract_last_frame(video_path: Path, out_path: Path) -> dict[str, Any]:
    ffmpeg = require_bin("ffmpeg")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [ffmpeg, "-y", "-sseof", "-0.1", "-i", str(video_path), "-update", "1", "-frames:v", "1", str(out_path)],
        capture_output=True,
        check=True,
        stdin=subprocess.DEVNULL,
        creationflags=_windows_creationflags(),
    )
    return {"last_frame_path": str(out_path)}

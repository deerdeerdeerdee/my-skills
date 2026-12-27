"""First-class real-factory photo/video prep: safe crop, EXIF orient, trim, mute, WebP/Web-MP4 packaging."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from media_forge_pkg.ops.pack import extract_poster, pack_image, pack_web_mp4
from media_forge_pkg.providers.base import windows_creationflags
from media_forge_pkg.qa.l1_image import IMAGE_EXTS, qa_image_l1
from media_forge_pkg.qa.l1_video import VIDEO_EXTS, qa_video_l1, require_bin


def _parse_crop_insets(crop_spec: str, width: int, height: int) -> tuple[int, int, int, int]:
    """Parse 'top,right,bottom,left' in pixels or percentages (e.g. '12%,0,8%,0' or '80,0,40,0')."""
    parts = [p.strip() for p in crop_spec.split(",")]
    if len(parts) != 4:
        raise ValueError("Crop spec must have 4 values: 'top,right,bottom,left' (px or %)")

    def _val(raw: str, dim: int) -> int:
        if raw.endswith("%"):
            return max(0, int(round(dim * float(raw[:-1]) / 100.0)))
        return max(0, int(float(raw)))

    top = _val(parts[0], height)
    right = _val(parts[1], width)
    bottom = _val(parts[2], height)
    left = _val(parts[3], width)
    if left + right >= width or top + bottom >= height:
        raise ValueError(f"Crop insets ({top},{right},{bottom},{left}) exceed image bounds {width}x{height}")
    return (left, top, width - right, height - bottom)


def prep_real_image(
    src_path: Path,
    out_path: Path,
    *,
    crop: str | None = None,
    preset: str = "webp-1500kb",
    check_no_cjk: bool = False,
) -> dict[str, Any]:
    """Safely crop/orient a real factory photo and pack to WebP without AI hallucination."""
    if not src_path.exists():
        raise FileNotFoundError(f"Source image not found: {src_path}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".realprep.png")
    try:
        with Image.open(src_path) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            if crop:
                box = _parse_crop_insets(crop, im.width, im.height)
                im = im.crop(box)
            im.save(tmp, format="PNG")
        packed = pack_image(tmp, out_path, preset=preset)
        l1 = qa_image_l1(out_path, check_no_cjk=check_no_cjk)
        return {"kind": "image", "source": str(src_path), "crop": crop, "packed": packed, "l1_qa": l1, "output_path": str(out_path)}
    finally:
        tmp.unlink(missing_ok=True)


def prep_real_video(
    src_path: Path,
    out_path: Path,
    *,
    start_sec: float | None = None,
    end_sec: float | None = None,
    crop: str | None = None,
    silent: bool = True,
    max_width: int = 1280,
    poster: bool = True,
) -> dict[str, Any]:
    """Safely trim, crop, and web-encode a real workshop/factory clip with optional poster frame."""
    if not src_path.exists():
        raise FileNotFoundError(f"Source video not found: {src_path}")
    ffmpeg = require_bin("ffmpeg")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".realprep.mp4")

    cmd = [ffmpeg, "-y"]
    if start_sec is not None and start_sec > 0:
        cmd.extend(["-ss", f"{start_sec:.2f}"])
    cmd.extend(["-i", str(src_path)])
    if end_sec is not None and end_sec > (start_sec or 0.0):
        cmd.extend(["-t", f"{end_sec - (start_sec or 0.0):.2f}"])

    vfs: list[str] = []
    if crop:
        # Approximate percentage crop directly in FFmpeg
        parts = [p.strip() for p in crop.split(",")]
        if len(parts) == 4 and all(p.endswith("%") for p in parts):
            t, r, b, l = (float(p[:-1]) / 100.0 for p in parts)
            vfs.append(f"crop=iw*{1.0 - l - r:.4f}:ih*{1.0 - t - b:.4f}:iw*{l:.4f}:ih*{t:.4f}")
    vfs.append(f"scale='min({max_width},iw)':-2:flags=lanczos,format=yuv420p")
    cmd.extend(["-vf", ",".join(vfs), "-c:v", "libx264", "-preset", "medium", "-crf", "22"])
    cmd.extend(["-an"] if silent else ["-c:a", "aac", "-b:a", "128k"])
    cmd.extend(["-movflags", "+faststart", str(tmp)])

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=windows_creationflags())
        if res.returncode != 0:
            raise RuntimeError(f"prep_real_video failed: {res.stderr[-360:]}")
        tmp.replace(out_path)
    finally:
        tmp.unlink(missing_ok=True)

    poster_res = None
    if poster:
        p_path = out_path.with_name(f"{out_path.stem}-poster.webp")
        poster_res = extract_poster(out_path, p_path)
    l1 = qa_video_l1(out_path, motion_audio="silent_bench" if silent else "raw_handheld", require_web_compat=True)
    return {"kind": "video", "source": str(src_path), "output_path": str(out_path), "poster": poster_res, "l1_qa": l1}


def prep_real_media(src_path: Path, out_path: Path, **kwargs: Any) -> dict[str, Any]:
    ext = src_path.suffix.lower()
    if ext in IMAGE_EXTS:
        return prep_real_image(
            src_path, out_path,
            crop=kwargs.get("crop"), preset=str(kwargs.get("preset") or "webp-1500kb"),
            check_no_cjk=bool(kwargs.get("check_no_cjk", False)),
        )
    if ext in VIDEO_EXTS:
        return prep_real_video(
            src_path, out_path,
            start_sec=kwargs.get("start_sec"), end_sec=kwargs.get("end_sec"),
            crop=kwargs.get("crop"), silent=bool(kwargs.get("silent", True)),
            max_width=int(kwargs.get("max_width") or 1280), poster=bool(kwargs.get("poster", True)),
        )
    raise ValueError(f"Unsupported real-prep file extension: {ext}")

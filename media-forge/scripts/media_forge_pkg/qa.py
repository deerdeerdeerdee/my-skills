"""Two-layer media QA: Layer 1 deterministic 0-token checks + Layer 2 visual evidence sheets."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageOps, ImageStat

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi"}


def _windows_creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def require_bin(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"Required binary '{name}' not found on PATH.")
    return found


def ffprobe_info(video_path: Path) -> dict[str, Any]:
    ffprobe = require_bin("ffprobe")
    res = subprocess.run(
        [ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(video_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        stdin=subprocess.DEVNULL,
        creationflags=_windows_creationflags(),
    )
    raw = json.loads(res.stdout)
    v_stream = next((s for s in raw.get("streams", []) if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in raw.get("streams", []) if s.get("codec_type") == "audio"), None)
    fmt = raw.get("format", {})
    duration = float(fmt.get("duration") or (v_stream or {}).get("duration") or 0.0)
    return {
        "path": str(video_path),
        "duration_sec": round(duration, 2),
        "width": int((v_stream or {}).get("width") or 0),
        "height": int((v_stream or {}).get("height") or 0),
        "fps": (v_stream or {}).get("r_frame_rate"),
        "has_audio": a_stream is not None,
        "size_mb": round(video_path.stat().st_size / (1024 * 1024), 3),
    }


def detect_cjk_residue(image_path: Path) -> dict[str, Any]:
    """Optional zero-LLM CJK watermark residue check via rapidocr_onnxruntime or tesseract if installed."""
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore

        engine = RapidOCR()
        result, _ = engine(str(image_path))
        texts = [str(item[1]) for item in (result or []) if len(item) >= 2]
        cjk_hits = [t for t in texts if re.search(r"[\u4e00-\u9fff]", t)]
        return {"engine": "rapidocr", "checked": True, "cjk_hits": cjk_hits}
    except Exception:
        pass

    tess = shutil.which("tesseract")
    if tess:
        res = subprocess.run(
            [tess, str(image_path), "stdout", "-l", "chi_sim+eng"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, creationflags=_windows_creationflags(),
        )
        if res.returncode == 0:
            cjk_hits = re.findall(r"[\u4e00-\u9fff]+", res.stdout or "")
            return {"engine": "tesseract", "checked": True, "cjk_hits": cjk_hits[:20]}

    return {"engine": None, "checked": False, "cjk_hits": [], "note": "skipped_no_local_ocr_engine"}


def qa_image_l1(
    image_path: Path,
    *,
    min_dim: int = 512,
    max_mb: float | None = None,
    white_bg: bool = False,
    expected_aspect: float | None = None,
    aspect_tol: float = 0.05,
    check_no_cjk: bool = False,
) -> dict[str, Any]:
    """Layer-1 0-token deterministic quality gate for generated or reprocessed images."""
    if not image_path.exists():
        return {"passed": False, "issues": ["file_missing"], "path": str(image_path)}

    size_bytes = image_path.stat().st_size
    size_mb = round(size_bytes / (1024 * 1024), 3)
    issues: list[str] = []
    metrics: dict[str, Any] = {"size_bytes": size_bytes, "size_mb": size_mb}

    with Image.open(image_path) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        metrics["width"] = w
        metrics["height"] = h
        metrics["aspect_ratio"] = round(w / max(1, h), 4)

        if min(w, h) < min_dim:
            issues.append(f"low_resolution:{w}x{h}<{min_dim}")
        if max_mb is not None and size_mb > max_mb:
            issues.append(f"oversized:{size_mb}MB>{max_mb}MB")
        if expected_aspect is not None:
            actual = w / max(1, h)
            if abs(actual - expected_aspect) / expected_aspect > aspect_tol:
                issues.append(f"aspect_mismatch:{actual:.3f}!=target:{expected_aspect:.3f}")

        stat = ImageStat.Stat(rgb)
        mean_std = round(sum(stat.stddev) / 3.0, 2)
        metrics["pixel_stddev"] = mean_std
        if mean_std < 3.0:
            issues.append(f"blank_or_solid_frame:stddev={mean_std}")

        if white_bg:
            patch = max(4, min(w, h) // 30)
            corners = [
                rgb.crop((0, 0, patch, patch)),
                rgb.crop((w - patch, 0, w, patch)),
                rgb.crop((0, h - patch, patch, h)),
                rgb.crop((w - patch, h - patch, w, h)),
            ]
            corner_means = [round(sum(ImageStat.Stat(c).mean) / 3.0, 1) for c in corners]
            metrics["corner_rgb_means"] = corner_means
            if min(corner_means) < 238.0:
                issues.append(f"non_white_corners:{corner_means}")

    if check_no_cjk:
        ocr = detect_cjk_residue(image_path)
        metrics["cjk_ocr"] = ocr
        if ocr.get("checked") and ocr.get("cjk_hits"):
            issues.append(f"cjk_watermark_residue:{ocr['cjk_hits'][:5]}")

    return {"passed": len(issues) == 0, "issues": issues, "metrics": metrics, "path": str(image_path)}


def _label_tile(im: Image.Image, label: str, tile_size: tuple[int, int]) -> Image.Image:
    fitted = ImageOps.contain(im.convert("RGB"), tile_size, Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", tile_size, (24, 24, 28))
    canvas.paste(fitted, ((tile_size[0] - fitted.width) // 2, (tile_size[1] - fitted.height) // 2))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([(0, 0), (min(tile_size[0], 290), 28)], fill=(0, 0, 0))
    draw.text((8, 7), label, fill=(255, 230, 120))
    return canvas


def make_diff_sheet(ref_path: Path, gen_path: Path, out_path: Path, tile: int = 640) -> dict[str, Any]:
    """Generate side-by-side [REF | GEN] + 2x center zoom PNG for Layer-2 multimodal QA."""
    ref = Image.open(ref_path).convert("RGB")
    gen = Image.open(gen_path).convert("RGB")

    def center_zoom(im: Image.Image) -> Image.Image:
        w, h = im.size
        cw, ch = max(1, w // 2), max(1, h // 2)
        return im.crop(((w - cw) // 2, (h - ch) // 2, (w + cw) // 2, (h + ch) // 2))

    tl = _label_tile(ref, "REF (SOURCE / MASTER)", (tile, tile))
    tr = _label_tile(gen, "GEN (CANDIDATE)", (tile, tile))
    bl = _label_tile(center_zoom(ref), "REF 2x CENTER CROP", (tile, tile))
    br = _label_tile(center_zoom(gen), "GEN 2x CENTER CROP", (tile, tile))

    gap = 8
    sheet = Image.new("RGB", (tile * 2 + gap, tile * 2 + gap), (40, 40, 46))
    sheet.paste(tl, (0, 0))
    sheet.paste(tr, (tile + gap, 0))
    sheet.paste(bl, (0, tile + gap))
    sheet.paste(br, (tile + gap, tile + gap))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")
    return {"diff_sheet_path": str(out_path), "width": sheet.width, "height": sheet.height}


def qa_video(
    video_path: Path,
    *,
    out_sheet_path: Path | None = None,
    ref_frame_path: Path | None = None,
    num_frames: int = 6,
) -> dict[str, Any]:
    """Layer-1 ffprobe validation + Layer-2 6-frame contact sheet extraction."""
    meta = ffprobe_info(video_path)
    issues: list[str] = []
    if meta["duration_sec"] < 0.5:
        issues.append(f"too_short:{meta['duration_sec']}s")
    if meta["width"] < 320 or meta["height"] < 320:
        issues.append(f"low_resolution:{meta['width']}x{meta['height']}")

    sheet_info: dict[str, Any] = {}
    if out_sheet_path is not None:
        ffmpeg = require_bin("ffmpeg")
        duration = max(meta["duration_sec"], 0.1)
        tiles: list[Image.Image] = []
        tile_size = (480, 320)
        if ref_frame_path and ref_frame_path.exists():
            tiles.append(_label_tile(Image.open(ref_frame_path), "REF FIRST FRAME", tile_size))
        with tempfile.TemporaryDirectory() as tmpdir:
            for idx in range(num_frames):
                pct = idx / max(1, num_frames - 1)
                ts = min(max(0.0, duration * pct), max(0.0, duration - 0.05))
                frame_file = Path(tmpdir) / f"f_{idx:02d}.png"
                subprocess.run(
                    [ffmpeg, "-y", "-ss", f"{ts:.2f}", "-i", str(video_path), "-frames:v", "1", str(frame_file)],
                    capture_output=True,
                    check=False,
                    stdin=subprocess.DEVNULL,
                    creationflags=_windows_creationflags(),
                )
                if frame_file.exists():
                    with Image.open(frame_file) as fim:
                        fstd = sum(ImageStat.Stat(fim.convert("RGB")).stddev) / 3.0
                        if fstd < 3.0:
                            issues.append(f"blank_frame_at:{ts:.1f}s")
                        tiles.append(_label_tile(fim, f"T={ts:.1f}s ({int(pct * 100)}%)", tile_size))
        if tiles:
            cols = 3
            rows = (len(tiles) + cols - 1) // cols
            gap = 6
            sheet = Image.new("RGB", (cols * tile_size[0] + (cols - 1) * gap, rows * tile_size[1] + (rows - 1) * gap), (20, 20, 24))
            for i, t in enumerate(tiles):
                r, c = divmod(i, cols)
                sheet.paste(t, (c * (tile_size[0] + gap), r * (tile_size[1] + gap)))
            out_sheet_path.parent.mkdir(parents=True, exist_ok=True)
            sheet.save(out_sheet_path, format="PNG")
            sheet_info = {"contact_sheet_path": str(out_sheet_path), "frame_count": len(tiles)}
        else:
            issues.append("frame_extraction_failed")

    return {"passed": len(issues) == 0, "issues": issues, "meta": meta, **sheet_info}


def scan_raw_media(workspace_dir: Path) -> dict[str, Any]:
    raw_dir = workspace_dir / "raw"
    target = raw_dir if raw_dir.exists() else workspace_dir
    images: list[dict[str, Any]] = []
    videos: list[dict[str, Any]] = []
    for p in sorted(target.rglob("*")):
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        if ext in IMAGE_EXTS:
            with Image.open(p) as im:
                w, h = im.size
            images.append(
                {
                    "path": str(p.relative_to(workspace_dir)) if workspace_dir in p.parents else str(p),
                    "width": w,
                    "height": h,
                    "size_kb": round(p.stat().st_size / 1024, 1),
                    "low_res": min(w, h) < 800,
                }
            )
        elif ext in VIDEO_EXTS:
            try:
                videos.append(ffprobe_info(p))
            except Exception as exc:
                videos.append({"path": str(p), "error": str(exc)})
    return {
        "workspace_dir": str(workspace_dir),
        "image_count": len(images),
        "video_count": len(videos),
        "images": images,
        "videos": videos,
    }

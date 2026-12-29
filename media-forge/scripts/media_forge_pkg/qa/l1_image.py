"""Layer-1 0-token deterministic image QA: resolution, size, white-bg fill ratio, alpha check, CJK OCR, ref drift."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageStat

from media_forge_pkg.providers.base import windows_creationflags

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


def _classify_rapidocr_cjk(result: Any) -> tuple[list[str], list[dict[str, Any]]]:
    """Split RapidOCR CJK hits into blocking watermark hits vs low-confidence isolated 1-char noise."""
    blocking: list[str] = []
    low_conf: list[dict[str, Any]] = []
    for item in (result or []):
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        text = str(item[1] or "").strip()
        cjk_chars = re.findall(r"[\u4e00-\u9fff]", text)
        if not cjk_chars:
            continue
        score = 1.0
        if len(item) >= 3:
            try:
                score = float(item[2])
            except (TypeError, ValueError):
                score = 1.0
        # Real Chinese watermarks/promos have >=2 CJK chars (moderate+ conf) or a crisp single stamp (>=0.85).
        # Single low-confidence CJK glyphs (<0.85) on workshop metal/window textures are classic false positives.
        if (len(cjk_chars) >= 2 and score >= 0.55) or (len(cjk_chars) == 1 and score >= 0.85):
            blocking.append(text)
        else:
            low_conf.append({"text": text, "score": round(score, 3)})
    return blocking[:20], low_conf[:20]


def detect_cjk_residue(image_path: Path) -> dict[str, Any]:
    """Zero-LLM CJK watermark/promo-text check via rapidocr_onnxruntime or tesseract if installed."""
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore

        engine = RapidOCR()
        result, _ = engine(str(image_path))
        cjk_hits, cjk_low_conf = _classify_rapidocr_cjk(result)
        return {
            "engine": "rapidocr",
            "checked": True,
            "cjk_hits": cjk_hits,
            "cjk_low_conf_hits": cjk_low_conf,
        }
    except Exception:
        pass

    tess = shutil.which("tesseract")
    if tess:
        res = subprocess.run(
            [tess, str(image_path), "stdout", "-l", "chi_sim+eng"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, creationflags=windows_creationflags(),
        )
        if res.returncode == 0:
            cjk_hits = re.findall(r"[\u4e00-\u9fff]{2,}", res.stdout or "")
            return {"engine": "tesseract", "checked": True, "cjk_hits": cjk_hits[:20], "cjk_low_conf_hits": []}
    return {"engine": None, "checked": False, "cjk_hits": [], "cjk_low_conf_hits": [], "note": "no_local_ocr_engine_installed"}


def _measure_white_bg_subject_fill(rgb: Image.Image) -> float:
    """Estimate foreground subject bounding-box coverage on a white-background image."""
    w, h = rgb.size
    small = rgb.resize((min(w, 320), min(h, 320)), Image.Resampling.BILINEAR)
    sw, sh = small.size
    gray = small.convert("L")
    # Pixels darker than 240 belong to foreground subject
    mask = gray.point(lambda px: 255 if px < 240 else 0)
    bbox = mask.getbbox()
    if not bbox:
        return 0.0
    bw, bh = bbox[2] - bbox[0], bbox[3] - bbox[1]
    return round((bw * bh) / max(1, sw * sh), 3)


def _measure_alpha_transparency(im: Image.Image) -> dict[str, Any]:
    has_alpha = "A" in im.getbands()
    if not has_alpha:
        return {"has_alpha": False, "transparent_ratio": 0.0, "corners_transparent": False}
    alpha = im.getchannel("A")
    w, h = alpha.size
    small = alpha.resize((min(w, 256), min(h, 256)), Image.Resampling.NEAREST)
    hist = small.histogram()
    total = sum(hist)
    trans = sum(hist[:245])
    ratio = round(trans / max(1, total), 3)
    patch = max(2, min(w, h) // 32)
    corner_means = [
        ImageStat.Stat(alpha.crop(box)).mean[0]
        for box in ((0, 0, patch, patch), (w - patch, 0, w, patch), (0, h - patch, patch, h), (w - patch, h - patch, w, h))
    ]
    return {
        "has_alpha": True,
        "transparent_ratio": ratio,
        "corners_transparent": max(corner_means) < 30.0,
    }


def _ref_similarity_advisory(ref_path: Path, cand_rgb: Image.Image) -> dict[str, Any]:
    try:
        with Image.open(ref_path) as ref_im:
            a = ref_im.convert("RGB").resize((64, 64), Image.Resampling.BILINEAR)
            b = cand_rgb.resize((64, 64), Image.Resampling.BILINEAR)
            diff_mean = sum(ImageStat.Stat(ImageChops.difference(a, b)).mean) / 3.0
            return {"mean_diff_64": round(diff_mean, 2), "high_drift_warn": diff_mean > 95.0}
    except Exception:
        return {}


def qa_image_l1(
    image_path: Path,
    *,
    min_dim: int = 512,
    max_mb: float | None = None,
    white_bg: bool = False,
    transparent: bool = False,
    expected_aspect: float | None = None,
    aspect_tol: float = 0.06,
    check_no_cjk: bool = False,
    ref_path: Path | None = None,
) -> dict[str, Any]:
    if not image_path.exists():
        return {"passed": False, "issues": ["file_missing"], "warnings": [], "metrics": {}, "path": str(image_path)}

    size_bytes = image_path.stat().st_size
    size_mb = round(size_bytes / (1024 * 1024), 3)
    issues: list[str] = []
    warnings: list[str] = []
    metrics: dict[str, Any] = {"size_bytes": size_bytes, "size_mb": size_mb}

    with Image.open(image_path) as raw_im:
        w, h = raw_im.size
        metrics["width"] = w
        metrics["height"] = h
        metrics["aspect_ratio"] = round(w / max(1, h), 4)
        metrics["mode"] = raw_im.mode

        if min(w, h) < min_dim:
            issues.append(f"low_resolution:{w}x{h}<{min_dim}")
        if max_mb is not None and size_mb > max_mb:
            issues.append(f"oversized:{size_mb}MB>{max_mb}MB")
        if expected_aspect is not None:
            actual = w / max(1, h)
            if abs(actual - expected_aspect) / expected_aspect > aspect_tol:
                issues.append(f"aspect_mismatch:{actual:.3f}!=target:{expected_aspect:.3f}")

        if transparent:
            alpha_info = _measure_alpha_transparency(raw_im)
            metrics["alpha"] = alpha_info
            if not alpha_info["has_alpha"] or alpha_info["transparent_ratio"] < 0.05:
                issues.append(f"missing_transparent_background:ratio={alpha_info['transparent_ratio']}")
            elif not alpha_info["corners_transparent"]:
                warnings.append("transparent_corners_not_fully_clear")

        rgb = raw_im.convert("RGB")
        mean_std = round(sum(ImageStat.Stat(rgb).stddev) / 3.0, 2)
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
            c_means = [round(sum(ImageStat.Stat(c).mean) / 3.0, 1) for c in corners]
            fill_ratio = _measure_white_bg_subject_fill(rgb)
            metrics["corner_rgb_means"] = c_means
            metrics["subject_fill_ratio"] = fill_ratio
            if min(c_means) < 238.0:
                issues.append(f"non_white_corners:{c_means}")
            if fill_ratio < 0.25:
                warnings.append(f"subject_too_small:fill={fill_ratio}")
            elif fill_ratio > 0.92:
                warnings.append(f"subject_too_tight_to_edges:fill={fill_ratio}")

        if ref_path and ref_path.exists():
            drift = _ref_similarity_advisory(ref_path, rgb)
            if drift:
                metrics["ref_drift"] = drift
                if drift.get("high_drift_warn"):
                    warnings.append(f"high_visual_drift_from_ref:{drift['mean_diff_64']}")

    if check_no_cjk:
        ocr = detect_cjk_residue(image_path)
        metrics["cjk_ocr"] = ocr
        if ocr.get("checked") and ocr.get("cjk_hits"):
            issues.append(f"cjk_watermark_residue:{ocr['cjk_hits'][:5]}")
        elif ocr.get("checked") and ocr.get("cjk_low_conf_hits"):
            warnings.append(f"cjk_ocr_low_conf_advisory:{[h.get('text') for h in ocr['cjk_low_conf_hits'][:5]]}")
        elif not ocr.get("checked"):
            warnings.append("cjk_ocr_skipped_install_media_forge_ocr_extra")

    return {"passed": len(issues) == 0, "issues": issues, "warnings": warnings, "metrics": metrics, "path": str(image_path)}

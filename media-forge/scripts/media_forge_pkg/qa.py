"""Three-layer media QA: L1 0-token technical & anti-PPT gates + L2 visual evidence sheets + L3 Critic inputs."""

from __future__ import annotations

import json
import os
import re
import shutil
import statistics
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps, ImageStat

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


def analyze_video_dynamics(video_path: Path, *, sample_fps: float = 1.0) -> dict[str, Any]:
    """0-Token per-second motion, sharpness-dip, and persistent corner-badge analyzer (FFmpeg + Pillow)."""
    ffmpeg = require_bin("ffmpeg")
    with tempfile.TemporaryDirectory(prefix="mf_dyn_") as td:
        pattern = str(Path(td) / "f_%04d.png")
        subprocess.run(
            [
                ffmpeg, "-y", "-i", str(video_path),
                "-vf", f"fps={sample_fps:.2f},scale=640:-2:flags=lanczos",
                pattern,
            ],
            capture_output=True, check=False, stdin=subprocess.DEVNULL,
            creationflags=_windows_creationflags(),
        )
        frame_files = sorted(Path(td).glob("f_*.png"))
        if len(frame_files) < 2:
            return {
                "sampled_frames": len(frame_files),
                "visual_motion_ratio": 1.0,
                "static_freeze_ratio": 0.0,
                "longest_static_run_sec": 0.0,
                "blur_segments": [],
                "corner_badge_flags": [],
            }

        frames: list[Image.Image] = []
        for f in frame_files:
            with Image.open(f) as im:
                frames.append(im.convert("L"))

        w, h = frames[0].size
        # Central 76% region avoids bottom subtitle stripes tricking the anti-PPT motion detector
        cx0, cy0, cx1, cy1 = int(w * 0.12), int(h * 0.10), int(w * 0.88), int(h * 0.80)
        deltas: list[float] = []
        sharpness: list[float] = []
        for idx, gr in enumerate(frames):
            roi = gr.crop((cx0, cy0, cx1, cy1))
            edge_std = float(ImageStat.Stat(roi.filter(ImageFilter.FIND_EDGES)).stddev[0])
            sharpness.append(round(edge_std, 2))
            if idx > 0:
                prev_roi = frames[idx - 1].crop((cx0, cy0, cx1, cy1))
                diff_mean = float(ImageStat.Stat(ImageChops.difference(prev_roi, roi)).mean[0])
                deltas.append(round(diff_mean, 2))

        step_sec = 1.0 / max(0.1, sample_fps)
        # Static / frozen threshold: <1.6 mean luminance delta in central ROI (catches static slides & cards)
        static_flags = [d < 1.6 for d in deltas]
        static_count = sum(1 for s in static_flags if s)
        freeze_ratio = round(static_count / max(1, len(deltas)), 3)
        visual_motion_ratio = round(1.0 - freeze_ratio, 3)

        longest_run = 0
        cur_run = 0
        for s in static_flags:
            if s:
                cur_run += 1
                longest_run = max(longest_run, cur_run)
            else:
                cur_run = 0
        longest_static_sec = round(longest_run * step_sec, 2)

        # Mid-shot sharpness dip detector (compares each second to immediate +/-2s neighbors in same shot)
        blur_segments: list[list[float]] = []
        for i in range(1, len(sharpness) - 1):
            # Only flag mid-shot blur when adjacent frames belong to the same scene (not a hard cut)
            if deltas[i - 1] < 22.0 and (i >= len(deltas) or deltas[i] < 22.0):
                neighbors = [sharpness[j] for j in range(max(0, i - 2), min(len(sharpness), i + 3)) if j != i]
                if neighbors:
                    med = statistics.median(neighbors)
                    if med > 12.0 and sharpness[i] < med * 0.62:
                        blur_segments.append([round(i * step_sec, 1), round((i + 1) * step_sec, 1)])

        # Persistent corner-badge detector (catches Kling top-left `AI生成` & static platform stamps)
        corner_boxes = {
            "top-left": (0, 0, int(w * 0.11), int(h * 0.08)),
            "top-right": (int(w * 0.89), 0, w, int(h * 0.08)),
        }
        corner_flags: list[str] = []
        if len(frames) >= 4:
            # Check persistent high-edge micro-overlay in corners across frame pairs
            sample_idxs = [0, len(frames) // 3, (2 * len(frames)) // 3, len(frames) - 1]
            for cname, box in corner_boxes.items():
                patches = [frames[k].crop(box) for k in sample_idxs]
                edge_vals = [float(ImageStat.Stat(p.filter(ImageFilter.FIND_EDGES)).stddev[0]) for p in patches]
                # Compare edge maps across distant frames (a static text watermark has nearly identical edges!)
                edge_maps = [p.filter(ImageFilter.FIND_EDGES) for p in patches]
                pair_diffs = [
                    float(ImageStat.Stat(ImageChops.difference(edge_maps[a], edge_maps[a + 1])).mean[0])
                    for a in range(len(edge_maps) - 1)
                ]
                main_diffs = [
                    float(ImageStat.Stat(ImageChops.difference(
                        frames[sample_idxs[a]].crop((cx0, cy0, cx1, cy1)),
                        frames[sample_idxs[a + 1]].crop((cx0, cy0, cx1, cy1)),
                    )).mean[0])
                    for a in range(len(sample_idxs) - 1)
                ]
                # High static corner edge energy + low corner edge drift while main scene moves -> persistent badge!
                if statistics.median(edge_vals) >= 15.0 and max(main_diffs) >= 6.0 and statistics.median(pair_diffs) <= 6.5:
                    corner_flags.append(f"persistent_corner_badge_suspected:{cname}")

        return {
            "sampled_frames": len(frames),
            "per_second_motion": deltas,
            "per_second_sharpness": sharpness,
            "visual_motion_ratio": visual_motion_ratio,
            "static_freeze_ratio": freeze_ratio,
            "longest_static_run_sec": longest_static_sec,
            "blur_segments": blur_segments,
            "corner_badge_flags": corner_flags,
        }


def qa_video(
    video_path: Path,
    *,
    out_sheet_path: Path | None = None,
    ref_frame_path: Path | None = None,
    num_frames: int = 6,
    brief_path: Path | None = None,
    source_motion_ratio: float | None = None,
    max_static_hold_sec: float | None = None,
    audio_mode: str | None = None,
    analyze_dynamics: bool = True,
) -> dict[str, Any]:
    """Layer-1 ffprobe + anti-PPT/sharpness/corner-badge checks + Layer-2 6-frame contact sheet."""
    meta = ffprobe_info(video_path)
    issues: list[str] = []
    warnings: list[str] = []
    if meta["duration_sec"] < 0.5:
        issues.append(f"too_short:{meta['duration_sec']}s")
    if meta["width"] < 320 or meta["height"] < 320:
        issues.append(f"low_resolution:{meta['width']}x{meta['height']}")

    dynamics: dict[str, Any] = {}
    if analyze_dynamics and meta["duration_sec"] >= 2.0:
        try:
            dynamics = analyze_video_dynamics(video_path)
        except Exception as exc:
            dynamics = {"error": str(exc)}

    brief_guard: dict[str, Any] = {}
    if brief_path and brief_path.exists():
        try:
            brief_data = json.loads(brief_path.read_text(encoding="utf-8"))
            brief_guard = brief_data.get("guardrails") or {}
        except Exception:
            brief_guard = {}

    min_motion = float(brief_guard.get("min_motion_ratio", 0.0))
    max_static_allowed = float(brief_guard.get("max_static_sec", 999.0))
    forbid_tts = bool(brief_guard.get("forbid_tts", False))

    # Anti-PPT deterministic hard gate (0-token!)
    eff_motion = source_motion_ratio if source_motion_ratio is not None else dynamics.get("visual_motion_ratio")
    eff_static_hold = max_static_hold_sec if max_static_hold_sec is not None else dynamics.get("longest_static_run_sec", 0.0)
    if min_motion > 0.0 and eff_motion is not None and eff_motion < min_motion:
        issues.append(f"FAIL_SLIDESHOW_PPT:motion_ratio={eff_motion:.2f}<min={min_motion:.2f}")
    if max_static_allowed < 900.0 and eff_static_hold is not None and eff_static_hold > max_static_allowed:
        issues.append(f"FAIL_SLIDESHOW_PPT:static_hold={eff_static_hold:.1f}s>max={max_static_allowed:.1f}s")

    # Channel audio-fit hard gate
    if forbid_tts and audio_mode in {"tts_vo", "manager_vo"}:
        issues.append(f"FAIL_AUDIO_CHANNEL_MISMATCH:audio_mode={audio_mode}_forbidden_by_brief")

    # Sharpness & corner-badge warnings
    if dynamics.get("blur_segments"):
        warnings.append(f"WARN_BLUR_SEGMENT_DETECTED:{dynamics['blur_segments']}")
    for cflag in dynamics.get("corner_badge_flags", []):
        warnings.append(cflag)
    if min(meta["width"], meta["height"]) < 1080 and brief_path is not None:
        warnings.append(f"WARN_SUB_1080P_SOURCE:{meta['width']}x{meta['height']}")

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

    return {
        "passed": len(issues) == 0,
        "issues": issues,
        "warnings": warnings,
        "meta": meta,
        "dynamics": dynamics,
        "effective_motion_ratio": eff_motion,
        **sheet_info,
    }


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

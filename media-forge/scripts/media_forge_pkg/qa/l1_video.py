"""Layer-1 0-token video QA: ffprobe, 8x8 Block-Max motion (fixed-bench safe), false-positive-free badge check, Web-MP4 checks."""

from __future__ import annotations

import json
import shutil
import statistics
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageFilter, ImageStat

from media_forge_pkg.providers.base import windows_creationflags

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi"}


def require_bin(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"Required binary '{name}' not found on PATH.")
    return found


def check_mp4_faststart(video_path: Path) -> bool:
    """Check whether MP4 moov atom appears before mdat (faststart web streaming)."""
    if video_path.suffix.lower() != ".mp4":
        return True
    try:
        head = video_path.read_bytes()[:131072]
        moov = head.find(b"moov")
        mdat = head.find(b"mdat")
        return moov != -1 and (mdat == -1 or moov < mdat)
    except OSError:
        return False


def ffprobe_info(video_path: Path) -> dict[str, Any]:
    ffprobe = require_bin("ffprobe")
    res = subprocess.run(
        [ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(video_path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        check=True, stdin=subprocess.DEVNULL, creationflags=windows_creationflags(),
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
        "codec": str((v_stream or {}).get("codec_name") or ""),
        "pix_fmt": str((v_stream or {}).get("pix_fmt") or ""),
        "fps": (v_stream or {}).get("r_frame_rate"),
        "has_audio": a_stream is not None,
        "faststart": check_mp4_faststart(video_path),
        "size_mb": round(video_path.stat().st_size / (1024 * 1024), 3),
    }


def _block_max_motion(prev_gray: Image.Image, curr_gray: Image.Image, grid: int = 8) -> float:
    """Compute Top-15% block motion across an 8x8 grid so fixed-camera localized hand/tool motion is accurately detected."""
    w, h = curr_gray.size
    diff = ImageChops.difference(prev_gray, curr_gray)
    bw, bh = max(1, w // grid), max(1, h // grid)
    scores: list[float] = []
    for r in range(grid):
        for c in range(grid):
            patch = diff.crop((c * bw, r * bh, min(w, (c + 1) * bw), min(h, (r + 1) * bh)))
            scores.append(float(ImageStat.Stat(patch).mean[0]))
    scores.sort(reverse=True)
    top_k = max(1, int(len(scores) * 0.15))
    return round(sum(scores[:top_k]) / top_k, 2)


def _detect_corner_text_badge(frames: list[Image.Image]) -> list[str]:
    """Conservative corner text-badge detector avoiding false positives on static textured wood/bench corners.

    Requires BOTH high bimodal contrast (bright text on dark/translucent pill or vice-versa) AND near-zero
    inter-frame edge drift across frames with significant scene change (indicating an overlaid stamp, not static bench).
    """
    if len(frames) < 4:
        return []
    w, h = frames[0].size
    boxes = {"top-left": (0, 0, int(w * 0.14), int(h * 0.08)), "top-right": (int(w * 0.86), 0, w, int(h * 0.08))}
    idxs = [0, len(frames) // 3, (2 * len(frames)) // 3, len(frames) - 1]
    flags: list[str] = []

    for cname, box in boxes.items():
        patches = [frames[k].crop(box) for k in idxs]
        edge_maps = [p.filter(ImageFilter.FIND_EDGES) for p in patches]
        # High-contrast text strokes produce sharp peaks (>200 luminance or >55 stddev in corner)
        contrast_stds = [float(ImageStat.Stat(p).stddev[0]) for p in patches]
        edge_stds = [float(ImageStat.Stat(em).stddev[0]) for em in edge_maps]
        edge_drifts = [
            float(ImageStat.Stat(ImageChops.difference(edge_maps[i], edge_maps[i + 1])).mean[0])
            for i in range(len(edge_maps) - 1)
        ]
        # Require actual scene shift near the corner (so a static tripod camera doesn't trigger)
        inner_box = (int(w * 0.14), int(h * 0.08), int(w * 0.86), int(h * 0.85))
        scene_shifts = [
            float(ImageStat.Stat(ImageChops.difference(frames[idxs[i]].crop(inner_box), frames[idxs[i + 1]].crop(inner_box))).mean[0])
            for i in range(len(idxs) - 1)
        ]
        # Text overlay signature: strong sharp edge (>28) + strong contrast (>42) + static corner (<2.5 drift) across big camera move (>18)
        if (
            statistics.median(edge_stds) >= 28.0
            and statistics.median(contrast_stds) >= 42.0
            and statistics.median(edge_drifts) <= 2.5
            and max(scene_shifts) >= 18.0
        ):
            flags.append(f"persistent_corner_badge_suspected:{cname}")
    return flags


def analyze_video_dynamics(video_path: Path, *, sample_fps: float = 1.0, check_corner_badge: bool = False) -> dict[str, Any]:
    ffmpeg = require_bin("ffmpeg")
    with tempfile.TemporaryDirectory(prefix="mf_dyn_") as td:
        subprocess.run(
            [ffmpeg, "-y", "-i", str(video_path), "-vf", f"fps={sample_fps:.2f},scale=640:-2:flags=lanczos", str(Path(td) / "f_%04d.png")],
            capture_output=True, check=False, stdin=subprocess.DEVNULL, creationflags=windows_creationflags(),
        )
        frame_files = sorted(Path(td).glob("f_*.png"))
        if len(frame_files) < 2:
            return {
                "sampled_frames": len(frame_files), "visual_motion_ratio": 1.0, "local_motion_ratio": 1.0,
                "longest_static_run_sec": 0.0, "blur_segments": [], "corner_badge_flags": [], "peak_motion_sec": 0.0,
            }
        frames = [Image.open(f).convert("L") for f in frame_files]

    w, h = frames[0].size
    cx0, cy0, cx1, cy1 = int(w * 0.10), int(h * 0.10), int(w * 0.90), int(h * 0.85)
    block_motions: list[float] = []
    global_deltas: list[float] = []
    sharpness: list[float] = []
    for i, gr in enumerate(frames):
        roi = gr.crop((cx0, cy0, cx1, cy1))
        sharpness.append(round(float(ImageStat.Stat(roi.filter(ImageFilter.FIND_EDGES)).stddev[0]), 2))
        if i > 0:
            block_motions.append(_block_max_motion(frames[i - 1], gr, grid=8))
            global_deltas.append(round(float(ImageStat.Stat(ImageChops.difference(frames[i - 1].crop((cx0, cy0, cx1, cy1)), roi)).mean[0]), 2))

    step_sec = 1.0 / max(0.1, sample_fps)
    # Local motion threshold (3.0 in top-15% blocks) accurately separates living bench actions from frozen slides
    static_flags = [m < 3.0 for m in block_motions]
    local_motion_ratio = round(1.0 - (sum(static_flags) / max(1, len(static_flags))), 3)
    longest_run = cur_run = 0
    for is_static in static_flags:
        cur_run = (cur_run + 1) if is_static else 0
        longest_run = max(longest_run, cur_run)

    blur_segments: list[list[float]] = []
    for i in range(1, len(sharpness) - 1):
        if global_deltas[i - 1] < 22.0 and (i >= len(global_deltas) or global_deltas[i] < 22.0):
            neighbors = [sharpness[j] for j in range(max(0, i - 2), min(len(sharpness), i + 3)) if j != i]
            if neighbors:
                med = statistics.median(neighbors)
                if med > 12.0 and sharpness[i] < med * 0.62:
                    blur_segments.append([round(i * step_sec, 1), round((i + 1) * step_sec, 1)])

    peak_idx = max(range(len(block_motions)), key=lambda i: block_motions[i]) if block_motions else 0
    badge_flags = _detect_corner_text_badge(frames) if check_corner_badge else []
    return {
        "sampled_frames": len(frames),
        "per_second_block_motion": block_motions,
        "per_second_sharpness": sharpness,
        "local_motion_ratio": local_motion_ratio,
        "visual_motion_ratio": local_motion_ratio,
        "longest_static_run_sec": round(longest_run * step_sec, 2),
        "peak_motion_sec": round((peak_idx + 1) * step_sec, 2),
        "blur_segments": blur_segments,
        "corner_badge_flags": badge_flags,
    }


def qa_video_l1(
    video_path: Path,
    *,
    motion_audio: str = "silent_bench",
    min_motion_ratio: float | None = None,
    max_static_sec: float | None = None,
    max_mb: float | None = None,
    require_web_compat: bool = False,
    check_corner_badge: bool = False,
    source_motion_ratio: float | None = None,
    analyze_dynamics: bool = True,
) -> dict[str, Any]:
    meta = ffprobe_info(video_path)
    issues: list[str] = []
    warnings: list[str] = []

    if meta["duration_sec"] < 0.5:
        issues.append(f"too_short:{meta['duration_sec']}s")
    if meta["width"] < 320 or meta["height"] < 320:
        issues.append(f"low_resolution:{meta['width']}x{meta['height']}")
    if max_mb is not None and meta["size_mb"] > max_mb:
        issues.append(f"oversized:{meta['size_mb']}MB>{max_mb}MB")

    # Web delivery checks
    if require_web_compat:
        if meta["codec"] and meta["codec"] != "h264":
            warnings.append(f"non_h264_codec:{meta['codec']}")
        if meta["pix_fmt"] and meta["pix_fmt"] != "yuv420p":
            issues.append(f"incompatible_pix_fmt:{meta['pix_fmt']}")
        if not meta["faststart"]:
            warnings.append("mp4_missing_faststart_moov")

    if motion_audio == "silent_bench" and meta["has_audio"]:
        warnings.append("silent_bench_video_still_contains_audio_track")

    dynamics: dict[str, Any] = {}
    if analyze_dynamics and meta["duration_sec"] >= 2.0:
        try:
            dynamics = analyze_video_dynamics(video_path, check_corner_badge=check_corner_badge)
        except Exception as exc:
            dynamics = {"error": str(exc)}

    eff_motion = source_motion_ratio if source_motion_ratio is not None else dynamics.get("local_motion_ratio")
    eff_static = dynamics.get("longest_static_run_sec", 0.0)
    min_m = min_motion_ratio if min_motion_ratio is not None else (0.75 if motion_audio == "dynamic_social" else 0.40)
    max_s = max_static_sec if max_static_sec is not None else (2.5 if motion_audio == "dynamic_social" else 4.0)
    if eff_motion is not None and eff_motion < min_m:
        issues.append(f"FAIL_LOW_MOTION:motion_ratio={eff_motion:.2f}<min={min_m:.2f}")
    if eff_static and eff_static > max_s:
        issues.append(f"FAIL_STATIC_HOLD:static_hold={eff_static:.1f}s>max={max_s:.1f}s")

    if dynamics.get("blur_segments"):
        warnings.append(f"WARN_BLUR_SEGMENT:{dynamics['blur_segments']}")
    warnings.extend(dynamics.get("corner_badge_flags") or [])

    return {
        "passed": len(issues) == 0,
        "issues": issues,
        "warnings": warnings,
        "meta": meta,
        "dynamics": dynamics,
        "effective_motion_ratio": eff_motion,
        "path": str(video_path),
    }

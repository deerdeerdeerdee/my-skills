"""Layer-2 visual evidence sheets: [REF|GEN|2xZoom], smart video keyframes, tournament PK, and Batch Contact Sheet."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageOps

from media_forge_pkg.providers.base import windows_creationflags
from media_forge_pkg.qa.l1_video import ffprobe_info, require_bin


def _label_tile(im: Image.Image, label: str, tile_size: tuple[int, int], accent: tuple[int, int, int] = (255, 224, 120)) -> Image.Image:
    fitted = ImageOps.contain(im.convert("RGB"), tile_size, Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", tile_size, (22, 24, 28))
    canvas.paste(fitted, ((tile_size[0] - fitted.width) // 2, (tile_size[1] - fitted.height) // 2))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([(0, 0), (tile_size[0], 28)], fill=(12, 14, 18))
    draw.text((8, 7), label[:64], fill=accent)
    return canvas


def _assemble_grid(tiles: list[Image.Image], *, cols: int, tile_size: tuple[int, int], out_path: Path, gap: int = 8) -> dict[str, Any]:
    rows = max(1, (len(tiles) + cols - 1) // cols)
    sheet = Image.new("RGB", (cols * tile_size[0] + (cols - 1) * gap, rows * tile_size[1] + (rows - 1) * gap), (36, 39, 46))
    for i, t in enumerate(tiles):
        r, c = divmod(i, cols)
        sheet.paste(t, (c * (tile_size[0] + gap), r * (tile_size[1] + gap)))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")
    return {"sheet_path": str(out_path), "width": sheet.width, "height": sheet.height, "tile_count": len(tiles)}


def make_diff_sheet(ref_path: Path, gen_path: Path, out_path: Path, *, tile: int = 560) -> dict[str, Any]:
    ref = Image.open(ref_path).convert("RGB")
    gen = Image.open(gen_path).convert("RGB")

    def center_zoom(im: Image.Image) -> Image.Image:
        w, h = im.size
        cw, ch = max(1, w // 2), max(1, h // 2)
        return im.crop(((w - cw) // 2, (h - ch) // 2, (w + cw) // 2, (h + ch) // 2))

    tiles = [
        _label_tile(ref, "REF (SOURCE / MASTER)", (tile, tile)),
        _label_tile(gen, "GEN (CANDIDATE)", (tile, tile)),
        _label_tile(center_zoom(ref), "REF 2x CENTER CROP", (tile, tile)),
        _label_tile(center_zoom(gen), "GEN 2x CENTER CROP", (tile, tile)),
    ]
    res = _assemble_grid(tiles, cols=2, tile_size=(tile, tile), out_path=out_path)
    res["diff_sheet_path"] = res["sheet_path"]
    return res


def make_buyer_fit_sheet(buyer_ref_path: Path, candidate_path: Path, out_path: Path, *, tile: int = 560) -> dict[str, Any]:
    """Assemble a labeled side-by-side comparison sheet comparing buyer's equipment/product vs our candidate attachment."""
    buyer = Image.open(buyer_ref_path).convert("RGB")
    cand = Image.open(candidate_path).convert("RGB")

    def center_zoom(im: Image.Image) -> Image.Image:
        w, h = im.size
        cw, ch = max(1, w // 2), max(1, h // 2)
        return im.crop(((w - cw) // 2, (h - ch) // 2, (w + cw) // 2, (h + ch) // 2))

    tiles = [
        _label_tile(buyer, "LEFT: BUYER EQUIPMENT / TARGET REF", (tile, tile), accent=(130, 220, 255)),
        _label_tile(cand, "RIGHT: OUR CANDIDATE ATTACHMENT", (tile, tile), accent=(255, 224, 120)),
        _label_tile(center_zoom(buyer), "BUYER TARGET 2x ZOOM", (tile, tile), accent=(130, 220, 255)),
        _label_tile(center_zoom(cand), "CANDIDATE 2x ZOOM", (tile, tile), accent=(255, 224, 120)),
    ]
    res = _assemble_grid(tiles, cols=2, tile_size=(tile, tile), out_path=out_path)
    res["fit_sheet_path"] = res["sheet_path"]
    return res


def make_tournament_sheet(candidates: list[tuple[str, Path]], out_path: Path, *, ref_path: Path | None = None, tile: int = 520) -> dict[str, Any]:
    """Build side-by-side comparison board for Flagship multi-candidate PK selection."""
    tiles: list[Image.Image] = []
    if ref_path and ref_path.exists():
        tiles.append(_label_tile(Image.open(ref_path), "REF SOURCE", (tile, tile), accent=(140, 220, 255)))
    for label, path in candidates:
        if path.exists():
            tiles.append(_label_tile(Image.open(path), label, (tile, tile)))
    cols = min(3, max(1, len(tiles)))
    return _assemble_grid(tiles, cols=cols, tile_size=(tile, tile), out_path=out_path)


def make_video_contact_sheet(
    video_path: Path,
    out_path: Path,
    *,
    ref_frame_path: Path | None = None,
    num_frames: int = 6,
    peak_motion_sec: float | None = None,
) -> dict[str, Any]:
    ffmpeg = require_bin("ffmpeg")
    meta = ffprobe_info(video_path)
    duration = max(float(meta["duration_sec"]), 0.1)
    tile_size = (480, 300)
    tiles: list[Image.Image] = []
    if ref_frame_path and ref_frame_path.exists():
        tiles.append(_label_tile(Image.open(ref_frame_path), "REF FIRST FRAME", tile_size, accent=(140, 220, 255)))

    timestamps = sorted({
        round(min(max(0.0, duration * (i / max(1, num_frames - 1))), max(0.0, duration - 0.05)), 2)
        for i in range(num_frames)
    })
    if peak_motion_sec is not None and 0.1 < peak_motion_sec < duration - 0.1:
        if all(abs(t - peak_motion_sec) > 0.4 for t in timestamps):
            timestamps.append(round(peak_motion_sec, 2))
            timestamps.sort()

    with tempfile.TemporaryDirectory(prefix="mf_sheet_") as td:
        for idx, ts in enumerate(timestamps):
            frame_file = Path(td) / f"f_{idx:02d}.png"
            subprocess.run(
                [ffmpeg, "-y", "-ss", f"{ts:.2f}", "-i", str(video_path), "-frames:v", "1", str(frame_file)],
                capture_output=True, check=False, stdin=subprocess.DEVNULL, creationflags=windows_creationflags(),
            )
            if frame_file.exists():
                tag = f"T={ts:.1f}s (PEAK)" if (peak_motion_sec is not None and abs(ts - peak_motion_sec) < 0.2) else f"T={ts:.1f}s"
                tiles.append(_label_tile(Image.open(frame_file), tag, tile_size))

    if not tiles:
        raise RuntimeError(f"Failed to extract keyframes from {video_path}")
    res = _assemble_grid(tiles, cols=3, tile_size=tile_size, out_path=out_path)
    res["contact_sheet_path"] = res["sheet_path"]
    return res


def make_batch_review_sheet(items: list[dict[str, Any]], out_path: Path, *, tile_size: tuple[int, int] = (420, 320)) -> dict[str, Any]:
    """Assemble one single overview board for an entire shots.yaml batch (fast Boss & Agent review)."""
    tiles: list[Image.Image] = []
    for it in items:
        thumb = Path(str(it.get("preview_path") or it.get("output_path") or ""))
        if not thumb.exists():
            continue
        score = it.get("l3_score")
        score_s = f"L3:{score}" if score is not None else ("L1:OK" if it.get("l1_passed", True) else "L1:FAIL")
        label = f"{it.get('shot_id','?')} | {it.get('origin_type','ai')} | {score_s} | {it.get('status','')}"
        ok = str(it.get("status", "")) in ("approved", "completed", "l1_passed")
        accent = (130, 240, 170) if ok else (255, 130, 130)
        tiles.append(_label_tile(Image.open(thumb), label, tile_size, accent=accent))
    if not tiles:
        return {"sheet_path": "", "tile_count": 0}
    cols = min(3, max(1, len(tiles)))
    return _assemble_grid(tiles, cols=cols, tile_size=tile_size, out_path=out_path)

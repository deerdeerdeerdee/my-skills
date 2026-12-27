"""Magpie native media driver, automatic channel discovery (`sync_magpie_channels`), and quota reader."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import yaml

from media_forge_pkg.config import ForgeConfig, _atomic_write_text
from media_forge_pkg.providers.base import (
    ChannelSpec,
    GenerationRequest,
    enrich_result,
    find_actual_output,
    inspect_saved_image,
    windows_creationflags,
)
from media_forge_pkg.providers.errors import ProviderError

_HD_VIDEO_SIZE_MAP = {"16:9": "1920x1080", "9:16": "1080x1920", "1:1": "1080x1080"}

# Only explicitly confirmed zero-cost pools may auto-verify as T1_free_pool.
# All other newly discovered Magpie channels enter `quarantine` (`pricing_trust: unconfirmed`) until audited & promoted!
_CONFIRMED_FREE_PREFIXES = ("ai-studio/", "workbuddy-ai/", "modelscope/")


def normalize_magpie_video_size(size: str | None) -> str | None:
    if not size:
        return None
    return _HD_VIDEO_SIZE_MAP.get(size.strip(), size.strip())


def run_magpie_image(cfg: ForgeConfig, spec: ChannelSpec, req: GenerationRequest) -> dict[str, Any]:
    cmd = [cfg.magpie_bin, "tool", "generate_image", "--model", spec.model, "--prompt", req.prompt, "-o", str(req.out_path)]
    for ref in req.ref_images:
        cmd.extend(["--reference_images", str(ref)])
    if req.resolution:
        cmd.extend(["--resolution", req.resolution])
    if req.size:
        cmd.extend(["--size", req.size])
    if req.transparent:
        cmd.extend(["--background", "transparent"])
    if req.dry_run:
        return enrich_result({"dry_run": True, "cmd": cmd}, spec)

    req.out_path.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=cfg.image_timeout_sec, stdin=subprocess.DEVNULL, creationflags=windows_creationflags(),
    )
    actual = find_actual_output(req.out_path)
    if res.returncode != 0 or actual is None:
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        raise ProviderError(f"magpie_image failed ({spec.model}): {detail[:300]}")
    return enrich_result(inspect_saved_image(actual), spec)


def run_magpie_video(cfg: ForgeConfig, spec: ChannelSpec, req: GenerationRequest) -> dict[str, Any]:
    cmd = [
        cfg.magpie_bin, "tool", "generate_video", "--model", spec.model,
        "--prompt", req.prompt, "--seconds", str(req.seconds), "-o", str(req.out_path),
    ]
    if req.first_frame:
        cmd.extend(["--image", str(req.first_frame)])
    hd_size = normalize_magpie_video_size(req.size)
    if hd_size:
        cmd.extend(["--size", hd_size])
    if req.dry_run:
        return enrich_result({"dry_run": True, "cmd": cmd}, spec, seconds=req.seconds)

    req.out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        res = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=cfg.video_timeout_sec, stdin=subprocess.DEVNULL, creationflags=windows_creationflags(),
        )
    except subprocess.TimeoutExpired as exc:
        actual = find_actual_output(req.out_path)
        if actual is not None:
            return enrich_result({"status": "completed", "output_path": str(actual), "size_bytes": actual.stat().st_size}, spec, seconds=req.seconds)
        raise ProviderError(f"magpie_video timed out after {cfg.video_timeout_sec}s: {exc}") from exc

    actual = find_actual_output(req.out_path)
    combined = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    if actual is not None:
        return enrich_result({"status": "completed", "output_path": str(actual), "size_bytes": actual.stat().st_size}, spec, seconds=req.seconds)
    m = re.search(r"\b((?:vid|img|gen)_[a-zA-Z0-9_-]{6,})\b", combined)
    if res.returncode == 0 and m:
        return enrich_result({"status": "submitted", "remote_task_id": m.group(1), "output_path": str(req.out_path)}, spec, seconds=req.seconds)
    raise ProviderError(f"magpie_video failed ({spec.model}): {combined[:300]}")


def pull_magpie_video(cfg: ForgeConfig, remote_task_id: str, out_path: Path) -> dict[str, Any]:
    cmd = [cfg.magpie_bin, "tool", "generation_result", "--id", remote_task_id, "-o", str(out_path)]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=cfg.video_timeout_sec, stdin=subprocess.DEVNULL, creationflags=windows_creationflags(),
    )
    actual = find_actual_output(out_path)
    if res.returncode == 0 and actual is not None:
        return {"status": "completed", "output_path": str(actual), "size_bytes": actual.stat().st_size}
    return {"status": "pending", "detail": (res.stdout or res.stderr or "").strip()[:240]}


def _parse_magpie_model_choices(help_text: str) -> list[str]:
    m = re.search(r"--model\s+<([^>]+)>", help_text)
    if not m:
        return []
    return [tok.strip() for tok in m.group(1).split("|") if tok.strip() and "/" in tok]


def _slugify_channel(prefix: str, model_id: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9]+", "_", model_id).strip("_").lower()
    return f"{prefix}_{clean[:48]}"


def _infer_magpie_channel(model_id: str, *, is_video: bool) -> dict[str, Any]:
    prov = model_id.split("/", 1)[0].lower()
    low = model_id.lower()
    is_confirmed_free = low.startswith(_CONFIRMED_FREE_PREFIXES)
    if is_video:
        if "opendesign/magi-2" in low:
            # Paid subscription/wallet video model ($0.048/s ≈ ¥0.35/s); MUST stay quarantined until owner confirms Go/Pro access!
            return {
                "source": "magpie", "protocol": "magpie_video", "model": model_id,
                "tier": "T3_specialist_video", "relay_id": "magpie-opendesign", "group_name": "opendesign",
                "real_cost_per_sec_cny": 0.35, "quality_score": 90,
                "status": "quarantine", "pricing_trust": "unconfirmed", "funded": True,
                "probe_notes": "OpenDesign MAGI-2 ($0.048/s ≈ ¥0.35/s); quarantined until audited & promoted.",
                "capabilities": {
                    "max_res": 1080, "i2v": True, "t2v": True,
                    "supports_i2v": True, "supports_t2v": True,
                    "supports_native_audio": True, "has_corner_badge": False, "max_seconds": 10,
                },
            }
        has_badge = "kling" in low and "workbuddy" in prov
        max_res = 720 if "workbuddy" in prov else 1080
        return {
            "source": "magpie", "protocol": "magpie_video", "model": model_id,
            "tier": "T1_free_pool" if is_confirmed_free else "T3_specialist_video",
            "relay_id": f"magpie-{prov}", "group_name": prov,
            "real_cost_cny": 0.0 if is_confirmed_free else 1.50,
            "quality_score": 84,
            "status": "verified" if is_confirmed_free else "quarantine",
            "pricing_trust": "confirmed_free" if is_confirmed_free else "unconfirmed",
            "funded": True,
            "capabilities": {
                "max_res": max_res, "i2v": True, "t2v": True,
                "supports_i2v": True, "supports_t2v": True,
                "supports_native_audio": False, "has_corner_badge": has_badge, "max_seconds": 10,
            },
        }
    supports_trans = "gpt-image" in low
    max_res = 4096 if ("gpt-image-2.6" in low or "4k" in low) else 2048
    quality = 93 if ("nano-banana-3" in low or "gpt-image-2.6-sunburst" in low) else (88 if "qwen" in low else 84)
    return {
        "source": "magpie", "protocol": "magpie_image", "model": model_id,
        "tier": "T1_free_pool" if is_confirmed_free else "T2_paid_relay",
        "relay_id": f"magpie-{prov}", "group_name": prov,
        "real_cost_cny": 0.0 if is_confirmed_free else 0.12,
        "quality_score": quality,
        "status": "verified" if is_confirmed_free else "quarantine",
        "pricing_trust": "confirmed_free" if is_confirmed_free else "unconfirmed",
        "funded": True,
        "capabilities": {
            "max_res": max_res, "edit": True, "supports_ref_edit": True,
            "supports_transparent": supports_trans, "has_corner_badge": False,
        },
    }


def sync_magpie_channels(
    cfg: ForgeConfig,
    *,
    image_help_text: str | None = None,
    video_help_text: str | None = None,
    save: bool = True,
) -> dict[str, Any]:
    """Discover Magpie image/video models and persist to ~/.media-forge/channels.d/magpie-sync.yaml."""
    def _run_help(tool_name: str) -> str:
        res = subprocess.run(
            [cfg.magpie_bin, "tools", tool_name],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, stdin=subprocess.DEVNULL, creationflags=windows_creationflags(),
        )
        return (res.stdout or "") + "\n" + (res.stderr or "")

    img_txt = image_help_text if image_help_text is not None else _run_help("generate_image")
    vid_txt = video_help_text if video_help_text is not None else _run_help("generate_video")
    img_models = _parse_magpie_model_choices(img_txt)
    vid_models = _parse_magpie_model_choices(vid_txt)

    # Deduplicate against already configured Magpie models in user config
    existing_models = {sp.model for sp in cfg.all_channels() if sp.source == "magpie" or sp.protocol.startswith("magpie_")}
    synced: dict[str, dict[str, Any]] = {}
    new_discoveries: list[str] = []

    for m in img_models:
        cid = _slugify_channel("magpie_img", m)
        synced[cid] = _infer_magpie_channel(m, is_video=False)
        if m not in existing_models:
            new_discoveries.append(m)
    for m in vid_models:
        cid = _slugify_channel("magpie_vid", m)
        synced[cid] = _infer_magpie_channel(m, is_video=True)
        if m not in existing_models:
            new_discoveries.append(m)

    sync_path = cfg.home_dir / "channels.d" / "magpie-sync.yaml"
    if save:
        payload = {
            "# note": "Auto-generated by `mf channels sync`. Do not hand-edit.",
            "channels": synced,
        }
        _atomic_write_text(sync_path, yaml.safe_dump({"channels": synced}, sort_keys=False, allow_unicode=True))
    return {
        "sync_path": str(sync_path),
        "image_models_found": len(img_models),
        "video_models_found": len(vid_models),
        "total_synced": len(synced),
        "new_discoveries": new_discoveries,
        "channels": synced,
    }


def fetch_magpie_quota(cfg: ForgeConfig) -> list[dict[str, Any]]:
    try:
        res = subprocess.run(
            [cfg.magpie_bin, "quota", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, stdin=subprocess.DEVNULL, creationflags=windows_creationflags(),
        )
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            if isinstance(data, list):
                return data
            if isinstance(data, dict) and isinstance(data.get("accounts"), list):
                return data["accounts"]
    except Exception:
        pass
    return []

"""Foreign-trade repository provenance sink: syncs approved/ingested assets into media-manifest.json."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

from media_forge_pkg.config import _atomic_write_text

_ORIGIN_MAP = {
    "raw_real": "real_factory_1688",
    "real_cropped": "real_workshop",
    "real_factory_1688": "real_factory_1688",
    "real_workshop": "real_workshop",
    "ai_cleaned": "ai_cleaned_from_real",
    "ai_cleaned_from_real": "ai_cleaned_from_real",
    "ai_derived": "ai_concept",
    "ai_concept": "ai_concept",
    "forbidden": "competitor_forbidden",
    "competitor_forbidden": "competitor_forbidden",
}


def _norm_rel(path_str: str, repo_root: Path | None) -> str:
    raw = str(path_str or "").strip().replace("\\", "/")
    if repo_root is not None:
        try:
            p = Path(raw)
            if p.is_absolute():
                raw = p.resolve().relative_to(repo_root.resolve()).as_posix()
        except Exception:
            pass
    return raw.lstrip("./")


def sync_asset_to_foreign_trade_manifest(
    *,
    manifest_path: Path,
    asset: dict[str, Any],
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Idempotently upsert a single asset into foreign-trade's structured media-manifest.json."""
    data: dict[str, Any] = {"schema_version": 1, "assets": [], "forbidden_prefixes": []}
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                data.update(loaded)
                data.setdefault("assets", [])
                data.setdefault("forbidden_prefixes", [])
        except (OSError, json.JSONDecodeError):
            pass

    norm_p = _norm_rel(str(asset.get("rel_path") or asset.get("path") or ""), repo_root)
    if norm_p.startswith(".soho-state/"):
        norm_p = norm_p[1:]  # Match foreign-trade convention (`soho-state/media/...`)

    origin = _ORIGIN_MAP.get(str(asset.get("origin_type") or "ai_concept").lower(), "ai_concept")
    is_forbidden = origin == "competitor_forbidden"
    l3_score = asset.get("l3_score")
    vision_ok = bool(asset.get("vision_verified")) or (isinstance(l3_score, int) and l3_score >= 85)
    usable_pdf = False if is_forbidden else bool(
        asset.get("usable_for_buyer_pdf", origin in {"real_factory_1688", "real_workshop", "ai_cleaned_from_real"} or vision_ok)
    )

    entry = {
        "path": norm_p,
        "track_id": str(asset.get("track_id") or "unassigned"),
        "origin_type": origin,
        "source_factory": str(asset.get("source_factory") or ("media_forge_v2" if origin.startswith("ai_") else "real_source")),
        "source_url": str(asset.get("source_url") or ""),
        "raw_source_path": _norm_rel(str(asset.get("raw_source_rel") or ""), repo_root),
        "brand_clean": not is_forbidden,
        "vision_verified": vision_ok,
        "usable_for_buyer_pdf": usable_pdf,
        "risk_note": str(asset.get("risk_notes") or asset.get("risk_note") or ""),
        "updated_at": dt.date.today().isoformat(),
    }

    existing = [a for a in data["assets"] if str(a.get("path") or "").lstrip(".").lower() != norm_p.lstrip(".").lower()]
    existing.append(entry)
    data["assets"] = existing
    _atomic_write_text(manifest_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return {"manifest_path": str(manifest_path), "entry": entry}

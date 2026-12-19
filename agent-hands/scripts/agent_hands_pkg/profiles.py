"""Read-only Chrome profile discovery and allowlist enforcement."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import detect_os_name


def chrome_local_state_path(
    os_name: str | None = None,
    user_home: Path | None = None,
) -> Path:
    base = Path(user_home) if user_home is not None else Path.home()
    norm_os = detect_os_name(os_name)
    if norm_os == "windows":
        return base / "AppData" / "Local" / "Google" / "Chrome" / "User Data" / "Local State"
    if norm_os == "macos":
        return base / "Library" / "Application Support" / "Google" / "Chrome" / "Local State"
    return base / ".config" / "google-chrome" / "Local State"


def list_chrome_profiles(
    *,
    local_state_path: Path | None = None,
    user_home: Path | None = None,
    os_name: str | None = None,
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Inspect Chrome Local State read-only and annotate each profile with allowlist policy."""
    ls_path = Path(local_state_path) if local_state_path is not None else chrome_local_state_path(os_name, user_home)
    if not ls_path.is_file():
        return []
    try:
        raw = json.loads(ls_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return []
    info_cache = ((raw.get("profile") or {}).get("info_cache") or {}) if isinstance(raw, dict) else {}
    if not isinstance(info_cache, dict):
        return []

    wp = ((config or {}).get("warm_profiles") or {}) if isinstance(config, dict) else {}
    allowed_set = {str(x).strip() for x in (wp.get("allowed") or []) if str(x).strip()}
    forbidden_set = {str(x).strip() for x in (wp.get("forbidden") or []) if str(x).strip()}
    default_dir = str(wp.get("default_dir") or "").strip()

    rows: list[dict[str, Any]] = []
    for pdir in sorted(info_cache.keys(), key=lambda s: (0 if s == "Default" else 1, s.lower())):
        meta = info_cache.get(pdir) or {}
        if not isinstance(meta, dict):
            meta = {}
        if pdir in forbidden_set:
            policy = "forbidden"
        elif pdir in allowed_set:
            policy = "allowed"
        else:
            policy = "unclassified"
        rows.append(
            {
                "dir": str(pdir),
                "name": str(meta.get("name") or ""),
                "user_name": str(meta.get("user_name") or ""),
                "shortcut_name": str(meta.get("shortcut_name") or ""),
                "policy": policy,
                "is_default": pdir == default_dir,
            }
        )
    return rows


def validate_profile_allowed(profile_dir: str, config: dict[str, Any]) -> str:
    """Resolve and strictly enforce warm Chrome profile allowlist/forbidden policy."""
    wp = (config or {}).get("warm_profiles") or {}
    allowed = [str(x).strip() for x in (wp.get("allowed") or []) if str(x).strip()]
    forbidden = {str(x).strip() for x in (wp.get("forbidden") or []) if str(x).strip()}
    default_dir = str(wp.get("default_dir") or "").strip()

    chosen = (profile_dir or "").strip() or default_dir or (allowed[0] if allowed else "")
    if not chosen:
        raise PermissionError("No warm Chrome profile configured or allowed. Run `agent-hands init --allow-profile <dir>` first.")
    if chosen in forbidden:
        raise PermissionError(f"Profile {chosen!r} is explicitly marked forbidden in ~/.agent-hands/config.json.")
    if allowed and chosen not in allowed:
        raise PermissionError(f"Profile {chosen!r} is not in warm_profiles.allowed ({allowed}).")
    return chosen

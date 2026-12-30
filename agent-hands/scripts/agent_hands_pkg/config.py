"""Machine-local configuration & isolated shadow state paths for agent-hands."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import platform
import sys
import tempfile
from typing import Any


def detect_os_name(os_name: str | None = None) -> str:
    if os_name:
        raw = os_name.strip().lower()
        if raw.startswith("win"):
            return "windows"
        if raw in ("darwin", "mac", "macos"):
            return "macos"
        return "linux"
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    plat = platform.system().lower()
    if plat.startswith("win"):
        return "windows"
    if plat == "darwin":
        return "macos"
    return "linux"


def hands_home_dir(home_dir: Path | None = None) -> Path:
    """Resolve agent-hands home directory: explicit arg > AHANDS_HOME env > ~/.agent-hands."""
    if home_dir is not None:
        return Path(home_dir)
    env_home = (os.environ.get("AHANDS_HOME") or "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".agent-hands"


def config_path(home_dir: Path | None = None) -> Path:
    return hands_home_dir(home_dir) / "config.json"


def state_db_path(home_dir: Path | None = None) -> Path:
    return hands_home_dir(home_dir) / "state.db"


def evidence_dir(home_dir: Path | None = None) -> Path:
    return hands_home_dir(home_dir) / "evidence"


def default_config(os_name: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "kernel_version": "2.1",
        "os": detect_os_name(os_name),
        "system_browsers": {
            "chrome": "",
            "edge": "",
            "firefox": "",
        },
        "warm_profiles": {
            "browser": "chrome",
            "allowed": [],
            "default_dir": "",
            "forbidden": [],
            "max_tabs_per_gate_window": 5,
            "allow_headless_readonly_fallback": False,
            "headless_lock_scope": "resource:warm-chrome",
            "auto_close_window": True,
            "readonly_transport": "uia_no_cdp",
            "isolated_named_profile": "agent-hands-warm",
        },
        "headless": {
            "engine": "agent-browser",
            "prefer_system_browser": True,
            "allow_chrome_for_testing_fallback": False,
        },
        "account_im": {
            "provider": "chrome-profile",
            "fallback_provider": "chrome-profile",
            "ego_space_id": 1,
            "chrome_profile_dir": "",
            "lock_scope": "resource:account-im",
        },
        "desktop_gui": {
            "driver": "cua-driver",
            "interactive_only": True,
        },
        "human_gate": {
            "mode": "on_demand_warm_chrome",
            "keep_background_tabs": False,
            "detach_window": True,
        },
        "commit_free_thresholds": {
            "green_gib": 6.0,
            "yellow_gib": 2.0,
        },
        "lease_defaults": {
            "ttl_seconds": 180,
            "quiesce_probe_seconds": 5.0,
        },
        "notifications": {
            "enabled": True,
            "bootstrap_lookback_minutes": 5,
            "max_poll_gap_seconds": 1800,
            "browser_handler_patterns": ["chrome", "ego", "msedge", "edge", "brave", "firefox"],
            "native_business_handlers": ["whatsapp", "aliworkbench", "aliim", "qianniu", "wangwang"],
            "allowed_origins": [
                "web.whatsapp.com",
                "whatsapp.com",
                "air.1688.com",
                "1688.com",
                "facebook.com",
                "business.facebook.com",
                "instagram.com",
                "linkedin.com",
            ],
        },
    }


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_config(
    home_dir: Path | None = None,
    *,
    include_home: bool = True,
    os_name: str | None = None,
) -> dict[str, Any]:
    """Load config merged onto defaults. CI-safe when home_dir is None and include_home=False."""
    base = default_config(os_name=os_name)
    if home_dir is None and not include_home:
        return base
    p = config_path(home_dir)
    if not p.is_file():
        return base
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return base
    if not isinstance(raw, dict):
        return base
    return _deep_merge(base, raw)


def save_config(cfg: dict[str, Any], home_dir: Path | None = None) -> Path:
    """Atomically write UTF-8 JSON config into <home_dir>/config.json."""
    target = config_path(home_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".cfg-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target

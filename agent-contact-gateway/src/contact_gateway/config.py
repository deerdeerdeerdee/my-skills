"""Configuration, allowlisted credential loading, and UTF-8 stdio helpers for agent-contact-gateway."""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
import sys
from typing import Any

MCP_PROTOCOL_VERSION = "2024-11-05"

CONTACT_CRED_KEYS: tuple[str, ...] = (
    "MONID_API_KEY",
    "APOLLO_API_KEY",
    "HUNTER_API_KEY",
)

DEFAULT_LIMITS: dict[str, Any] = {
    "monid_daily_usd_cap": 0.30,
    "monid_monthly_usd_cap": 3.00,
    "monid_single_run_max_usd": 0.03,
    "monid_free_people_enrich_daily_cap": 30,
    "monid_free_linkedin_daily_cap": 30,
    "monid_free_social_daily_cap": 200,
    "monid_free_people_enrich_min_interval_sec": 21.0,
    "monid_free_people_enrich_timeout_sec": 95,
    "hunter_monthly_credit_cap": 50.0,
    "apollo_monthly_credit_cap": 75.0,
    "cache_ttl_people_days": 30,
    "cache_ttl_email_days": 30,
    "cache_ttl_social_days": 3,
}


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def get_state_dir(state_dir: str | Path | None = None, *, home_dir: Path | None = None) -> Path:
    if state_dir:
        return Path(state_dir).expanduser().resolve()
    env_dir = str(os.environ.get("CONTACT_GATEWAY_HOME") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    base = home_dir or Path.home()
    return (base / ".contact-gateway").resolve()


def mask_secret(val: str) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "*" * max(2, len(s) - 2)
    return f"{s[:4]}...{s[-4:]}"


def load_dotenv_map(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
            v = v[1:-1]
        if k:
            out[k] = v
    return out


def load_credentials(
    *,
    state_dir: str | Path | None = None,
    include_home: bool = True,
    home_dir: Path | None = None,
    extra_env_paths: list[Path] | None = None,
) -> dict[str, str]:
    """Load only allowlisted contact-gateway credentials (env overrides home .env overrides extra)."""
    creds: dict[str, str] = {}
    search_paths: list[Path] = []
    if extra_env_paths:
        search_paths.extend(extra_env_paths)
    if state_dir:
        search_paths.append(Path(state_dir).expanduser().resolve() / ".env")
    elif include_home:
        search_paths.append(get_state_dir(None, home_dir=home_dir) / ".env")

    for p in search_paths:
        m = load_dotenv_map(p)
        for k in CONTACT_CRED_KEYS:
            if m.get(k):
                creds[k] = m[k]

    for k in CONTACT_CRED_KEYS:
        ev = str(os.environ.get(k) or "").strip()
        if ev:
            creds[k] = ev

    return creds


def load_limits(state_dir: str | Path | None = None, *, home_dir: Path | None = None) -> dict[str, Any]:
    limits = dict(DEFAULT_LIMITS)
    cfg_path = get_state_dir(state_dir, home_dir=home_dir) / "limits.json"
    if cfg_path.is_file():
        import json

        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if k in limits:
                        limits[k] = v
        except Exception:
            pass
    return limits

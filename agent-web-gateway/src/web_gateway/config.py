"""Configuration, version introspection, time helpers, state directory resolution, and dynamic credential loading."""
from __future__ import annotations

import datetime as dt
from importlib.metadata import PackageNotFoundError, version as pkg_version
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Iterable, Mapping

import yaml

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent.parent

MCP_PROTOCOL_VERSION = "2024-11-05"
DEFAULT_VERSION = "1.0.0"

# Default known credential keys (always augmented dynamically from ChannelRegistry auth_env fields)
GATEWAY_CRED_KEYS: tuple[str, ...] = (
    "KEENABLE_API_KEY",
    "LANGSEARCH_API_KEY",
    "SERPER_API_KEY",
    "JINA_API_KEY",
    "BOCHA_API_KEY",
    "TAVILY_API_KEY",
    "BRIGHTDATA_API_TOKEN",
    "FIRECRAWL_API_KEY",
    "EXA_API_KEY",
    "DEEPSEEK_API_KEY",
    "FIRECRAWL_CREDITS_REMAINING",
)


def get_package_version() -> str:
    """Return installed package version dynamically, falling back to DEFAULT_VERSION."""
    try:
        return pkg_version("agent-web-gateway")
    except PackageNotFoundError:
        return DEFAULT_VERSION


def configure_utf8_stdio() -> None:
    """Configure UTF-8 stdio streams without failing on piped buffers."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def format_utc(ts: dt.datetime | None = None) -> str:
    target = (ts or utc_now()).astimezone(dt.timezone.utc).replace(microsecond=0)
    return target.isoformat().replace("+00:00", "Z")


def parse_utc(text: str) -> dt.datetime | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def month_key_utc(ts: dt.datetime | None = None) -> str:
    return (ts or utc_now()).astimezone(dt.timezone.utc).strftime("%Y-%m")


def day_key_utc(ts: dt.datetime | None = None) -> str:
    return (ts or utc_now()).astimezone(dt.timezone.utc).strftime("%Y-%m-%d")


def next_month_start_utc(ts: dt.datetime | None = None) -> dt.datetime:
    now = (ts or utc_now()).astimezone(dt.timezone.utc)
    if now.month == 12:
        return dt.datetime(now.year + 1, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return dt.datetime(now.year, now.month + 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)


def next_day_start_utc(ts: dt.datetime | None = None) -> dt.datetime:
    now = (ts or utc_now()).astimezone(dt.timezone.utc)
    nxt = now.date() + dt.timedelta(days=1)
    return dt.datetime(nxt.year, nxt.month, nxt.day, 0, 0, 0, tzinfo=dt.timezone.utc)


def get_state_dir(override: str | Path | None = None, *, home_dir: Path | None = None) -> Path:
    """Resolve machine-global ~/.web-gateway state dir (decoupled from repo-local SOHO_STATE_DIR)."""
    if override:
        return Path(override)
    env_dir = os.environ.get("WEB_GATEWAY_HOME", "").strip()
    if env_dir:
        return Path(env_dir)
    return (home_dir or Path.home()) / ".web-gateway"


def detect_caller_host(env: Mapping[str, str] | None = None) -> str:
    env_map = env if env is not None else os.environ
    raw = str(env_map.get("WEB_GATEWAY_HOST") or "").strip().lower()
    if raw:
        return re.sub(r"[^a-z0-9_-]+", "", raw)[:32] or "cli"
    return "cli"


def find_template(filename: str, *, state_dir: Path | None = None) -> Path:
    if filename in ("routing.defaults.yaml", "search-routing.json", "config.yaml"):
        env_rt = os.environ.get("WEB_GATEWAY_ROUTING", "").strip()
        if env_rt and Path(env_rt).is_file():
            return Path(env_rt)
    candidates: list[Path] = []
    if state_dir is not None:
        candidates.append(Path(state_dir) / filename)
    candidates.extend(
        [
            PACKAGE_DIR / "templates" / filename,
            REPO_ROOT / "templates" / filename,
            PACKAGE_DIR.parent / "web_gateway_data" / "templates" / filename,
        ]
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"Template not found: {filename} (checked {', '.join(str(c) for c in candidates)})")


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def _load_structured_file(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() in (".yaml", ".yml"):
        parsed = yaml.safe_load(raw)
    else:
        parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}


def load_routing_config(path: Path | None = None, *, state_dir: Path | None = None) -> dict[str, Any]:
    """Load default routing.defaults.yaml merged with ~/.web-gateway/config.yaml (and legacy search-routing.json)."""
    default_tpl = find_template("routing.defaults.yaml", state_dir=None)
    defaults = _load_structured_file(default_tpl)

    if path is not None:
        p = Path(path)
        if p.is_file():
            return _deep_merge(defaults, _load_structured_file(p))
        return defaults

    env_rt = os.environ.get("WEB_GATEWAY_ROUTING", "").strip()
    if env_rt and Path(env_rt).is_file():
        return _deep_merge(defaults, _load_structured_file(Path(env_rt)))

    if state_dir is None:
        return defaults

    sdir = Path(state_dir)
    merged = defaults
    # Backward compatibility: read legacy search-routing.json budgets/network overrides without resurrecting retired searxng defaults
    legacy_json = sdir / "search-routing.json"
    user_yaml = sdir / "config.yaml"
    if user_yaml.is_file():
        merged = _deep_merge(merged, _load_structured_file(user_yaml))
    elif legacy_json.is_file():
        legacy = _load_structured_file(legacy_json)
        # Preserve user budget/network/ttl overrides; upgrade old v2.1 routes cleanly unless user customized non-default routes
        safe_legacy: dict[str, Any] = {}
        for sec in ("budgets", "cache_ttl_days", "circuit_breaker", "network"):
            if isinstance(legacy.get(sec), dict):
                safe_legacy[sec] = legacy[sec]
        merged = _deep_merge(merged, safe_legacy)
    return merged


def load_host_policy(state_dir: str | Path | None = None, *, home_dir: Path | None = None) -> dict[str, Any]:
    target = get_state_dir(state_dir, home_dir=home_dir) / "host-policy.json"
    if not target.is_file():
        return {}
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def mask_secret(val: str) -> str:
    if not val:
        return "<EMPTY>"
    if len(val) <= 8:
        return f"****(len:{len(val)})"
    return f"{val[:4]}****{val[-4:]}(len:{len(val)})"


def scrub_text(text: str, secrets_list: list[str] | None = None) -> str:
    cleaned = re.sub(r"token=[^\s&\"']+", "token=****", str(text or ""))
    for sec in secrets_list or []:
        if sec and len(sec) >= 8:
            cleaned = cleaned.replace(sec, "****")
    return cleaned


def load_dotenv_map(env_path: Path | None = None) -> dict[str, str]:
    target = env_path or (get_state_dir() / ".env")
    out: dict[str, str] = {}
    if not target.is_file():
        return out
    for raw_line in target.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def load_credentials(
    *,
    env_path: Path | None = None,
    dsh_cred_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    state_dir: str | Path | None = None,
    home_dir: Path | None = None,
    include_home: bool = True,
    extra_keys: Iterable[str] = (),
) -> dict[str, str]:
    """Load credentials dynamically from ~/.web-gateway/.env, env, and optional ~/.dsh/.credentials.yaml.

    Supports arbitrary auth_env keys declared in channels.yaml without editing Python allowlists.
    """
    env_map = env if env is not None else os.environ
    dotenv: dict[str, str] = {}
    if env_path is not None:
        dotenv.update(load_dotenv_map(Path(env_path)))
    else:
        candidates: list[Path] = []
        if include_home:
            candidates.append((home_dir or Path.home()) / ".web-gateway" / ".env")
        if state_dir is not None:
            candidates.append(Path(state_dir) / ".env")
        explicit_env_file = str(env_map.get("WEB_GATEWAY_ENV") or "").strip()
        if explicit_env_file:
            candidates.append(Path(explicit_env_file))
        seen_paths: set[str] = set()
        for cand in candidates:
            try:
                key = str(cand.resolve()).lower()
            except OSError:
                key = str(cand).lower()
            if key in seen_paths:
                continue
            seen_paths.add(key)
            dotenv.update(load_dotenv_map(cand))

    key_set: list[str] = list(GATEWAY_CRED_KEYS)
    for k in extra_keys:
        ks = str(k or "").strip()
        if ks and ks not in key_set:
            key_set.append(ks)
    # Also include any key explicitly placed inside ~/.web-gateway/.env (gateway-scoped file)
    for k in dotenv:
        if k not in key_set:
            key_set.append(k)

    creds: dict[str, str] = {}
    for k in key_set:
        val = str(env_map.get(k) or dotenv.get(k) or "").strip()
        if val:
            creds[k] = val

    if not creds.get("DEEPSEEK_API_KEY") and (dsh_cred_path is not None or include_home):
        cred_file = Path(dsh_cred_path) if dsh_cred_path is not None else ((home_dir or Path.home()) / ".dsh" / ".credentials.yaml")
        if cred_file.is_file():
            try:
                loaded = yaml.safe_load(cred_file.read_text(encoding="utf-8", errors="replace")) or {}
                refs = loaded.get("refs", {}) if isinstance(loaded, dict) else {}
                ds_key = str(refs.get("DEEPSEEK_API_KEY") or "").strip()
                if ds_key:
                    creds["DEEPSEEK_API_KEY"] = ds_key
            except Exception:
                pass
    return creds

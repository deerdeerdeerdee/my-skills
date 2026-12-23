# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "tzdata>=2024.1",
#   "pyyaml>=6.0",
# ]
# ///
"""Portable repo-hosted task scheduler & multi-agent headless failover CLI."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
from typing import Any, Callable, Iterator
import uuid
import zipfile
from zoneinfo import ZoneInfo

SCRIPTS_HERE = Path(__file__).resolve().parent
if str(SCRIPTS_HERE) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_HERE))

import agent_scheduler_pkg as v2_pkg  # noqa: E402
from agent_scheduler_pkg import config_store, quality_gate, repo_adapter, runner_engine, web_console  # noqa: E402

STATE_DIRNAME = ".agent-scheduler"
DEFAULT_RUNNER_ORDER = ["agy", "dsh", "codex", "claude"]
VALID_RUNNERS = tuple(DEFAULT_RUNNER_ORDER)
SKILL_ROOT = Path(__file__).resolve().parent.parent
PRIORITY_QUEUE_FILE = "priority-queue.json"
VALID_PRIORITY_STATUSES = ("approved", "done", "cancelled", "skipped")
VALID_DESKTOP_APPS = ("", "ego-lite")

VALID_PI_EFFORTS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
DEEPSEEK_OFFICIAL_EFFORTS = ("off", "low", "high", "max")
DEEPSEEK_OFFICIAL_MODELS = (
    {"id": "deepseek-flash", "name": "DeepSeek-V4.1-Flash", "efforts": list(DEEPSEEK_OFFICIAL_EFFORTS)},
    {"id": "deepseek-v4-pro", "name": "DeepSeek-V4-Pro", "efforts": list(DEEPSEEK_OFFICIAL_EFFORTS)},
)

DEFAULT_RUNNER_PROFILES: dict[str, dict[str, Any]] = {
    "agy": {
        "mode": "accept-edits",
        "model": "",
        "effort": "high",
        "skip_permissions": True,
    },
    "dsh": {
        "profile": "headless",
        "auto_discover_providers": True,
        "routes": [],
        "default_model": "",
        "default_effort": "max",
        "fallback_reasoning_effort": "high",
    },
    "codex": {
        "model": "",
        "reasoning_effort": "high",
        "approve_for_me": True,
        "bypass_sandbox": True,
        "disable_node_repl": True,
    },
    "claude": {
        "model": "",
        "effort": "max",
        "permission_mode": "bypassPermissions",
        "allowed_tools": "Read,Write,Edit,Glob,Grep",
    },
}

QUOTA_ERROR_RE = re.compile(
    r"(?:quota|rate[ _-]?limit|429|resource_exhausted|insufficient[ _-]?credits?|"
    r"out of credits?|capacity|overloaded|usage limit|limit exceeded)",
    re.IGNORECASE,
)
NEEDS_INPUT_RE = re.compile(r"NEEDS_HUMAN_INPUT\s*:\s*(.+)", re.IGNORECASE)


def configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def is_windows_gui_pe(exe_path: Path) -> bool | None:
    """Return True for Windows GUI subsystem (2), False for CUI/other PE, None if unreadable/non-PE."""
    try:
        with exe_path.open("rb") as f:
            dos = f.read(0x40)
            if len(dos) < 0x40 or dos[:2] != b"MZ":
                return None
            pe_off = struct.unpack_from("<I", dos, 0x3C)[0]
            f.seek(pe_off)
            pe = f.read(96)
            if len(pe) < 94 or pe[:4] != b"PE\x00\x00":
                return None
            magic = struct.unpack_from("<H", pe, 24)[0]
            if magic not in (0x10B, 0x20B):
                return None
            subsystem = struct.unpack_from("<H", pe, 24 + 68)[0]
            return subsystem == 2
    except (OSError, struct.error, ValueError):
        return None


def _read_pyvenv_home(venv_dir: Path) -> Path | None:
    cfg_path = venv_dir / "pyvenv.cfg"
    if not cfg_path.is_file():
        return None
    try:
        for line in cfg_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            if key.strip().lower() == "home" and val.strip():
                return Path(val.strip())
    except OSError:
        return None
    return None


def resolve_windows_pythonw(repo_root: Path | None = None) -> str:
    """Resolve a real Windows GUI pythonw.exe, bypassing uv's CUI pythonw.exe shim."""
    raw_candidates: list[Path] = []
    if repo_root is not None:
        repo_venv = repo_root / ".venv"
        raw_candidates.append(repo_venv / "Scripts" / "pythonw.exe")
        repo_home = _read_pyvenv_home(repo_venv)
        if repo_home is not None:
            raw_candidates.append(repo_home / "pythonw.exe")

    exe_path = Path(sys.executable)
    raw_candidates.append(exe_path.with_name("pythonw.exe"))
    exe_home = _read_pyvenv_home(exe_path.parent.parent)
    if exe_home is not None:
        raw_candidates.append(exe_home / "pythonw.exe")
    raw_candidates.append(Path(sys.base_prefix) / "pythonw.exe")
    which_pyw = shutil.which("pythonw")
    if which_pyw:
        raw_candidates.append(Path(which_pyw))

    candidates: list[Path] = []
    seen: set[str] = set()
    for cand in raw_candidates:
        key = os.path.normcase(str(cand))
        if key not in seen:
            seen.add(key)
            candidates.append(cand)

    for cand in candidates:
        if cand.is_file() and is_windows_gui_pe(cand) is True:
            return str(cand)
    for cand in candidates:
        if cand.is_file() and is_windows_gui_pe(cand) is None:
            return str(cand)
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return sys.executable


def windows_no_window_kwargs(enabled: bool = True, *, new_process_group: bool = False) -> dict[str, Any]:
    """Return subprocess kwargs that suppress console windows on Windows."""
    if sys.platform != "win32" or not enabled:
        return {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    if new_process_group:
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    kwargs: dict[str, Any] = {"creationflags": flags}
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    if startupinfo_cls is not None:
        si = startupinfo_cls()
        si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
        si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = si
    return kwargs


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def ensure_utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def to_utc_iso(value: dt.datetime) -> str:
    return ensure_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso(raw: str) -> dt.datetime:
    txt = raw.strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(txt)
    return ensure_utc(parsed)


def format_operator_time(value: dt.datetime, operator_tz: str = "Asia/Shanghai") -> str:
    tz = ZoneInfo(operator_tz)
    local_dt = ensure_utc(value).astimezone(tz)
    return f"{local_dt.strftime('%Y-%m-%d %H:%M')} ({operator_tz})"


def state_dir_for(repo_root: str | Path | None = None, state_dir: str | Path | None = None) -> Path:
    if state_dir:
        return Path(state_dir).resolve()
    root = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()
    return root / STATE_DIRNAME


def _parse_cron_field(token: str, min_val: int, max_val: int, *, map_seven: bool = False) -> tuple[bool, set[int]]:
    txt = token.strip()
    if txt == "*":
        vals = set(range(min_val, max_val + 1))
        if map_seven and 7 in vals:
            vals.discard(7)
            vals.add(0)
        return True, vals

    allowed: set[int] = set()
    for part in txt.split(","):
        p = part.strip()
        if not p:
            raise ValueError(f"Empty cron segment in '{token}'")
        step = 1
        if "/" in p:
            base, step_raw = p.split("/", 1)
            step = int(step_raw)
            if step <= 0:
                raise ValueError(f"Cron step must be positive in '{token}'")
        else:
            base = p

        if base == "*":
            lo, hi = min_val, max_val
        elif "-" in base:
            lo_raw, hi_raw = base.split("-", 1)
            lo, hi = int(lo_raw), int(hi_raw)
        else:
            val = int(base)
            lo, hi = val, val

        if lo > hi or lo < min_val or hi > max_val:
            raise ValueError(f"Cron value out of bounds [{min_val}..{max_val}] in '{token}'")
        for num in range(lo, hi + 1, step):
            allowed.add(0 if (map_seven and num == 7) else num)
    return False, allowed


def parse_cron_expr(expr: str) -> tuple[str, tuple[tuple[bool, set[int]], ...]]:
    tokens = (expr or "").strip().split()
    tz_name = "UTC"
    if tokens and tokens[0].startswith("CRON_TZ="):
        tz_name = tokens[0].split("=", 1)[1].strip() or "UTC"
        tokens = tokens[1:]
    if len(tokens) != 5:
        raise ValueError(f"Cron expression must have 5 fields (+ optional CRON_TZ): '{expr}'")
    ZoneInfo(tz_name)
    specs = (
        _parse_cron_field(tokens[0], 0, 59),
        _parse_cron_field(tokens[1], 0, 23),
        _parse_cron_field(tokens[2], 1, 31),
        _parse_cron_field(tokens[3], 1, 12),
        _parse_cron_field(tokens[4], 0, 7, map_seven=True),
    )
    return tz_name, specs


def cron_matches_utc(expr: str, dt_utc: dt.datetime) -> bool:
    tz_name, (m_spec, h_spec, dom_spec, mon_spec, dow_spec) = parse_cron_expr(expr)
    local_dt = ensure_utc(dt_utc).astimezone(ZoneInfo(tz_name))
    if local_dt.minute not in m_spec[1]:
        return False
    if local_dt.hour not in h_spec[1]:
        return False
    if local_dt.month not in mon_spec[1]:
        return False

    cron_dow = (local_dt.weekday() + 1) % 7
    dom_match = local_dt.day in dom_spec[1]
    dow_match = cron_dow in dow_spec[1]
    if (not dom_spec[0]) and (not dow_spec[0]):
        return dom_match or dow_match
    return dom_match and dow_match


def latest_due_slot(expr: str, now_utc: dt.datetime, lookback_minutes: int = 15) -> str | None:
    ref = ensure_utc(now_utc).replace(second=0, microsecond=0)
    for delta in range(max(0, lookback_minutes) + 1):
        cand = ref - dt.timedelta(minutes=delta)
        if cron_matches_utc(expr, cand):
            return cand.strftime("%Y-%m-%dT%H:%MZ")
    return None


@contextmanager
def file_lock(lock_path: Path, timeout_seconds: float = 10.0) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_seconds
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, f"pid={os.getpid()}\n".encode("ascii", errors="ignore"))
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for lock {lock_path}")
            time.sleep(0.05)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


@contextmanager
def _open_db(state_dir: Path) -> Iterator[sqlite3.Connection]:
    state_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / "state.db"
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS slot_leases (
                task_id TEXT NOT NULL,
                slot_key TEXT NOT NULL,
                run_id TEXT NOT NULL,
                status TEXT NOT NULL,
                runner TEXT NOT NULL DEFAULT '',
                trigger_source TEXT NOT NULL DEFAULT '',
                native_session_id TEXT NOT NULL DEFAULT '',
                resume_hint TEXT NOT NULL DEFAULT '',
                zero_token INTEGER NOT NULL DEFAULT 0,
                summary TEXT NOT NULL DEFAULT '',
                log_path TEXT NOT NULL DEFAULT '',
                started_at_utc TEXT NOT NULL,
                finished_at_utc TEXT NOT NULL DEFAULT '',
                expires_at_utc TEXT NOT NULL,
                operator_time TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (task_id, slot_key)
            );
            CREATE TABLE IF NOT EXISTS runner_health (
                runner TEXT PRIMARY KEY,
                cooldown_until_utc TEXT NOT NULL DEFAULT '',
                last_status TEXT NOT NULL DEFAULT 'ok',
                last_error TEXT NOT NULL DEFAULT '',
                updated_at_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS review_items (
                item_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                slot_key TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'human_input',
                title TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                created_at_utc TEXT NOT NULL,
                operator_time TEXT NOT NULL DEFAULT '',
                resolved_at_utc TEXT NOT NULL DEFAULT ''
            );
            """
        )
        yield conn
    finally:
        conn.close()


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _normalize_dsh_route_entry(
    raw: Any,
    *,
    default_model: str = "",
    default_effort: str = "max",
) -> dict[str, Any] | None:
    if isinstance(raw, str):
        prov = raw.strip()
        if not prov:
            return None
        return {"provider": prov, "model": default_model, "effort": default_effort, "enabled": True}
    if not isinstance(raw, dict):
        return None
    prov = str(raw.get("provider") or "").strip()
    if not prov:
        return None
    mod = str(raw.get("model") or default_model).strip()
    eff = str(raw.get("effort") if raw.get("effort") is not None else raw.get("reasoning_effort", default_effort)).strip().lower()
    return {
        "provider": prov,
        "model": mod,
        "effort": eff,
        "enabled": bool(raw.get("enabled", True)),
    }


def _merge_runner_profiles(raw_profiles: Any) -> dict[str, dict[str, Any]]:
    merged = copy.deepcopy(DEFAULT_RUNNER_PROFILES)
    if not isinstance(raw_profiles, dict):
        return merged
    for runner_name, override in raw_profiles.items():
        key = str(runner_name).strip().lower()
        if not key or not isinstance(override, dict):
            continue
        base = merged.get(key, {})
        base.update(copy.deepcopy(override))
        if key == "dsh":
            def_mod = str(base.get("default_model") or base.get("model") or "").strip()
            def_eff = str(base.get("default_effort") or base.get("reasoning_effort") or "max").strip().lower()
            base["default_model"] = def_mod
            base["default_effort"] = def_eff
            if "routes" in override and isinstance(override["routes"], list):
                norm_routes = []
                for rt in override["routes"]:
                    item = _normalize_dsh_route_entry(rt, default_model=def_mod, default_effort=def_eff)
                    if item:
                        norm_routes.append(item)
                base["routes"] = norm_routes
            elif any(k in override for k in ("providers", "model", "reasoning_effort")):
                legacy_provs = [str(p).strip() for p in (override.get("providers") or []) if str(p).strip()]
                norm_routes = [
                    {
                        "provider": p,
                        "model": "deepseek-flash" if (p == "deepseek-official" and def_mod == "deepseek-v4.1-flash") else def_mod,
                        "effort": def_eff,
                        "enabled": True,
                    }
                    for p in legacy_provs
                ]
                base["routes"] = norm_routes
        merged[key] = base
    return merged


def init_workspace(
    *,
    repo_root: str | Path | None = None,
    state_dir: str | Path | None = None,
    operator_tz: str = "Asia/Shanghai",
    runner_order: list[str] | None = None,
) -> dict[str, Any]:
    ZoneInfo(operator_tz)
    root = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()
    sdir = state_dir_for(root, state_dir)
    for sub in ("prompts", "inbox", "logs", "logs/runs", "bin", "tmp"):
        (sdir / sub).mkdir(parents=True, exist_ok=True)

    order = [r for r in (runner_order or DEFAULT_RUNNER_ORDER) if r in VALID_RUNNERS]
    if not order:
        order = list(DEFAULT_RUNNER_ORDER)

    reg_path = sdir / "registry.json"
    if not reg_path.is_file():
        _write_json_atomic(
            reg_path,
            {
                "schema_version": 1,
                "operator_timezone": operator_tz,
                "default_runner_order": order,
                "automations": [],
                "retired_automations": [],
            },
        )

    cfg_path = sdir / "config.json"
    if not cfg_path.is_file():
        _write_json_atomic(
            cfg_path,
            {
                "paused_all": False,
                "disabled_tasks": [],
                "runner_order": order,
                "runner_profiles": copy.deepcopy(DEFAULT_RUNNER_PROFILES),
                "cooldown_minutes": 30,
                "scheduler_installed": False,
                "platform": sys.platform,
            },
        )

    render_review_inbox(sdir, operator_tz=operator_tz)
    with _open_db(sdir):
        pass

    return {
        "ok": True,
        "repo_root": str(root),
        "state_dir": str(sdir),
        "operator_timezone": operator_tz,
        "runner_order": order,
    }


def _load_registry_and_config(sdir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    if not (sdir / "registry.json").is_file():
        init_workspace(state_dir=sdir)
    reg = _read_json(sdir / "registry.json", {"schema_version": 1, "operator_timezone": "Asia/Shanghai", "automations": [], "retired_automations": []})
    cfg = _read_json(sdir / "config.json", {"paused_all": False, "disabled_tasks": [], "runner_order": list(DEFAULT_RUNNER_ORDER), "cooldown_minutes": 30})
    cfg["runner_profiles"] = _merge_runner_profiles(cfg.get("runner_profiles"))
    return reg, cfg


_DYNAMIC_PREFIX_PLACEHOLDER_RE = re.compile(
    r"\{\{\s*(?:INPUT_PACKET_PATH|OUTPUT_JSON_PATH|RUN_ID|DATE|TIME|UTC|NOW|BEIJING_TIME)\s*\}\}",
    re.IGNORECASE,
)
_LOW_COST_SWEEP_ID_RE = re.compile(r"(?:sweep|scrape|qualif|webform|crawler|harvester)", re.IGNORECASE)


def _is_high_frequency_cron(cron_expr: str) -> bool:
    """Return True when cron triggers hourly or more often."""
    raw = (cron_expr or "").strip()
    if raw.upper().startswith("CRON_TZ="):
        parts = raw.split(None, 1)
        raw = parts[1].strip() if len(parts) == 2 else ""
    fields = raw.split()
    if len(fields) < 5:
        return False
    minute_f, hour_f = fields[0], fields[1]
    if minute_f.startswith("*/") or "," in minute_f:
        return True
    if hour_f == "*" or hour_f.startswith("*/"):
        return True
    return False


def lint_task_cache_and_cost(
    task_entry: dict[str, Any],
    prompt_text: str,
) -> list[dict[str, str]]:
    """Return non-blocking cache-friendliness and cost-efficiency hints for task creation & doctor."""
    hints: list[dict[str, str]] = []
    tid = str(task_entry.get("id") or "")
    cron = str(task_entry.get("cron") or "")
    precheck = str(task_entry.get("precheck_cmd") or "").strip()
    def_prof = str(task_entry.get("default_profile") or "").strip().lower()
    esc_prof = str(task_entry.get("escalation_profile") or "").strip().lower()

    top_lines = "\n".join((prompt_text or "").splitlines()[:10])
    if _DYNAMIC_PREFIX_PLACEHOLDER_RE.search(top_lines):
        hints.append(
            {
                "code": "dynamic_prefix_placeholder",
                "task_id": tid,
                "message": "Dynamic placeholder found in top 10 lines of prompt; move dynamic paths/timestamps to the tail to maximize cross-run prefix cache hits (DeepSeek/Codex/Claude).",
            }
        )
    if _is_high_frequency_cron(cron) and not precheck:
        hints.append(
            {
                "code": "high_freq_missing_precheck",
                "task_id": tid,
                "message": "High-frequency schedule has no --precheck-cmd; add a 0-Token Python/shell precheck to skip empty queues or unchanged state.",
            }
        )
    prompt_bytes = len((prompt_text or "").encode("utf-8"))
    if prompt_bytes > 12288:
        hints.append(
            {
                "code": "oversized_prompt_body",
                "task_id": tid,
                "message": f"Prompt body is {prompt_bytes // 1024} KB (>12 KB); offload reference rules into lazy-loaded skill references/ to cut Turn-1 cold-start tokens.",
            }
        )
    if (
        (def_prof == "deep-work" or _LOW_COST_SWEEP_ID_RE.search(tid))
        and esc_prof == "escalation-pro"
    ):
        hints.append(
            {
                "code": "heavy_escalation_on_sweep",
                "task_id": tid,
                "message": "Low-cost sweep/batch task escalates directly to 'escalation-pro'; consider routing escalation to mid-tier ('all-agy') to avoid burning flagship quota on scraping/CAPTCHA blocks.",
            }
        )
    return hints


def add_task(
    *,
    task_id: str,
    name: str,
    cron: str,
    prompt_text: str = "",
    prompt_source: str = "",
    precheck_cmd: str = "",
    timeout_seconds: int = 300,
    desktop_app: str = "",
    desktop_probe_cmd: str = "",
    desktop_launch_cmd: str = "",
    desktop_wait_seconds: int = 20,
    default_profile: str = "",
    escalation_profile: str = "",
    verify_cmd: str = "",
    exclusive_resource: str = "",
    repo_root: str | Path | None = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    parse_cron_expr(cron)
    tid = re.sub(r"[^a-zA-Z0-9_-]+", "-", task_id.strip()).strip("-").lower()
    if not tid:
        raise ValueError("task_id must not be empty")
    norm_desktop_app = (desktop_app or "").strip().lower()
    if norm_desktop_app not in VALID_DESKTOP_APPS:
        raise ValueError(f"Unsupported desktop_app: {desktop_app!r}; valid: {VALID_DESKTOP_APPS}")
    if prompt_source:
        content = Path(prompt_source).read_text(encoding="utf-8-sig")
    elif prompt_text:
        content = prompt_text
    else:
        raise ValueError("Either prompt_text or prompt_source is required")

    sdir = state_dir_for(repo_root, state_dir)
    reg, _ = _load_registry_and_config(sdir)
    automations = [a for a in reg.get("automations", []) if a.get("id") != tid]
    prompt_rel = f"prompts/{tid}.md"
    (sdir / prompt_rel).write_text(content.rstrip() + "\n", encoding="utf-8")

    entry: dict[str, Any] = {
        "id": tid,
        "display_name": name.strip() or tid,
        "cron": cron.strip(),
        "prompt_file": prompt_rel,
        "precheck_cmd": precheck_cmd.strip(),
        "timeout_seconds": int(timeout_seconds),
    }
    if norm_desktop_app:
        entry["desktop_app"] = norm_desktop_app
    if desktop_probe_cmd.strip():
        entry["desktop_probe_cmd"] = desktop_probe_cmd.strip()
    if desktop_launch_cmd.strip():
        entry["desktop_launch_cmd"] = desktop_launch_cmd.strip()
    if norm_desktop_app or desktop_probe_cmd.strip() or desktop_launch_cmd.strip():
        entry["desktop_wait_seconds"] = max(2, int(desktop_wait_seconds))
    if default_profile.strip():
        entry["default_profile"] = default_profile.strip()
    if escalation_profile.strip():
        entry["escalation_profile"] = escalation_profile.strip()
    if verify_cmd.strip():
        entry["verify_cmd"] = verify_cmd.strip()
    if exclusive_resource.strip():
        entry["exclusive_resource"] = exclusive_resource.strip()
    automations.append(entry)
    reg["automations"] = automations
    _write_json_atomic(sdir / "registry.json", reg)
    hints = lint_task_cache_and_cost(entry, content)
    return {"ok": True, "task": entry, "state_dir": str(sdir), "cost_cache_hints": hints}


def set_task_enabled(task_id: str, enabled: bool, *, state_dir: Path) -> dict[str, Any]:
    reg, cfg = _load_registry_and_config(state_dir)
    ids = {a.get("id") for a in reg.get("automations", [])}
    if task_id not in ids:
        return {"ok": False, "error": f"Unknown active task: {task_id}"}
    disabled = set(cfg.get("disabled_tasks") or [])
    if enabled:
        disabled.discard(task_id)
    else:
        disabled.add(task_id)
    cfg["disabled_tasks"] = sorted(disabled)
    _write_json_atomic(state_dir / "config.json", cfg)
    return {"ok": True, "task_id": task_id, "enabled": enabled}


def retire_task(
    task_id: str,
    *,
    reason: str = "",
    purge_files: bool = False,
    dry_run: bool = False,
    state_dir: Path,
) -> dict[str, Any]:
    reg, cfg = _load_registry_and_config(state_dir)
    op_tz = reg.get("operator_timezone", "Asia/Shanghai")
    automations = list(reg.get("automations") or [])
    retired = list(reg.get("retired_automations") or [])
    idx = next((i for i, a in enumerate(automations) if a.get("id") == task_id), -1)
    if idx < 0:
        if any(r.get("id") == task_id for r in retired):
            return {"ok": True, "already_retired": True, "task_id": task_id, "history_retained": True}
        return {"ok": False, "task_id": task_id, "error": f"Unknown task: {task_id}"}

    entry = dict(automations[idx])
    prompts_root = (state_dir / "prompts").resolve()
    prompt_rel = str(entry.get("prompt_file") or "")
    cand_prompt = (state_dir / prompt_rel).resolve() if prompt_rel else None
    deletable_prompt = cand_prompt if (purge_files and cand_prompt and cand_prompt.is_file() and prompts_root in cand_prompt.parents) else None

    now_u = utc_now()
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "task_id": task_id,
            "would_delete_files": [str(deletable_prompt)] if deletable_prompt else [],
            "history_retained": True,
        }

    automations.pop(idx)
    entry["retired_at_utc"] = to_utc_iso(now_u)
    entry["retired_at_operator_time"] = format_operator_time(now_u, op_tz)
    if reason:
        entry["retire_reason"] = reason
    deleted: list[str] = []
    if deletable_prompt is not None:
        deletable_prompt.unlink()
        deleted.append(str(deletable_prompt))
        entry["files_purged"] = True
        entry.pop("prompt_file", None)

    retired.append(entry)
    reg["automations"] = automations
    reg["retired_automations"] = retired
    _write_json_atomic(state_dir / "registry.json", reg)

    disabled = [x for x in (cfg.get("disabled_tasks") or []) if x != task_id]
    if disabled != (cfg.get("disabled_tasks") or []):
        cfg["disabled_tasks"] = disabled
        _write_json_atomic(state_dir / "config.json", cfg)

    return {
        "ok": True,
        "task_id": task_id,
        "retired_at_utc": entry["retired_at_utc"],
        "retired_at_operator_time": entry["retired_at_operator_time"],
        "deleted_files": deleted,
        "history_retained": True,
    }


def acquire_slot_lease(
    state_dir: Path,
    *,
    task_id: str,
    slot_key: str,
    trigger_source: str,
    operator_tz: str,
    ttl_seconds: int = 1800,
    now_utc: dt.datetime | None = None,
    force: bool = False,
) -> dict[str, Any]:
    ref = ensure_utc(now_utc or utc_now())
    now_iso = to_utc_iso(ref)
    exp_iso = to_utc_iso(ref + dt.timedelta(seconds=max(60, ttl_seconds)))
    run_id = f"{task_id}-{ref.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
    op_str = format_operator_time(ref, operator_tz)

    with _open_db(state_dir) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT run_id, status, expires_at_utc FROM slot_leases WHERE task_id = ? AND slot_key = ?",
                (task_id, slot_key),
            ).fetchone()
            if row and not force:
                st = str(row["status"])
                if st in ("succeeded", "skipped_precheck", "needs_human_input") or (
                    st == "running" and str(row["expires_at_utc"]) > now_iso
                ):
                    conn.execute("ROLLBACK")
                    return {"acquired": False, "reason": "already_claimed", "existing_run_id": row["run_id"], "status": st}

            conn.execute(
                """
                INSERT OR REPLACE INTO slot_leases (
                    task_id, slot_key, run_id, status, trigger_source,
                    started_at_utc, expires_at_utc, operator_time
                ) VALUES (?, ?, ?, 'running', ?, ?, ?, ?)
                """,
                (task_id, slot_key, run_id, trigger_source, now_iso, exp_iso, op_str),
            )
            conn.execute("COMMIT")
            return {"acquired": True, "run_id": run_id, "operator_time": op_str}
        except Exception:
            conn.execute("ROLLBACK")
            raise


def finish_slot_lease(
    state_dir: Path,
    *,
    run_id: str,
    status: str,
    runner: str = "",
    native_session_id: str = "",
    resume_hint: str = "",
    zero_token: bool = False,
    summary: str = "",
    log_path: str = "",
    now_utc: dt.datetime | None = None,
) -> None:
    fin = to_utc_iso(ensure_utc(now_utc or utc_now()))
    with _open_db(state_dir) as conn:
        conn.execute(
            """
            UPDATE slot_leases
            SET status = ?, runner = ?, native_session_id = ?, resume_hint = ?,
                zero_token = ?, summary = ?, log_path = ?, finished_at_utc = ?
            WHERE run_id = ?
            """,
            (status, runner, native_session_id, resume_hint, 1 if zero_token else 0, summary[:800], log_path, fin, run_id),
        )


def get_runner_health(
    state_dir: Path,
    *,
    runners: list[str] | None = None,
    now_utc: dt.datetime | None = None,
) -> dict[str, dict[str, Any]]:
    ref_iso = to_utc_iso(ensure_utc(now_utc or utc_now()))
    out = {
        r: {"runner": r, "in_cooldown": False, "cooldown_until_utc": "", "last_status": "ok", "last_error": ""}
        for r in (runners or DEFAULT_RUNNER_ORDER)
    }
    if not (state_dir / "state.db").is_file():
        return out
    with _open_db(state_dir) as conn:
        for row in conn.execute("SELECT * FROM runner_health").fetchall():
            r = str(row["runner"])
            cd = str(row["cooldown_until_utc"] or "")
            out[r] = {
                "runner": r,
                "in_cooldown": bool(cd and cd > ref_iso),
                "cooldown_until_utc": cd,
                "last_status": str(row["last_status"] or "ok"),
                "last_error": str(row["last_error"] or ""),
            }
    return out


def record_runner_result(
    state_dir: Path,
    *,
    runner: str,
    ok: bool,
    error: str = "",
    quota_hit: bool = False,
    cooldown_minutes: int = 30,
    now_utc: dt.datetime | None = None,
) -> None:
    ref = ensure_utc(now_utc or utc_now())
    cd_iso = to_utc_iso(ref + dt.timedelta(minutes=max(1, cooldown_minutes))) if quota_hit else ""
    status = "ok" if ok else ("cooldown" if quota_hit else "error")
    with _open_db(state_dir) as conn:
        conn.execute(
            """
            INSERT INTO runner_health (runner, cooldown_until_utc, last_status, last_error, updated_at_utc)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(runner) DO UPDATE SET
                cooldown_until_utc = CASE WHEN excluded.cooldown_until_utc != '' THEN excluded.cooldown_until_utc ELSE '' END,
                last_status = excluded.last_status,
                last_error = excluded.last_error,
                updated_at_utc = excluded.updated_at_utc
            """,
            (runner, cd_iso, status, error[:400], to_utc_iso(ref)),
        )


def peek_slot_status(
    state_dir: Path,
    *,
    task_id: str,
    slot_key: str,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Read-only check whether a (task_id, slot_key) lease is already finished or actively running."""
    if not (state_dir / "state.db").is_file():
        return {"claimed": False, "reason": "unseen", "status": ""}
    ref_iso = to_utc_iso(ensure_utc(now_utc or utc_now()))
    with _open_db(state_dir) as conn:
        row = conn.execute(
            "SELECT run_id, status, expires_at_utc FROM slot_leases WHERE task_id = ? AND slot_key = ?",
            (task_id, slot_key),
        ).fetchone()
    if not row:
        return {"claimed": False, "reason": "unseen", "status": ""}
    st = str(row["status"] or "")
    if st in ("succeeded", "skipped_precheck", "needs_human_input"):
        return {"claimed": True, "reason": f"already_{st}", "status": st, "run_id": row["run_id"]}
    if st == "running" and str(row["expires_at_utc"] or "") > ref_iso:
        return {"claimed": True, "reason": "already_running", "status": st, "run_id": row["run_id"]}
    return {"claimed": False, "reason": f"retryable_{st or 'unknown'}", "status": st, "run_id": row["run_id"]}


def reset_runner_health(state_dir: Path, runner: str = "") -> int:
    """Clear stale cooldown/error state in runner_health for one or all runners."""
    if not (state_dir / "state.db").is_file():
        return 0
    now_iso = to_utc_iso(utc_now())
    target = (runner or "").strip().lower()
    with _open_db(state_dir) as conn:
        if target:
            cur = conn.execute(
                "UPDATE runner_health SET cooldown_until_utc = '', last_status = 'ok', last_error = '', updated_at_utc = ? WHERE runner = ?",
                (now_iso, target),
            )
        else:
            cur = conn.execute(
                "UPDATE runner_health SET cooldown_until_utc = '', last_status = 'ok', last_error = '', updated_at_utc = ?",
                (now_iso,),
            )
        return int(cur.rowcount)


def _operator_tz_for(state_dir: Path) -> str:
    reg_path = state_dir / "registry.json"
    if reg_path.is_file():
        reg = _read_json(reg_path, {})
        if isinstance(reg, dict) and reg.get("operator_timezone"):
            return str(reg["operator_timezone"])
    return "Asia/Shanghai"


def _normalize_task_id_filter(raw: str) -> str:
    txt = (raw or "").strip()
    if not txt:
        return ""
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", txt).strip("-").lower()


def _priority_queue_path(state_dir: Path) -> Path:
    return state_dir / PRIORITY_QUEUE_FILE


def list_priority_items(
    state_dir: Path,
    *,
    task_id: str = "",
    include_closed: bool = False,
    due_only: bool = False,
    now_utc: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    qpath = _priority_queue_path(state_dir)
    if not qpath.is_file():
        return []
    raw = _read_json(qpath, [])
    if not isinstance(raw, list):
        return []
    ref = ensure_utc(now_utc or utc_now())
    norm_tid = _normalize_task_id_filter(task_id)
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        item_tid = _normalize_task_id_filter(str(item.get("task_id") or ""))
        if norm_tid and item_tid and item_tid != norm_tid:
            continue
        st = str(item.get("status") or "").strip().lower()
        if not include_closed and st != "approved":
            continue
        if due_only:
            nb_raw = str(item.get("not_before_utc") or "").strip()
            if nb_raw:
                try:
                    if parse_utc_iso(nb_raw) > ref:
                        continue
                except ValueError:
                    pass
        out.append(item)
    return out


def enqueue_priority_item(
    state_dir: Path,
    *,
    task_id: str,
    title: str,
    payload: Any = None,
    item_id: str = "",
    not_before_utc: str = "",
    approved_by: str = "operator",
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    title_s = (title or "").strip()
    if not title_s:
        raise ValueError("title must not be empty")
    ref = ensure_utc(now_utc or utc_now())
    nb_iso = ""
    if (not_before_utc or "").strip():
        nb_iso = to_utc_iso(parse_utc_iso(not_before_utc))
    norm_tid = _normalize_task_id_filter(task_id)
    iid = (item_id or "").strip() or f"prio-{ref.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    qpath = _priority_queue_path(state_dir)
    rec: dict[str, Any] = {
        "id": iid,
        "task_id": norm_tid,
        "title": title_s,
        "payload": payload if payload is not None else {},
        "status": "approved",
        "approved_by": (approved_by or "operator").strip(),
        "approved_at_utc": to_utc_iso(ref),
        "not_before_utc": nb_iso,
        "note": "",
        "updated_at_utc": to_utc_iso(ref),
    }
    state_dir.mkdir(parents=True, exist_ok=True)
    with file_lock(state_dir / "priority-queue.lock"):
        raw = _read_json(qpath, [])
        items = [x for x in raw if isinstance(x, dict) and str(x.get("id") or "") != iid] if isinstance(raw, list) else []
        items.append(rec)
        _write_json_atomic(qpath, items)
    op_tz = _operator_tz_for(state_dir)
    inbox_path = render_review_inbox(state_dir, operator_tz=op_tz)
    return {"ok": True, "item": rec, "queue_path": str(qpath), "inbox_path": str(inbox_path)}


def update_priority_item_status(
    state_dir: Path,
    item_id: str,
    *,
    status: str,
    note: str = "",
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    st = (status or "").strip().lower()
    if st not in VALID_PRIORITY_STATUSES:
        raise ValueError(f"Invalid priority status: {status!r}; valid: {VALID_PRIORITY_STATUSES}")
    ref = ensure_utc(now_utc or utc_now())
    qpath = _priority_queue_path(state_dir)
    if not qpath.is_file():
        return {"ok": False, "error": f"Priority queue not found: {qpath}"}
    matched: dict[str, Any] | None = None
    with file_lock(state_dir / "priority-queue.lock"):
        raw = _read_json(qpath, [])
        items = list(raw) if isinstance(raw, list) else []
        for item in items:
            if isinstance(item, dict) and str(item.get("id") or "").strip() == item_id.strip():
                item["status"] = st
                item["updated_at_utc"] = to_utc_iso(ref)
                if note.strip():
                    item["note"] = note.strip()
                if st == "done":
                    item["completed_at_utc"] = to_utc_iso(ref)
                matched = dict(item)
                break
        if matched is not None:
            _write_json_atomic(qpath, items)
    if matched is None:
        return {"ok": False, "error": f"Priority item not found: {item_id}"}
    op_tz = _operator_tz_for(state_dir)
    inbox_path = render_review_inbox(state_dir, operator_tz=op_tz)
    return {"ok": True, "item": matched, "inbox_path": str(inbox_path)}


def render_review_inbox(state_dir: Path, *, operator_tz: str = "Asia/Shanghai") -> Path:
    inbox_path = state_dir / "inbox" / "REVIEW_INBOX.md"
    inbox_path.parent.mkdir(parents=True, exist_ok=True)
    open_rows: list[dict[str, Any]] = []
    if (state_dir / "state.db").is_file():
        with _open_db(state_dir) as conn:
            open_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM review_items WHERE status = 'open' ORDER BY created_at_utc DESC"
                ).fetchall()
            ]
    pending_prio = list_priority_items(state_dir, include_closed=False)
    lines = [
        "# Scheduled Task Review Inbox",
        "",
        f"- Updated: {format_operator_time(utc_now(), operator_tz)}",
        f"- Open items: {len(open_rows)} | Pending priority items: {len(pending_prio)}",
        "",
    ]
    if not open_rows:
        lines.append("No pending human review items.")
    else:
        for row in open_rows:
            lines.append(f"## [{row['item_id']}] {row['title']}")
            lines.append(f"- Task: `{row['task_id']}` | Slot: `{row['slot_key']}` | Created: {row['operator_time']}")
            if row.get("details"):
                lines.append(f"- Context: {row['details']}")
            lines.append("")
    if pending_prio:
        lines.extend(["", "## Priority Override Queue", ""])
        for item in pending_prio:
            target = str(item.get("task_id") or "") or "ALL"
            nb = f" | not_before={item['not_before_utc']}" if item.get("not_before_utc") else ""
            lines.append(f"- `{item['id']}` (`{target}`) **{item['title']}** | approved_by={item.get('approved_by', 'operator')}{nb}")
    inbox_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return inbox_path


def record_review_item(
    state_dir: Path,
    *,
    task_id: str,
    slot_key: str,
    title: str,
    details: str,
    operator_tz: str,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    ref = ensure_utc(now_utc or utc_now())
    item_id = f"rev-{ref.strftime('%Y%m%d%H%M')}-{uuid.uuid4().hex[:5]}"
    op_str = format_operator_time(ref, operator_tz)
    with _open_db(state_dir) as conn:
        conn.execute(
            """
            INSERT INTO review_items (item_id, task_id, slot_key, kind, title, details, status, created_at_utc, operator_time)
            VALUES (?, ?, ?, 'human_input', ?, ?, 'open', ?, ?)
            """,
            (item_id, task_id, slot_key, title[:200], details[:1000], to_utc_iso(ref), op_str),
        )
    inbox_path = render_review_inbox(state_dir, operator_tz=operator_tz)
    return {"item_id": item_id, "inbox_path": str(inbox_path)}


def resolve_review_item(state_dir: Path, item_id: str, *, operator_tz: str = "Asia/Shanghai") -> dict[str, Any]:
    with _open_db(state_dir) as conn:
        cur = conn.execute(
            "UPDATE review_items SET status = 'resolved', resolved_at_utc = ? WHERE item_id = ? AND status = 'open'",
            (to_utc_iso(utc_now()), item_id),
        )
        changed = cur.rowcount
    inbox_path = render_review_inbox(state_dir, operator_tz=operator_tz)
    return {"ok": changed > 0, "item_id": item_id, "resolved": changed > 0, "inbox_path": str(inbox_path)}


def resolve_runner_binary(runner: str) -> str:
    candidates = [runner]
    if sys.platform == "win32":
        candidates = [f"{runner}.exe", f"{runner}.cmd", runner]
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
    return ""


def _normalize_yaml_keys(obj: Any) -> Any:
    """Fix PyYAML 1.1 unquoted 'off'/'on' boolean keys back to strings for YAML 1.2."""
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            if k is False:
                nk: Any = "off"
            elif k is True:
                nk = "on"
            else:
                nk = k
            out[nk] = _normalize_yaml_keys(v)
        return out
    if isinstance(obj, list):
        return [_normalize_yaml_keys(x) for x in obj]
    return obj


def _dsh_home_dir(dsh_home: Path | None = None) -> Path:
    return Path(dsh_home) if dsh_home else (Path.home() / ".dsh")


def _load_dsh_profile_entries(profile: str, *, dsh_home: Path | None = None) -> list[dict[str, Any]]:
    patch_path = _dsh_home_dir(dsh_home) / "profiles" / profile / "cordis.patch.yml"
    if not patch_path.is_file():
        return []
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        return []

    class _PermissiveLoader(yaml.SafeLoader):
        pass

    _PermissiveLoader.add_multi_constructor("!", lambda loader, suffix, node: str(node.value))
    try:
        raw = yaml.load(patch_path.read_text(encoding="utf-8", errors="replace"), Loader=_PermissiveLoader)
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    return _normalize_yaml_keys(raw)


def _list_dsh_credential_key_names(dsh_home: Path | None = None) -> set[str]:
    """Read ONLY credential reference names from ~/.dsh/.credentials.yaml and env (never read values)."""
    names: set[str] = {k for k in ("DEEPSEEK_API_KEY",) if str(os.environ.get(k) or "").strip()}
    cred_path = _dsh_home_dir(dsh_home) / ".credentials.yaml"
    if not cred_path.is_file():
        return names
    try:
        for line in cred_path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"^\s{2,6}([A-Za-z_][A-Za-z0-9_.-]*)\s*:\s*(\S+)?", line)
            if m and m.group(1) not in {"version", "records", "refs"}:
                names.add(m.group(1))
    except OSError:
        pass
    return names


def _extract_pi_providers_from_profile(profile: str, *, dsh_home: Path | None = None) -> dict[str, dict[str, Any]]:
    entries = _load_dsh_profile_entries(profile, dsh_home=dsh_home)
    llm_entry = next((e for e in entries if isinstance(e, dict) and e.get("id") == "llm-pi-ai"), None)
    if not isinstance(llm_entry, dict):
        return {}
    provs = ((llm_entry.get("config") or {}).get("providers") or {})
    if not isinstance(provs, dict):
        return {}
    return {str(k): copy.deepcopy(v) for k, v in provs.items() if isinstance(v, dict)}


def _merge_pi_model_items(base_models: Any, extra_models: Any) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    if isinstance(base_models, list):
        for m in base_models:
            if isinstance(m, dict):
                mc = copy.deepcopy(m)
                mid = str(mc.get("id") or "")
                merged.append(mc)
                if mid:
                    by_id[mid] = mc
    if isinstance(extra_models, list):
        for m in extra_models:
            if not isinstance(m, dict):
                continue
            mc = copy.deepcopy(m)
            mid = str(mc.get("id") or "")
            if mid and mid in by_id:
                existing = by_id[mid]
                ex_eff = existing.get("reasoningEfforts")
                extra_eff = mc.get("reasoningEfforts")
                if isinstance(ex_eff, dict) and isinstance(extra_eff, dict):
                    merged_eff = dict(ex_eff)
                    for ek, ev in extra_eff.items():
                        if ek not in merged_eff:
                            merged_eff[ek] = ev
                    existing["reasoningEfforts"] = merged_eff
                for k, v in mc.items():
                    if k not in existing:
                        existing[k] = v
            else:
                merged.append(mc)
                if mid:
                    by_id[mid] = mc
    return merged


def _collect_dsh_merged_pi_providers(
    *,
    profile: str = "headless",
    dsh_home: Path | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, list[str]]]:
    primary_provs = _extract_pi_providers_from_profile(profile, dsh_home=dsh_home)
    merged = copy.deepcopy(primary_provs)
    sources: dict[str, list[str]] = {p: [profile] for p in primary_provs}

    for extra_prof in ("desktop", "web", "headless"):
        if extra_prof == profile:
            continue
        extra_provs = _extract_pi_providers_from_profile(extra_prof, dsh_home=dsh_home)
        for pname, dcfg in extra_provs.items():
            if pname in merged:
                if extra_prof not in sources.setdefault(pname, []):
                    sources[pname].append(extra_prof)
                hcfg = merged[pname]
                hcfg["models"] = _merge_pi_model_items(hcfg.get("models"), dcfg.get("models"))
                for k, v in dcfg.items():
                    if k not in hcfg:
                        hcfg[k] = copy.deepcopy(v)
            else:
                merged[pname] = copy.deepcopy(dcfg)
                sources[pname] = [extra_prof]
    return merged, primary_provs, sources


def _dsh_provider_signature(cfg: dict[str, Any]) -> dict[str, Any]:
    models = sorted(
        str(m.get("id") or "").strip()
        for m in (cfg.get("models") or [])
        if isinstance(m, dict) and str(m.get("id") or "").strip()
    )
    hdrs = cfg.get("headers")
    return {
        "displayName": str(cfg.get("displayName") or ""),
        "api": str(cfg.get("api") or ""),
        "baseURL": str(cfg.get("baseURL") or ""),
        "apiKeyEnv": str(cfg.get("apiKeyEnv") or ""),
        "headers_keys": sorted(str(k) for k in hdrs.keys()) if isinstance(hdrs, dict) else [],
        "models": models,
    }


def inspect_dsh_profile_drift(dsh_home: Path | None = None) -> dict[str, Any]:
    """Compare redacted llm-pi-ai provider definitions across ~/.dsh/profiles/{desktop,web,headless}."""
    base = _dsh_home_dir(dsh_home) / "profiles"
    profiles_found: list[str] = []
    by_prof: dict[str, dict[str, dict[str, Any]]] = {}
    for prof in ("desktop", "web", "headless"):
        pf = base / prof / "cordis.patch.yml"
        if pf.is_file():
            profiles_found.append(prof)
            by_prof[prof] = _extract_pi_providers_from_profile(prof, dsh_home=dsh_home)

    all_providers = sorted({pname for provs in by_prof.values() for pname in provs})
    drifted: list[dict[str, Any]] = []
    missing_in: dict[str, list[str]] = {}

    for pname in all_providers:
        present_sigs: dict[str, dict[str, Any]] = {}
        missing_profs: list[str] = []
        for prof in profiles_found:
            pcfg = by_prof[prof].get(pname)
            if pcfg is None:
                missing_profs.append(prof)
            else:
                present_sigs[prof] = _dsh_provider_signature(pcfg)
        if missing_profs:
            missing_in[pname] = missing_profs
        unique_blobs = {json.dumps(sig, sort_keys=True, ensure_ascii=False) for sig in present_sigs.values()}
        if len(unique_blobs) > 1 or (missing_profs and len(profiles_found) >= 2):
            drifted.append({"provider": pname, "missing_in": missing_profs, "by_profile": present_sigs})

    return {
        "profiles_found": profiles_found,
        "in_sync": len(drifted) == 0 and len(missing_in) == 0,
        "drifted_providers": drifted,
        "missing_in": missing_in,
    }


_DSH_LLM_START_RE = re.compile(r"^-\s+id:\s*llm-pi-ai\s*(?:#.*)?$")
_DSH_TOP_ITEM_RE = re.compile(r"^-\s+")


def _extract_raw_llm_block(lines: list[str]) -> tuple[int, int] | None:
    start_idx = next((idx for idx, line in enumerate(lines) if _DSH_LLM_START_RE.match(line.rstrip("\r\n"))), None)
    if start_idx is None:
        return None
    end_idx = len(lines)
    for idx in range(start_idx + 1, len(lines)):
        if _DSH_TOP_ITEM_RE.match(lines[idx]):
            end_idx = idx
            break
    return start_idx, end_idx


def align_dsh_profiles(
    source_profile: str,
    *,
    dsh_home: Path | None = None,
) -> dict[str, Any]:
    """Copy the raw `- id: llm-pi-ai` block from source_profile to sibling dsh profiles with .bak backups."""
    src_name = (source_profile or "").strip().lower()
    if src_name not in ("desktop", "web", "headless"):
        raise ValueError(f"Unsupported source_profile: {source_profile!r}")

    profiles_root = _dsh_home_dir(dsh_home) / "profiles"
    src_path = profiles_root / src_name / "cordis.patch.yml"
    if not src_path.is_file():
        raise ValueError(f"Source profile patch file not found: {src_path}")

    src_lines = src_path.read_text(encoding="utf-8").splitlines(keepends=True)
    span = _extract_raw_llm_block(src_lines)
    if span is None:
        raise ValueError(f"Source profile {src_name!r} has no '- id: llm-pi-ai' block")
    src_block = list(src_lines[span[0] : span[1]])
    if src_block and not src_block[-1].endswith(("\n", "\r\n")):
        src_block[-1] += "\n"

    stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
    updated: list[str] = []
    backups: list[str] = []

    for tgt_name in ("desktop", "web", "headless"):
        if tgt_name == src_name:
            continue
        tgt_path = profiles_root / tgt_name / "cordis.patch.yml"
        if not tgt_path.is_file():
            continue
        raw_tgt = tgt_path.read_text(encoding="utf-8")
        bak_path = tgt_path.with_name(f"cordis.patch.yml.bak.{stamp}")
        bak_path.write_text(raw_tgt, encoding="utf-8")
        backups.append(str(bak_path))

        tgt_lines = raw_tgt.splitlines(keepends=True)
        tspan = _extract_raw_llm_block(tgt_lines)
        if tspan is not None:
            new_lines = tgt_lines[: tspan[0]] + src_block + tgt_lines[tspan[1] :]
        else:
            if tgt_lines and not tgt_lines[-1].endswith(("\n", "\r\n")):
                tgt_lines[-1] += "\n"
            new_lines = tgt_lines + src_block

        tmp_path = tgt_path.with_name(f".cordis.patch.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
        tmp_path.write_text("".join(new_lines), encoding="utf-8")
        os.replace(tmp_path, tgt_path)
        updated.append(tgt_name)

    return {
        "ok": True,
        "source": src_name,
        "updated_profiles": updated,
        "backups": backups,
        "drift": inspect_dsh_profile_drift(dsh_home),
    }


def _detect_local_gateway_flavor(base_url: str) -> str:
    """Detect local gateway label from a configured base URL without hardcoding vendor coupling."""
    u = (base_url or "").strip().lower()
    if not u:
        return ""
    if ":3425" in u:
        return "Magpie"
    if ":15721" in u:
        return "CC Switch"
    if "127.0.0.1" in u or "localhost" in u:
        return "Local"
    return ""


def _discover_claude_gateway_catalog(home: Path) -> tuple[list[dict[str, Any]], str]:
    """Read Claude Code's local settings.json to discover live tier slots and gateway routing groups."""
    default_efforts = ["off", "low", "medium", "high", "max"]
    models_out: list[dict[str, Any]] = []
    seen: set[str] = set()
    flavor = ""

    def _add(mid: str, name: str = "", efforts: list[str] | None = None) -> None:
        clean = (mid or "").strip()
        if not clean or clean in seen:
            return
        seen.add(clean)
        models_out.append({"id": clean, "name": (name or clean), "efforts": efforts or list(default_efforts)})

    claude_cfg = home / ".claude" / "settings.json"
    cobj: dict[str, Any] = {}
    if claude_cfg.is_file():
        try:
            raw = json.loads(claude_cfg.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                cobj = raw
        except (OSError, json.JSONDecodeError):
            cobj = {}

    env = cobj.get("env") if isinstance(cobj.get("env"), dict) else {}
    flavor = _detect_local_gateway_flavor(str(env.get("ANTHROPIC_BASE_URL") or ""))

    cfg_model = str(cobj.get("model") or "").strip()
    if cfg_model:
        _add(cfg_model, cfg_model, default_efforts)

    slot_map = {
        "opus": str(env.get("ANTHROPIC_DEFAULT_OPUS_MODEL") or "").strip(),
        "sonnet": str(env.get("ANTHROPIC_DEFAULT_SONNET_MODEL") or "").strip(),
        "haiku": str(env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL") or "").strip(),
    }
    for slot, target in slot_map.items():
        label = f"{slot} → {target}" if target and target != slot else slot
        _add(slot, label, default_efforts)

    # Parse gateway-published CLAUDE_CODE_MODEL_CAPABILITIES (e.g. "group/claude-opus-5.5=effort,xhigh_effort,max_effort;...")
    caps_raw = str(env.get("CLAUDE_CODE_MODEL_CAPABILITIES") or "").strip()
    cap_entries: list[tuple[str, list[str]]] = []
    if caps_raw:
        for item in caps_raw.split(";"):
            part = item.strip()
            if not part or "=" not in part:
                continue
            mid, caps_s = part.split("=", 1)
            mid = mid.strip()
            if not mid:
                continue
            caps = {c.strip().lower() for c in caps_s.split(",") if c.strip()}
            effs = ["off", "low", "medium", "high"]
            if "xhigh_effort" in caps:
                effs.append("xhigh")
            if "max_effort" in caps or not caps:
                effs.append("max")
            cap_entries.append((mid, effs))

    # Prioritize logical routing groups (group/* and auto/*) ahead of any raw provider models.
    # Filter Magpie's internal synthetic alias entries (mythos-magpie-<digits>) from the picker.
    for mid, effs in sorted(cap_entries, key=lambda kv: (0 if kv[0].startswith(("group/", "auto/")) else 1)):
        if re.match(r"^mythos-magpie-\d+$", mid, re.IGNORECASE):
            continue
        _add(mid, mid, effs)

    for target in slot_map.values():
        if target:
            _add(target, target, default_efforts)

    return models_out, flavor


def _discover_codex_gateway_catalog(home: Path) -> tuple[list[dict[str, Any]], str]:
    """Read Codex's local config.toml and optional model_catalog_json to discover live gateway models."""
    default_efforts = ["low", "medium", "high", "xhigh"]
    valid_eff_set = {"minimal", "low", "medium", "high", "xhigh", "max"}
    models_out: list[dict[str, Any]] = []
    seen: set[str] = set()
    flavor = ""

    def _add(mid: str, name: str = "", efforts: list[str] | None = None) -> None:
        clean = (mid or "").strip()
        if not clean or clean in seen:
            return
        seen.add(clean)
        models_out.append({"id": clean, "name": (name or clean), "efforts": efforts or list(default_efforts)})

    codex_dir = home / ".codex"
    codex_cfg = codex_dir / "config.toml"
    cfg_model = ""
    catalog_rel = ""
    if codex_cfg.is_file():
        try:
            for line in codex_cfg.read_text(encoding="utf-8", errors="replace").splitlines():
                if not cfg_model:
                    m = re.match(r'^\s*model\s*=\s*["\']([^"\']+)["\']', line)
                    if m and m.group(1).strip():
                        cfg_model = m.group(1).strip()
                if not catalog_rel:
                    mc = re.match(r'^\s*model_catalog_json\s*=\s*["\']([^"\']+)["\']', line)
                    if mc and mc.group(1).strip():
                        catalog_rel = mc.group(1).strip()
                if not flavor:
                    mu = re.match(r'^\s*(?:openai_base_url|base_url)\s*=\s*["\']([^"\']+)["\']', line)
                    if mu and mu.group(1).strip():
                        flavor = _detect_local_gateway_flavor(mu.group(1).strip())
        except OSError:
            pass

    catalog_entries: list[tuple[str, str, list[str]]] = []
    if catalog_rel:
        cat_path = Path(catalog_rel)
        if not cat_path.is_absolute():
            cat_path = codex_dir / cat_path
        if cat_path.is_file():
            try:
                raw_cat = json.loads(cat_path.read_text(encoding="utf-8-sig"))
                items = raw_cat.get("models", []) if isinstance(raw_cat, dict) else (raw_cat if isinstance(raw_cat, list) else [])
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    slug = str(item.get("slug") or item.get("id") or "").strip()
                    if not slug:
                        continue
                    disp = str(item.get("display_name") or item.get("name") or slug).strip()
                    raw_levels = item.get("supported_reasoning_levels") or []
                    effs: list[str] = []
                    for lv in raw_levels:
                        ev = str(lv.get("effort") if isinstance(lv, dict) else lv).strip().lower()
                        if ev in valid_eff_set and ev not in effs:
                            effs.append(ev)
                    catalog_entries.append((slug, disp, effs or list(default_efforts)))
            except (OSError, json.JSONDecodeError):
                pass

    cat_by_id = {slug: (disp, effs) for slug, disp, effs in catalog_entries}
    if cfg_model:
        disp, effs = cat_by_id.get(cfg_model, (cfg_model, default_efforts))
        _add(cfg_model, disp, effs)

    # Put routing groups (group/* and auto/*) first, skip internal placeholder slugs unless configured
    internal_skip = {"codex-auto-review", "gpt-reserve"}
    for slug, disp, effs in catalog_entries:
        if slug.startswith(("group/", "auto/")):
            _add(slug, disp, effs)
    for slug, disp, effs in catalog_entries:
        if not slug.startswith(("group/", "auto/")) and slug not in internal_skip:
            _add(slug, disp, effs)

    if not models_out:
        _add("gpt-6.1-sol", "gpt-6.1-sol", default_efforts)
    return models_out, flavor


def discover_available_models(
    *,
    dsh_discovered: dict[str, Any] | None = None,
    agy_models_fn: Callable[[], list[str]] | None = None,
    probe_agy: bool = True,
    home_dir: Path | None = None,
) -> dict[str, list[str]]:
    """Collect normalized base model suggestions across agy, dsh, claude, and codex."""
    def _dedupe(items: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for item in items:
            s = str(item or "").strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return out

    agy_defaults = [
        "gemini-pro-orchestrator-neon",
        "gemini-pro-orchestrator",
        "gemini-pro-orchestrator-argon",
        "gemini-4-neon",
        "gemini-4-carbon",
        "gemini-4-hydrogen",
        "claude-opus-5-5",
        "claude-sonnet-5-5",
    ]
    agy_raw: list[str] = []
    if agy_models_fn is not None:
        try:
            agy_raw = [config_store.normalize_agy_model_name(str(m).split()[0], "high") for m in (agy_models_fn() or []) if str(m).strip()]
        except Exception:
            agy_raw = []
    elif probe_agy:
        agy_bin = resolve_runner_binary("agy")
        if agy_bin:
            try:
                proc = runner_engine.run_subprocess_tree([agy_bin, "models"], "", Path.cwd(), 15.0)
                text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
                for line in text.splitlines():
                    s = line.strip()
                    if not s or s.startswith(("Fetching", "Usage", "Available", "agy ")):
                        continue
                    tok = s.split()[0].strip()
                    if re.match(r"^[a-z0-9][a-z0-9._-]{2,}$", tok, re.I):
                        agy_raw.append(config_store.normalize_agy_model_name(tok, "high"))
            except Exception:
                pass
    agy_models = _dedupe(agy_raw or agy_defaults)

    dsh_raw: list[str] = []
    if isinstance(dsh_discovered, dict):
        for pmeta in dsh_discovered.values():
            if not isinstance(pmeta, dict):
                continue
            for m in pmeta.get("models") or []:
                if isinstance(m, dict) and str(m.get("id") or "").strip():
                    dsh_raw.append(str(m["id"]).strip())
    dsh_models = _dedupe(dsh_raw + ["deepseek-v4.1-flash", "deepseek-v4-pro", "deepseek-flash"])

    home = Path(home_dir).expanduser() if home_dir else Path.home()
    claude_meta, _ = _discover_claude_gateway_catalog(home)
    claude_models = _dedupe([m["id"] for m in claude_meta])

    codex_meta, _ = _discover_codex_gateway_catalog(home)
    codex_models = _dedupe([m["id"] for m in codex_meta] + ["gpt-6.1-sol"])

    return {
        "agy": agy_models,
        "dsh": dsh_models,
        "claude": claude_models,
        "codex": codex_models,
    }


AGY_MODEL_METADATA: list[dict[str, Any]] = [
    {"id": "gemini-pro-orchestrator-neon", "name": "Orchestrator (Neon)", "efforts": False},
    {"id": "gemini-pro-orchestrator", "name": "Orchestrator (Carbon)", "efforts": False},
    {"id": "gemini-pro-orchestrator-argon", "name": "Orchestrator (Argon)", "efforts": False},
    {"id": "gemini-4-neon", "name": "Gemini 4 Neon", "efforts": ["low", "medium", "high", "xhigh"]},
    {"id": "gemini-4-carbon", "name": "Gemini 4 Carbon", "efforts": ["low", "medium", "high"]},
    {"id": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen", "efforts": ["low", "medium", "high", "xhigh"]},
    {"id": "claude-opus-5-5", "name": "Claude Opus 5.5", "efforts": ["low", "medium", "high"]},
    {"id": "claude-sonnet-5-5", "name": "Claude Sonnet 5.5", "efforts": ["low", "medium", "high"]},
]
_AGY_KNOWN_META: dict[str, dict[str, Any]] = {str(m["id"]): dict(m) for m in AGY_MODEL_METADATA}
_AGY_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")


def discover_agy_catalog_metadata(
    *,
    probe_agy: bool = False,
    agy_models_fn: Callable[[], list[str]] | None = None,
    home_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return structured agy models (display names + real efforts) and synced CLI Orchestrator settings."""
    home = Path(home_dir).expanduser() if home_dir else Path.home()
    cli_settings: dict[str, Any] = {}
    settings_path = home / ".gemini" / "antigravity-cli" / "settings.json"
    if settings_path.is_file():
        try:
            raw_obj = json.loads(settings_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw_obj, dict):
                if isinstance(raw_obj.get("model"), str) and raw_obj["model"].strip():
                    cli_settings["model"] = raw_obj["model"].strip()
                if isinstance(raw_obj.get("orchestrator"), dict):
                    orch_raw = raw_obj["orchestrator"]
                    cli_settings["orchestrator"] = {
                        k: str(orch_raw.get(k) or "").strip()
                        for k in ("planner", "executor")
                        if str(orch_raw.get(k) or "").strip()
                    }
        except (OSError, json.JSONDecodeError):
            pass

    raw_lines: list[str] = []
    if agy_models_fn is not None:
        try:
            raw_lines = [str(x).strip() for x in (agy_models_fn() or []) if str(x).strip()]
        except Exception:
            raw_lines = []
    elif probe_agy:
        agy_bin = resolve_runner_binary("agy")
        if agy_bin:
            try:
                proc = runner_engine.run_subprocess_tree([agy_bin, "models"], "", Path.cwd(), 15.0)
                text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
                raw_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            except Exception:
                raw_lines = []

    if not raw_lines:
        return ([dict(m) for m in AGY_MODEL_METADATA], cli_settings)

    order_ids: list[str] = []
    efforts_by_id: dict[str, list[str]] = {}
    labels_by_id: dict[str, str] = {}
    for line in raw_lines:
        if line.startswith(("Fetching", "Usage", "Available", "agy ")):
            continue
        parts = re.split(r"\t+|\s{2,}", line, maxsplit=1)
        tok = parts[0].strip()
        if not re.match(r"^[a-z0-9][a-z0-9._-]{2,}$", tok, re.I):
            continue
        label_raw = parts[1].strip() if len(parts) > 1 else ""
        base_id = config_store.normalize_agy_model_name(tok, "high")
        if base_id not in order_ids:
            order_ids.append(base_id)
        m_suf = re.search(r"-(low|medium|high|xhigh|max)$", tok, re.I)
        if m_suf and config_store.agy_model_supports_effort(base_id):
            eff_tok = m_suf.group(1).lower()
            bucket = efforts_by_id.setdefault(base_id, [])
            if eff_tok not in bucket:
                bucket.append(eff_tok)
        if label_raw and base_id not in labels_by_id:
            cleaned_label = re.sub(r"\s*\((?:Low|Medium|High|XHigh|Max)\)\s*$", "", label_raw, flags=re.I).strip()
            labels_by_id[base_id] = cleaned_label or label_raw

    if not order_ids:
        return ([dict(m) for m in AGY_MODEL_METADATA], cli_settings)

    out_models: list[dict[str, Any]] = []
    for mid in order_ids:
        known = _AGY_KNOWN_META.get(mid) or {}
        if not config_store.agy_model_supports_effort(mid):
            effs: list[str] | bool = False
        elif efforts_by_id.get(mid):
            found = efforts_by_id[mid]
            effs = [e for e in _AGY_EFFORT_ORDER if e in found] + [e for e in found if e not in _AGY_EFFORT_ORDER]
        else:
            effs = known.get("efforts", ["low", "medium", "high"])
        out_models.append(
            {
                "id": mid,
                "name": labels_by_id.get(mid) or str(known.get("name") or mid),
                "efforts": effs,
            }
        )
    return out_models, cli_settings


def _dedupe_catalog_models(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for it in items:
        mid = str(it.get("id") or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        out.append(it)
    return out


def build_unified_catalog(
    global_dir: str | Path | None = None,
    *,
    dsh_home: Path | None = None,
    dsh_discovered: dict[str, Any] | None = None,
    available_models: dict[str, list[str]] | None = None,
    probe_agy: bool = False,
    agy_models_fn: Callable[[], list[str]] | None = None,
    home_dir: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Build cross-agent N x M catalog[agent][provider] merging live providers, models, settings, and health."""
    gdir = config_store.resolve_global_dir(global_dir)
    cfg = config_store.load_global_config(gdir, create_if_missing=False)
    ps_map = cfg.get("provider_settings") or {}
    health_sum = runner_engine.summarize_provider_health(runner_engine.get_provider_health(gdir))

    dsh_disc = dsh_discovered if dsh_discovered is not None else discover_dsh_providers(dsh_home=dsh_home)
    avail = (
        available_models
        if available_models is not None
        else discover_available_models(
            dsh_discovered=dsh_disc,
            probe_agy=probe_agy,
            agy_models_fn=agy_models_fn,
            home_dir=home_dir,
        )
    )

    def _entry(
        agent: str,
        prov: str,
        *,
        display_name: str,
        api: str,
        base_url: str = "",
        credential_ref: str = "",
        has_credential_ref: bool = True,
        sources: list[str] | None = None,
        is_builtin: bool = False,
        models: list[dict[str, Any]],
        default_enabled: bool = True,
        default_conc: int = 2,
    ) -> dict[str, Any]:
        pkey = f"{agent}:{prov}"
        ps = ps_map.get(pkey) if isinstance(ps_map.get(pkey), dict) else {}
        hinfo = health_sum.get(pkey) or {
            "provider_key": pkey,
            "status": "healthy",
            "effective_status": "healthy",
            "rollup_status": "healthy",
            "rollup_error": "",
            "in_cooldown": False,
            "total_calls": 0,
            "total_failures": 0,
            "endpoints": [],
        }
        return {
            "agent": agent,
            "provider": prov,
            "provider_key": pkey,
            "display_name": display_name,
            "api": api,
            "base_url": base_url,
            "credential_ref": credential_ref,
            "has_credential_ref": has_credential_ref,
            "sources": list(sources or []),
            "is_builtin": is_builtin,
            "enabled": bool(ps.get("enabled", default_enabled)),
            "max_concurrency": max(1, int(ps.get("max_concurrency", default_conc))),
            "health": hinfo,
            "models": _dedupe_catalog_models(models),
        }

    catalog: dict[str, dict[str, Any]] = {"agy": {}, "dsh": {}, "claude": {}, "codex": {}}

    for pname, meta in sorted(dsh_disc.items()):
        if not isinstance(meta, dict):
            continue
        catalog["dsh"][pname] = _entry(
            "dsh",
            pname,
            display_name=str(meta.get("display_name") or pname),
            api=str(meta.get("api") or "openai-responses"),
            base_url=str(meta.get("base_url") or ""),
            credential_ref=str(meta.get("credential_ref") or ""),
            has_credential_ref=bool(meta.get("has_credential_ref", True)),
            sources=list(meta.get("sources") or []),
            is_builtin=bool(meta.get("is_builtin")),
            models=list(meta.get("models") or []),
            default_enabled=not bool(meta.get("is_builtin")),
            default_conc=2,
        )

    if available_models is not None and agy_models_fn is None:
        agy_models = []
        for mid in (avail.get("agy") or [m["id"] for m in AGY_MODEL_METADATA]):
            known = _AGY_KNOWN_META.get(mid) or {}
            effs = (
                False
                if not config_store.agy_model_supports_effort(mid)
                else known.get("efforts", ["low", "medium", "high"] if "carbon" in mid else ["low", "medium", "high", "xhigh"])
            )
            agy_models.append({"id": mid, "name": str(known.get("name") or mid), "efforts": effs})
        _, agy_settings = discover_agy_catalog_metadata(probe_agy=False, home_dir=home_dir)
    else:
        agy_models, agy_settings = discover_agy_catalog_metadata(
            probe_agy=probe_agy,
            agy_models_fn=agy_models_fn,
            home_dir=home_dir,
        )
    catalog["agy"]["native"] = _entry(
        "agy",
        "native",
        display_name="Antigravity Native",
        api="antigravity-native",
        sources=["native"],
        models=agy_models,
        default_enabled=True,
        default_conc=4,
    )
    if agy_settings:
        catalog["agy"]["native"]["cli_settings"] = agy_settings

    home_resolved = Path(home_dir).expanduser() if home_dir else Path.home()
    claude_disc_models, claude_flavor = _discover_claude_gateway_catalog(home_resolved)
    if available_models is not None:
        claude_meta_map = {m["id"]: m for m in claude_disc_models}
        claude_models = [
            claude_meta_map.get(mid, {"id": mid, "name": mid, "efforts": ["off", "low", "medium", "high", "max"]})
            for mid in (avail.get("claude") or ["opus", "sonnet", "haiku"])
        ]
    else:
        claude_models = claude_disc_models or [
            {"id": mid, "name": mid, "efforts": ["off", "low", "medium", "high", "max"]}
            for mid in ("opus", "sonnet", "haiku")
        ]
    claude_disp = f"Local Gateway · {claude_flavor} (Claude)" if claude_flavor else "Local Gateway (Claude)"
    catalog["claude"]["gateway"] = _entry(
        "claude",
        "gateway",
        display_name=claude_disp,
        api="anthropic-messages",
        sources=["gateway"],
        models=claude_models,
        default_enabled=True,
        default_conc=4,
    )

    codex_disc_models, codex_flavor = _discover_codex_gateway_catalog(home_resolved)
    if available_models is not None:
        codex_meta_map = {m["id"]: m for m in codex_disc_models}
        codex_models = [
            codex_meta_map.get(mid, {"id": mid, "name": mid, "efforts": ["low", "medium", "high", "xhigh"]})
            for mid in (avail.get("codex") or ["gpt-6.1-sol"])
        ]
    else:
        codex_models = codex_disc_models or [
            {"id": "gpt-6.1-sol", "name": "gpt-6.1-sol", "efforts": ["low", "medium", "high", "xhigh"]}
        ]
    codex_disp = f"Local Gateway · {codex_flavor} (Codex)" if codex_flavor else "Local Gateway (Codex)"
    catalog["codex"]["gateway"] = _entry(
        "codex",
        "gateway",
        display_name=codex_disp,
        api="openai-responses",
        sources=["gateway"],
        models=codex_models,
        default_enabled=True,
        default_conc=2,
    )

    return catalog


def validate_endpoint_against_catalog(
    catalog: dict[str, dict[str, Any]],
    agent: str,
    provider: str,
    model: str,
    effort: str = "",
) -> dict[str, Any]:
    """Validate an (agent, provider, model, effort) tuple against Catalog and suggest exact IDs on mismatch."""
    ag = (agent or "").strip().lower()
    prov = config_store.normalize_provider_name(ag, provider)
    mod = (model or "").strip()
    agent_cat = catalog.get(ag) or {}
    if not prov or prov not in agent_cat:
        return {
            "ok": False,
            "error": f"Unknown provider {prov!r} for agent {ag!r}",
            "valid_providers": sorted(agent_cat.keys()),
        }

    models = agent_cat[prov].get("models") or []
    ids = [str(m.get("id") or "") for m in models if isinstance(m, dict) and str(m.get("id") or "").strip()]
    if mod not in ids:
        sugs: list[str] = []
        best = config_store.resolve_model_in_catalog(mod, models, provider_name=prov, prefer_direct=True)
        if best in ids:
            sugs.append(best)
        tail = mod.split("/")[-1].lower()
        for mid in ids:
            ml = mid.lower()
            if mid not in sugs and (mod.lower() in ml or (tail and tail in ml)):
                sugs.append(mid)
        return {
            "ok": False,
            "error": f"Unknown model {mod!r} for {ag}:{prov}",
            "suggestions": sugs[:6] or ids[:8],
            "valid_models": ids,
        }

    m_meta = next((m for m in models if m.get("id") == mod), {})
    eff_list = m_meta.get("efforts")
    eff_req = (effort or "").strip().lower()
    if eff_req and eff_list is False:
        return {"ok": False, "error": f"Model {mod!r} on {ag}:{prov} does not accept reasoning effort", "valid_efforts": []}
    if eff_req and isinstance(eff_list, list) and eff_list and eff_req not in eff_list:
        return {"ok": False, "error": f"Unsupported effort {eff_req!r} for {ag}:{prov}:{mod}", "valid_efforts": eff_list}
    return {
        "ok": True,
        "resolved_effort": config_store.resolve_effort_for_model(eff_req or "high", "high", eff_list),
    }


def build_global_status_brief(
    global_dir: str | Path | None = None,
    *,
    repo_slug: str = "",
    dsh_home: Path | None = None,
    probe_agy: bool = False,
    agy_models_fn: Callable[[], list[str]] | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Single-command operational brief designed for agents and scripts."""
    gdir = config_store.resolve_global_dir(global_dir)
    cfg = config_store.load_global_config(gdir, create_if_missing=False)
    catalog = build_unified_catalog(
        gdir,
        dsh_home=dsh_home,
        probe_agy=probe_agy,
        agy_models_fn=agy_models_fn,
        home_dir=home_dir,
    )
    score = quality_gate.build_profile_scorecard(gdir, repo_slug=repo_slug, days=7)
    health_sum = runner_engine.summarize_provider_health(runner_engine.get_provider_health(gdir))
    slots = runner_engine.list_active_provider_slots(gdir)
    drift = inspect_dsh_profile_drift(dsh_home=dsh_home)

    pools_summary: dict[str, Any] = {}
    for pname, pcfg in (cfg.get("provider_pools") or {}).items():
        routes = pcfg.get("routes") or []
        pools_summary[pname] = {
            "agent": pcfg.get("agent", "dsh"),
            "display_name": pcfg.get("display_name", pname),
            "total_routes": len(routes),
            "enabled_routes": sum(1 for r in routes if r.get("enabled", True)),
            "routes": [
                {
                    "id": r.get("id", ""),
                    "provider": r.get("provider", ""),
                    "model": r.get("model", ""),
                    "effort": r.get("effort", ""),
                    "enabled": bool(r.get("enabled", True)),
                    "priority": int(r.get("priority", 99)),
                }
                for r in routes
            ],
        }

    profiles_summary: dict[str, Any] = {}
    for prof_name, prof_data in (cfg.get("profiles") or {}).items():
        tgts = prof_data.get("targets") or []
        profiles_summary[prof_name] = {
            "target_count": len(tgts),
            "enabled_count": sum(1 for t in tgts if t.get("enabled", True)),
            "steps": [
                {
                    "id": t.get("id", ""),
                    "agent": t.get("agent", ""),
                    "route_mode": t.get("route_mode") or ("pool" if t.get("provider_pool") else "direct"),
                    "target": t.get("provider_pool") if t.get("provider_pool") else f"{t.get('provider', '')}/{t.get('model', '')}",
                    "effort": t.get("effort", ""),
                    "enabled": bool(t.get("enabled", True)),
                }
                for t in tgts
            ],
        }

    repos_summary: dict[str, Any] = {}
    for slug, rmeta in (cfg.get("repos") or {}).items():
        if repo_slug and slug != repo_slug:
            continue
        try:
            snap = repo_adapter.inspect_repo(rmeta, cfg, gdir)
            repos_summary[slug] = {
                "adapter": rmeta.get("adapter"),
                "paused_all": snap.get("paused_all", False),
                "task_count": len(snap.get("tasks") or []),
                "enabled_tasks": sum(1 for t in (snap.get("tasks") or []) if t.get("enabled")),
                "canary_tasks": list((cfg.get("canary_tasks") or {}).get(slug) or []),
            }
        except Exception as exc:
            repos_summary[slug] = {"error": str(exc)}

    return {
        "ok": True,
        "schema_version": cfg.get("schema_version", 3),
        "global_dir": str(gdir),
        "mode": cfg.get("mode"),
        "single_primary_profile": cfg.get("single_primary_profile"),
        "default_escalation_profile": cfg.get("default_escalation_profile"),
        "pools_summary": pools_summary,
        "profiles_summary": profiles_summary,
        "provider_health_summary": health_sum,
        "active_slots": slots,
        "dsh_drift": drift,
        "catalog_provider_counts": {ag: len(provs) for ag, provs in catalog.items()},
        "repos": repos_summary,
        "open_circuit_breakers": score.get("open_circuit_breakers") or [],
    }


def discover_dsh_providers(
    *,
    profile: str = "headless",
    dsh_home: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Discover all dsh providers (redacted metadata only, zero secrets) + builtin deepseek-official."""
    merged, _headless, sources = _collect_dsh_merged_pi_providers(profile=profile, dsh_home=dsh_home)
    cred_names = _list_dsh_credential_key_names(dsh_home=dsh_home)
    out: dict[str, dict[str, Any]] = {}

    for pname, pcfg in merged.items():
        models_meta: list[dict[str, Any]] = []
        for m in pcfg.get("models") or []:
            if not isinstance(m, dict):
                continue
            eff_raw = m.get("reasoningEfforts")
            effs: list[str] | bool = list(eff_raw.keys()) if isinstance(eff_raw, dict) else False
            models_meta.append(
                {
                    "id": str(m.get("id") or ""),
                    "name": str(m.get("name") or m.get("id") or ""),
                    "efforts": effs,
                }
            )
        cred_ref = str(pcfg.get("apiKeyEnv") or "").strip()
        out[pname] = {
            "provider": pname,
            "display_name": str(pcfg.get("displayName") or pname),
            "api": str(pcfg.get("api") or "openai-responses"),
            "base_url": str(pcfg.get("baseURL") or ""),
            "credential_ref": cred_ref or ("(inline)" if pcfg.get("apiKey") else ""),
            "has_credential_ref": bool(cred_ref and cred_ref in cred_names) or bool(pcfg.get("apiKey")),
            "sources": sources.get(pname, [profile]),
            "is_builtin": False,
            "models": models_meta,
        }

    out["deepseek-official"] = {
        "provider": "deepseek-official",
        "display_name": "DeepSeek (Official API)",
        "api": "deepseek-native",
        "base_url": "https://api.deepseek.com",
        "credential_ref": "DEEPSEEK_API_KEY",
        "has_credential_ref": "DEEPSEEK_API_KEY" in cred_names,
        "sources": ["builtin"],
        "is_builtin": True,
        "models": [dict(m) for m in DEEPSEEK_OFFICIAL_MODELS],
    }
    return out


def resolve_dsh_routes(
    profile_cfg: dict[str, Any] | None = None,
    *,
    dsh_home: Path | None = None,
) -> list[dict[str, Any]]:
    """Build ordered dsh routes, honoring enabled flags and optional auto-discovery tail."""
    cfg = profile_cfg or DEFAULT_RUNNER_PROFILES["dsh"]
    profile = str(cfg.get("profile") or "headless").strip()
    def_model = str(cfg.get("default_model") or cfg.get("model") or "").strip()
    def_effort = str(cfg.get("default_effort") or cfg.get("reasoning_effort") or "max").strip().lower()

    raw_routes = cfg.get("routes")
    explicit_entries: list[dict[str, Any]] = []
    if isinstance(raw_routes, list):
        for rt in raw_routes:
            norm = _normalize_dsh_route_entry(rt, default_model=def_model, default_effort=def_effort)
            if norm:
                explicit_entries.append(norm)
    else:
        for p in cfg.get("providers") or []:
            norm = _normalize_dsh_route_entry(p, default_model=def_model, default_effort=def_effort)
            if norm:
                explicit_entries.append(norm)

    declared_providers = {r["provider"] for r in explicit_entries}
    resolved: list[dict[str, Any]] = [
        {**r, "source": "configured"} for r in explicit_entries if r.get("enabled", True)
    ]

    if bool(cfg.get("auto_discover_providers", True)):
        discovered = discover_dsh_providers(profile=profile, dsh_home=dsh_home)
        for pname, meta in discovered.items():
            if meta.get("is_builtin") or pname in declared_providers:
                continue
            models = meta.get("models") or []
            model_ids = [str(m.get("id") or "") for m in models if m.get("id")]
            chosen_model = def_model if (def_model and def_model in model_ids) else (model_ids[0] if model_ids else def_model)
            chosen_meta = next((m for m in models if m.get("id") == chosen_model), None)
            chosen_eff = def_effort
            if chosen_meta and chosen_meta.get("efforts") is False:
                chosen_eff = ""
            if not chosen_model:
                continue
            resolved.append(
                {
                    "provider": pname,
                    "model": chosen_model,
                    "effort": chosen_eff,
                    "enabled": True,
                    "source": "auto-discovered",
                }
            )
    return resolved


def _build_dsh_overlay_patch(
    state_dir: Path,
    *,
    profile: str,
    provider: str,
    model: str,
    reasoning_effort: str,
    fallback_reasoning_effort: str = "high",
    allow_effort_inject: bool = True,
    dsh_home: Path | None = None,
) -> tuple[Path, str]:
    eff_req = (reasoning_effort or "").strip().lower()
    fb_eff = (fallback_reasoning_effort or "high").strip().lower()
    overlay_entries: list[dict[str, Any]] = []

    if provider == "deepseek-official":
        effective_effort = eff_req if eff_req in DEEPSEEK_OFFICIAL_EFFORTS else (fb_eff if fb_eff in DEEPSEEK_OFFICIAL_EFFORTS else "high")
        target_model = model or "deepseek-flash"
        overlay_entries.append(
            {
                "id": "llm-deepseek",
                "name": "@deepseek-ai/dsh-llm-deepseek-api-key",
                "config": {
                    "thinking": "disabled" if effective_effort == "off" else "enabled",
                    "reasoningEffort": effective_effort,
                },
            }
        )
    else:
        target_model = model
        merged_provs, headless_provs, _sources = _collect_dsh_merged_pi_providers(profile=profile, dsh_home=dsh_home)
        prov_cfg = merged_provs.get(provider)
        h_prov_cfg = headless_provs.get(provider)

        def _find_model(pc: Any) -> dict[str, Any] | None:
            if not isinstance(pc, dict) or not isinstance(pc.get("models"), list):
                return None
            return next((m for m in pc["models"] if isinstance(m, dict) and str(m.get("id") or "") == target_model), None)

        m_item = _find_model(prov_cfg)
        h_m_item = _find_model(h_prov_cfg)

        need_pi_override = provider not in headless_provs or (m_item is not None and h_m_item is None)
        if m_item is not None and m_item.get("reasoningEfforts") is False:
            effective_effort = ""
        elif not eff_req:
            effective_effort = ""
        else:
            h_effs = h_m_item.get("reasoningEfforts") if isinstance(h_m_item, dict) else None
            m_effs = m_item.get("reasoningEfforts") if isinstance(m_item, dict) else None
            in_headless = isinstance(h_effs, dict) and eff_req in h_effs
            if in_headless:
                effective_effort = eff_req
            elif allow_effort_inject and eff_req in VALID_PI_EFFORTS:
                effective_effort = eff_req
                need_pi_override = need_pi_override or (isinstance(merged_provs, dict) and provider in merged_provs)
                if isinstance(m_item, dict):
                    eff_dict = dict(m_effs) if isinstance(m_effs, dict) else {}
                    eff_dict[effective_effort] = None if effective_effort == "off" else effective_effort
                    m_item["reasoningEfforts"] = eff_dict
            elif isinstance(m_effs, dict) and eff_req in m_effs:
                effective_effort = eff_req
                need_pi_override = True
            elif isinstance(h_effs, dict) and fb_eff in h_effs:
                effective_effort = fb_eff
            else:
                effective_effort = fb_eff

        if need_pi_override and merged_provs:
            overlay_entries.append({"id": "llm-pi-ai", "config": {"providers": merged_provs}})

    agent_default_cfg: dict[str, Any] = {
        "provider": provider,
        "model": target_model,
    }
    if effective_effort:
        agent_default_cfg["reasoningEffort"] = effective_effort

    overlay_entries.append(
        {
            "id": "agent-default-model",
            "name": "@deepseek-ai/dsh-agent-default-model",
            "config": agent_default_cfg,
        }
    )

    tmp_dir = state_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    safe_prov = re.sub(r"[^A-Za-z0-9._-]+", "-", provider or "default")
    safe_mod = re.sub(r"[^A-Za-z0-9._-]+", "-", target_model or "default")
    overlay_path = tmp_dir / f"dsh-patch-{safe_prov}-{safe_mod}.yml"
    overlay_path.write_text(json.dumps(overlay_entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return overlay_path, effective_effort


def build_runner_invocation(
    runner: str,
    binary: str,
    prompt: str,
    repo_root: Path,
    timeout_seconds: int = 300,
    *,
    profile_cfg: dict[str, Any] | None = None,
    overlay_path: Path | None = None,
    output_last_path: Path | None = None,
) -> tuple[list[str], str, str]:
    sid = str(uuid.uuid4())
    prof = profile_cfg or DEFAULT_RUNNER_PROFILES.get(runner, {})
    if runner == "agy":
        mode = str(prof.get("mode") or "accept-edits").strip()
        raw_model = str(prof.get("model") or "").strip()
        effort = str(prof.get("effort") or "").strip()
        model = config_store.normalize_agy_model_name(raw_model, effort)
        if not config_store.agy_model_supports_effort(model):
            effort = ""
        skip_perms = bool(prof.get("skip_permissions", True))
        cmd = [binary, "--input-format", "stream-json", "--output-format", "stream-json", "--mode", mode, "--print-timeout", f"{timeout_seconds}s"]
        if model:
            cmd.extend(["--model", model])
            if effort:
                cmd.extend(["--effort", effort])
        if skip_perms:
            cmd.append("--dangerously-skip-permissions")
        stdin_text = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        return cmd, stdin_text, ""
    if runner == "dsh":
        dsh_profile = str(prof.get("profile") or "headless").strip()
        cmd = [binary, "--profile", dsh_profile]
        if overlay_path is not None:
            cmd.extend(["--patch", str(overlay_path.resolve())])
        cmd.extend(["--json", "--permission-mode", "workspace-write", "--approval-policy", "never", "-"])
        return cmd, prompt, f"dsh --profile {dsh_profile}"
    if runner == "codex":
        bypass_sandbox = bool(prof.get("bypass_sandbox", True))
        disable_node_repl = bool(prof.get("disable_node_repl", True))
        disable_memories = bool(prof.get("disable_memories", True))
        approve_for_me = bool(prof.get("approve_for_me", True))
        model = str(prof.get("model") or "").strip()
        effort = str(prof.get("reasoning_effort") or prof.get("effort") or "medium").strip()
        cmd = [binary, "exec", "--json"]
        if bypass_sandbox:
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        elif approve_for_me:
            cmd.append("--approve-for-me")
        else:
            cmd.extend(["-s", "workspace-write"])
        if disable_node_repl:
            cmd.extend(["-c", "mcp_servers.node_repl.enabled=false"])
        if disable_memories:
            cmd.extend(["--disable", "memories"])
        if model:
            cmd.extend(["-m", model])
        if effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
        cmd.extend(["-C", str(repo_root)])
        if output_last_path is not None:
            cmd.extend(["-o", str(output_last_path)])
        cmd.append("-")
        return cmd, prompt, "codex resume --last"
    if runner == "claude":
        model = str(prof.get("model") or "").strip()
        effort = str(prof.get("effort") or "medium").strip()
        perm_mode = str(prof.get("permission_mode") or "bypassPermissions").strip()
        allowed_tools = str(prof.get("allowed_tools") or "Read,Write,Edit,Glob,Grep").strip()
        cmd = [binary, "-p", "--output-format", "json", "--session-id", sid]
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        if perm_mode:
            cmd.extend(["--permission-mode", perm_mode])
        if allowed_tools:
            cmd.extend(["--allowedTools", allowed_tools])
        return cmd, prompt, f"claude --resume {sid}"
    raise ValueError(f"Unsupported runner: {runner}")


def _parse_runner_output(
    runner: str,
    proc: subprocess.CompletedProcess[str],
    *,
    default_hint: str = "",
    output_last_path: Path | None = None,
) -> dict[str, Any]:
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    session_id = ""
    response_text = ""
    err_text = ""
    ok = proc.returncode == 0

    if runner == "agy":
        status = ""
        parsed_any = False
        for line in stdout.splitlines():
            line_s = line.strip()
            if not line_s:
                continue
            try:
                ev = json.loads(line_s)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            parsed_any = True
            if ev.get("event") == "init":
                session_id = str(ev.get("conversation_id") or session_id)
            elif ev.get("event") == "result":
                res = ev.get("result") or {}
                session_id = str(res.get("conversation_id") or session_id)
                status = str(res.get("status") or "")
                response_text = str(res.get("response") or "")
                err_text = str(res.get("error") or "")
        ok = proc.returncode == 0 and (not parsed_any or status in {"SUCCESS", ""})
        if not ok and not err_text:
            err_text = (stderr or stdout or f"agy exit={proc.returncode}").strip()[:500]
        hint = f"agy --conversation {session_id}" if session_id else default_hint
        return {"ok": ok, "session_id": session_id, "resume_hint": hint, "response_text": response_text or stdout, "error": err_text}

    if runner == "dsh":
        parts: list[str] = []
        final_text = ""
        for line in stdout.splitlines():
            line_s = line.strip()
            if not line_s:
                continue
            try:
                ev = json.loads(line_s)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            sid = ev.get("sessionId") or ev.get("session_id") or ev.get("conversation_id")
            if sid:
                session_id = str(sid)
            if ev.get("error"):
                err_text = str(ev.get("error"))
            elif ev.get("type") == "error" and ev.get("message"):
                err_text = str(ev.get("message"))
            ev_type = str(ev.get("type") or "").lower()
            for key in ("response", "text", "content", "final_message", "message"):
                val = ev.get(key)
                if isinstance(val, str) and val.strip():
                    if ev_type == "final":
                        final_text = val
                    else:
                        parts.append(val)
        ok = proc.returncode == 0 and not err_text
        if not ok and not err_text:
            tail_raw = stderr.strip() or stdout.strip()[-500:]
            err_text = (tail_raw or f"dsh exit={proc.returncode}")[-500:]
        hint = f"{default_hint} --session-id {session_id}".strip() if session_id else default_hint
        return {"ok": ok, "session_id": session_id, "resume_hint": hint, "response_text": final_text or "\n".join(parts) or stdout, "error": err_text}

    if runner == "codex":
        for line in stdout.splitlines():
            line_s = line.strip()
            if not line_s:
                continue
            try:
                ev = json.loads(line_s)
            except json.JSONDecodeError:
                continue
            if isinstance(ev, dict):
                sid = ev.get("thread_id") or ev.get("session_id")
                if sid:
                    session_id = str(sid)
                if ev.get("type") == "error" or ev.get("error"):
                    err_text = str(ev.get("message") or ev.get("error") or "")
        last_msg = ""
        if output_last_path is not None and output_last_path.is_file():
            try:
                last_msg = output_last_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        ok = proc.returncode == 0 and not err_text
        if not ok and not err_text:
            err_text = (stderr or stdout or f"codex exit={proc.returncode}").strip()[:500]
        hint = f"codex resume {session_id}" if session_id else default_hint
        return {"ok": ok, "session_id": session_id, "resume_hint": hint, "response_text": last_msg or stdout, "error": err_text}

    is_err = False
    try:
        parsed = json.loads(stdout.strip())
        if isinstance(parsed, dict):
            session_id = str(parsed.get("session_id") or "")
            response_text = str(parsed.get("result") or parsed.get("response") or "")
            is_err = bool(parsed.get("is_error"))
            if is_err:
                err_text = response_text or str(parsed.get("error") or "claude error")
    except json.JSONDecodeError:
        response_text = stdout
    ok = proc.returncode == 0 and not is_err
    if not ok and not err_text:
        err_text = (stderr or stdout or f"claude exit={proc.returncode}").strip()[:500]
    hint = f"claude --resume {session_id}" if session_id else default_hint
    return {"ok": ok, "session_id": session_id, "resume_hint": hint, "response_text": response_text or stdout, "error": err_text}


def _default_subprocess_runner(cmd: list[str], stdin_text: str, cwd: Path, timeout_s: int) -> subprocess.CompletedProcess[str]:
    return runner_engine.run_subprocess_tree(cmd, stdin_text, cwd, max(30, int(timeout_s)))


def _run_precheck(cmd_str: str, cwd: Path, *, extra_env: dict[str, str] | None = None) -> tuple[bool, str]:
    if not cmd_str:
        return True, ""
    run_kwargs: dict[str, Any] = {
        "shell": True,
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 60,
        **windows_no_window_kwargs(True),
    }
    if extra_env:
        merged_env = dict(os.environ)
        merged_env.update(extra_env)
        run_kwargs["env"] = merged_env
    proc = subprocess.run(cmd_str, **run_kwargs)
    if proc.returncode == 10:
        return False, (proc.stdout or proc.stderr or "precheck returned exit 10 (skip)").strip()
    out = (proc.stdout or "").strip()
    if proc.returncode == 0 and out.startswith("{"):
        try:
            obj = json.loads(out)
            if obj.get("skip") is True or obj.get("should_run") is False:
                return False, str(obj.get("reason") or "precheck skip=true")
        except json.JSONDecodeError:
            pass
    return True, ""


def _resolve_ego_browser_cli(env: dict[str, str] | None = None) -> str:
    env_map = dict(os.environ)
    if env:
        env_map.update(env)
    found = shutil.which("ego-browser", path=env_map.get("PATH"))
    if found:
        return found
    home = Path(env_map.get("USERPROFILE") or env_map.get("HOME") or str(Path.home()))
    local_app = Path(env_map.get("LOCALAPPDATA") or str(home / "AppData/Local"))
    candidates = [
        home / ".local/share/ego/active_version_dir/ego-browser.exe",
        home / ".local/share/ego/active_version_dir/ego-browser",
        home / ".local/bin/ego-browser.exe",
        home / ".local/bin/ego-browser",
        local_app / "ego/active_version_dir/ego-browser.exe",
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return ""


def _find_ego_lite_executable(env: dict[str, str] | None = None) -> Path | None:
    env_map = dict(os.environ)
    if env:
        env_map.update(env)
    explicit = (env_map.get("EGO_LITE_EXE") or "").strip()
    if explicit:
        ep = Path(explicit)
        if ep.is_file():
            return ep
    home = Path(env_map.get("USERPROFILE") or env_map.get("HOME") or str(Path.home()))
    local_app = Path(env_map.get("LOCALAPPDATA") or str(home / "AppData/Local"))
    candidates = [
        Path("C:/Program Files/Citro Labs/ego lite/Application/ego.exe"),
        Path("C:/Program Files (x86)/Citro Labs/ego lite/Application/ego.exe"),
        local_app / "Programs/ego lite/ego.exe",
        local_app / "Programs/ego-lite/ego.exe",
        local_app / "Citro Labs/ego lite/Application/ego.exe",
        Path("/Applications/ego lite.app/Contents/MacOS/ego"),
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    for cli_name in ("ego", "ego-lite"):
        on_path = shutil.which(cli_name, path=env_map.get("PATH"))
        if on_path:
            return Path(on_path)
    return None


def _run_desktop_probe(
    *,
    app: str,
    cli_cmd: str,
    probe_cmd: str,
    cwd: Path | None,
    probe_fn: Callable[[list[str] | str, int], Any] | None,
) -> tuple[bool, str]:
    target: list[str] | str
    require_token = ""
    if probe_cmd.strip():
        target = probe_cmd.strip()
        use_shell = True
    else:
        target = [
            cli_cmd,
            "nodejs",
            "-e",
            "const spaces = await listTaskSpaces(); console.log('ego-ready:' + spaces.length);",
        ]
        use_shell = False
        require_token = "ego-ready"
    try:
        if probe_fn is not None:
            proc = probe_fn(target, 20)
        else:
            proc = subprocess.run(
                target,
                shell=use_shell,
                cwd=str(cwd) if cwd else None,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                **windows_no_window_kwargs(True),
            )
    except Exception as exc:
        return False, str(exc)
    rc = getattr(proc, "returncode", 1)
    out = f"{getattr(proc, 'stdout', '') or ''}\n{getattr(proc, 'stderr', '') or ''}"
    if rc == 0 and (not require_token or require_token in out):
        return True, ""
    return False, (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or f"exit={rc}").strip()


def _launch_desktop_detached(
    *,
    launch_target: str | Path,
    use_shell: bool,
    cwd: Path | None,
) -> None:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd else None,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        # Detached GUI process: intentionally omit CREATE_NO_WINDOW so Chromium/desktop UI paints cleanly
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    else:
        kwargs["start_new_session"] = True
    cmd: Any = str(launch_target) if use_shell else [str(launch_target)]
    subprocess.Popen(cmd, shell=use_shell, **kwargs)


def ensure_desktop_app_ready(
    *,
    desktop_app: str = "",
    probe_cmd: str = "",
    launch_cmd: str = "",
    wait_seconds: int = 20,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    probe_fn: Callable[[list[str] | str, int], Any] | None = None,
    launcher_fn: Callable[[str | Path], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    app = (desktop_app or "").strip().lower()
    p_cmd = (probe_cmd or "").strip()
    l_cmd = (launch_cmd or "").strip()
    if not app and not p_cmd:
        return {"ok": True, "skipped": True, "launched": False, "summary": ""}
    if app and app not in VALID_DESKTOP_APPS:
        return {"ok": False, "launched": False, "reason": "unsupported_desktop_app", "summary": f"Unsupported desktop app: {app}"}

    cli_cmd = ""
    if app == "ego-lite" and not p_cmd:
        cli_cmd = _resolve_ego_browser_cli(env)
        if not cli_cmd:
            if probe_fn is None:
                return {"ok": False, "launched": False, "reason": "ego_browser_cli_missing", "summary": "ego-browser CLI not found on PATH or standard install locations"}
            cli_cmd = "ego-browser"

    ok, err = _run_desktop_probe(app=app, cli_cmd=cli_cmd, probe_cmd=p_cmd, cwd=cwd, probe_fn=probe_fn)
    if ok:
        return {"ok": True, "launched": False, "desktop_app": app or "custom", "summary": f"{app or 'desktop app'} ready"}

    launch_target: str | Path | None = None
    use_shell = False
    if l_cmd:
        launch_target = l_cmd
        use_shell = True
    elif app == "ego-lite":
        exe = _find_ego_lite_executable(env)
        if exe is None and launcher_fn is None:
            return {"ok": False, "launched": False, "reason": "desktop_exe_missing", "error": err, "summary": f"Ego Lite executable not found: {err}"}
        launch_target = exe or Path("ego.exe")
    elif launcher_fn is None:
        return {"ok": False, "launched": False, "reason": "desktop_launch_not_configured", "error": err, "summary": f"Desktop probe failed and no launch_cmd configured: {err}"}
    else:
        launch_target = p_cmd

    try:
        if launcher_fn is not None:
            launcher_fn(launch_target)
        else:
            _launch_desktop_detached(launch_target=launch_target, use_shell=use_shell, cwd=cwd)
    except Exception as exc:
        return {"ok": False, "launched": False, "reason": "desktop_launch_failed", "error": str(exc), "summary": f"Failed to launch desktop app: {exc}"}

    attempts = max(1, (max(2, int(wait_seconds)) + 1) // 2)
    last_err = err
    for _ in range(attempts):
        sleep_fn(2.0)
        ok, last_err = _run_desktop_probe(app=app, cli_cmd=cli_cmd, probe_cmd=p_cmd, cwd=cwd, probe_fn=probe_fn)
        if ok:
            return {"ok": True, "launched": True, "desktop_app": app or "custom", "launch_target": str(launch_target), "summary": f"Auto-launched {app or 'desktop app'} and passed probe"}

    return {
        "ok": False,
        "launched": True,
        "desktop_app": app or "custom",
        "reason": "desktop_probe_timeout",
        "error": last_err,
        "summary": f"Launched {app or 'desktop app'} but probe did not succeed within {wait_seconds}s: {last_err}",
    }


def _execute_dsh_with_routes(
    *,
    binary: str,
    prompt: str,
    repo_root: Path,
    state_dir: Path,
    timeout_s: int,
    prof: dict[str, Any],
    exec_fn: Callable[[list[str], str, Path, int], subprocess.CompletedProcess[str]],
    dsh_home: Path | None = None,
) -> dict[str, Any]:
    dsh_profile = str(prof.get("profile") or "headless").strip()
    def_model = str(prof.get("default_model") or prof.get("model") or "").strip()
    def_effort = str(prof.get("default_effort") or prof.get("reasoning_effort") or "max").strip()
    fallback_effort = str(prof.get("fallback_reasoning_effort") or "high").strip().lower()
    routes = resolve_dsh_routes(prof, dsh_home=dsh_home)

    if not routes:
        cmd, stdin_text, hint = build_runner_invocation("dsh", binary, prompt, repo_root, timeout_s, profile_cfg=prof)
        proc = exec_fn(cmd, stdin_text, repo_root, timeout_s)
        parsed = _parse_runner_output("dsh", proc, default_hint=hint)
        parsed["provider_used"] = "default"
        parsed["model_used"] = def_model or "(default)"
        parsed["effort_used"] = def_effort or "(default)"
        parsed["stdout"] = proc.stdout or ""
        parsed["stderr"] = proc.stderr or ""
        return parsed

    errors: list[str] = []
    last_res: dict[str, Any] = {"ok": False, "error": "dsh route failed", "stdout": "", "stderr": ""}
    for route in routes:
        prov = str(route.get("provider") or "").strip()
        mod = str(route.get("model") or def_model).strip()
        eff = str(route.get("effort") if route.get("effort") is not None else def_effort).strip()
        overlay_path, eff_used = _build_dsh_overlay_patch(
            state_dir,
            profile=dsh_profile,
            provider=prov,
            model=mod,
            reasoning_effort=eff,
            fallback_reasoning_effort=fallback_effort,
            allow_effort_inject=True,
            dsh_home=dsh_home,
        )
        cmd, stdin_text, hint = build_runner_invocation(
            "dsh", binary, prompt, repo_root, timeout_s, profile_cfg=prof, overlay_path=overlay_path
        )
        proc = exec_fn(cmd, stdin_text, repo_root, timeout_s)
        parsed = _parse_runner_output("dsh", proc, default_hint=hint)
        parsed["provider_used"] = prov
        parsed["model_used"] = mod
        parsed["effort_used"] = eff_used or "(none)"
        parsed["stdout"] = proc.stdout or ""
        parsed["stderr"] = proc.stderr or ""
        if parsed.get("ok"):
            return parsed

        err_msg = str(parsed.get("error") or "failed")
        if (
            fallback_effort
            and eff_used
            and eff_used != fallback_effort
            and re.search(r"UNSUPPORTED_REASONING_EFFORT|does not support reasoning", err_msg, re.IGNORECASE)
        ):
            fb_overlay, fb_eff = _build_dsh_overlay_patch(
                state_dir,
                profile=dsh_profile,
                provider=prov,
                model=mod,
                reasoning_effort=fallback_effort,
                fallback_reasoning_effort=fallback_effort,
                allow_effort_inject=False,
                dsh_home=dsh_home,
            )
            cmd_fb, stdin_fb, hint_fb = build_runner_invocation(
                "dsh", binary, prompt, repo_root, timeout_s, profile_cfg=prof, overlay_path=fb_overlay
            )
            proc_fb = exec_fn(cmd_fb, stdin_fb, repo_root, timeout_s)
            parsed_fb = _parse_runner_output("dsh", proc_fb, default_hint=hint_fb)
            parsed_fb["provider_used"] = prov
            parsed_fb["model_used"] = mod
            parsed_fb["effort_used"] = fb_eff or "(none)"
            parsed_fb["stdout"] = proc_fb.stdout or ""
            parsed_fb["stderr"] = proc_fb.stderr or ""
            if parsed_fb.get("ok"):
                return parsed_fb
            err_msg = f"{err_msg} | fallback({fb_eff}): {parsed_fb.get('error', 'failed')}"
            parsed = parsed_fb

        errors.append(f"{prov}/{mod}: {err_msg[:180]}")
        last_res = parsed

    last_res["ok"] = False
    last_res["error"] = " | ".join(errors)[:500]
    return last_res


def _invoke_single_runner(
    *,
    runner: str,
    binary: str,
    prompt: str,
    repo_root: Path,
    state_dir: Path,
    timeout_s: int,
    profiles: dict[str, dict[str, Any]],
    exec_fn: Callable[[list[str], str, Path, int], subprocess.CompletedProcess[str]],
    dsh_home: Path | None = None,
) -> dict[str, Any]:
    prof = profiles.get(runner, DEFAULT_RUNNER_PROFILES.get(runner, {}))
    if runner == "dsh":
        return _execute_dsh_with_routes(
            binary=binary,
            prompt=prompt,
            repo_root=repo_root,
            state_dir=state_dir,
            timeout_s=timeout_s,
            prof=prof,
            exec_fn=exec_fn,
            dsh_home=dsh_home,
        )
    tmp_dir = state_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    last_msg_path = (tmp_dir / f"codex-last-{uuid.uuid4().hex[:6]}.txt") if runner == "codex" else None
    cmd, stdin_text, hint = build_runner_invocation(
        runner, binary, prompt, repo_root, timeout_s, profile_cfg=prof, output_last_path=last_msg_path
    )
    try:
        proc = exec_fn(cmd, stdin_text, repo_root, timeout_s)
        parsed = _parse_runner_output(runner, proc, default_hint=hint, output_last_path=last_msg_path)
        parsed["stdout"] = proc.stdout or ""
        parsed["stderr"] = proc.stderr or ""
        raw_model = str(prof.get("model") or "")
        effort_val = str(prof.get("reasoning_effort") or prof.get("effort") or "")
        norm_model = config_store.normalize_agy_model_name(raw_model, effort_val) if runner == "agy" else raw_model
        parsed["provider_used"] = str(prof.get("mode") if runner == "agy" else "proxy/default")
        parsed["model_used"] = str(norm_model or "(default)")
        parsed["effort_used"] = str(effort_val or "(default)")
        return parsed
    finally:
        if last_msg_path is not None and last_msg_path.is_file():
            try:
                last_msg_path.unlink()
            except OSError:
                pass


def smoke_test_runner(
    runner: str,
    *,
    repo_root: Path,
    state_dir: Path,
    timeout_seconds: int = 90,
    runner_fn: Callable[[list[str], str, Path, int], subprocess.CompletedProcess[str]] | None = None,
    dsh_home: Path | None = None,
) -> dict[str, Any]:
    """Run a lightweight read-only JSON smoke test against one headless runner."""
    name = (runner or "").strip().lower()
    if name not in VALID_RUNNERS:
        return {"ok": False, "runner": name, "error": f"Unknown runner: {name}"}
    _reg, cfg = _load_registry_and_config(state_dir)
    profiles = copy.deepcopy(cfg.get("runner_profiles") or copy.deepcopy(DEFAULT_RUNNER_PROFILES))
    prof = profiles.setdefault(name, {})
    if name == "agy":
        if not str(prof.get("model") or "").strip():
            prof["model"] = "gemini-4-hydrogen"
        prof["effort"] = "low"
    elif name == "claude":
        if not str(prof.get("model") or "").strip():
            prof["model"] = "haiku"
        prof["effort"] = "low"
        prof["allowed_tools"] = "Read"
    elif name == "dsh":
        prof["default_effort"] = "low"
    binary = name if runner_fn else resolve_runner_binary(name)
    if not binary:
        return {"ok": False, "runner": name, "provider": "", "model": "", "effort": "", "latency_sec": 0.0, "error": f"CLI binary not found: {name}"}

    prompt = f'Do not use any tools or touch any files. Reply with ONLY valid JSON: {{"ok": true, "runner": "{name}"}}'
    exec_fn = runner_fn or _default_subprocess_runner
    t0 = time.monotonic()
    try:
        raw = _invoke_single_runner(
            runner=name,
            binary=binary,
            prompt=prompt,
            repo_root=repo_root,
            state_dir=state_dir,
            timeout_s=timeout_seconds,
            profiles=profiles,
            exec_fn=exec_fn,
            dsh_home=dsh_home,
        )
    except Exception as exc:
        return {"ok": False, "runner": name, "provider": "", "model": str(prof.get("model") or ""), "effort": "", "latency_sec": round(time.monotonic() - t0, 2), "error": str(exc)[:300]}

    elapsed = round(time.monotonic() - t0, 2)
    text = str(raw.get("response_text") or "").strip()
    parsed_ok = False
    for cand in [*re.findall(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text, re.I), text]:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict) and obj.get("ok") is True:
                parsed_ok = True
                break
        except json.JSONDecodeError:
            continue
    ok = bool(raw.get("ok")) and parsed_ok
    err = "" if ok else str(raw.get("error") or f"Invalid JSON response: {text[:200]}").strip()
    return {
        "ok": ok,
        "runner": name,
        "provider": str(raw.get("provider_used") or ""),
        "model": str(raw.get("model_used") or prof.get("model") or "(default)"),
        "effort": str(raw.get("effort_used") or prof.get("reasoning_effort") or prof.get("effort") or "(default)"),
        "latency_sec": elapsed,
        "error": err[:400],
    }


def _format_priority_prompt_block(items: list[dict[str, Any]], state_dir: Path) -> str:
    if not items:
        return ""
    ctl_script = Path(__file__).resolve()
    lines = [
        f"[PRIORITY OVERRIDE QUEUE] ({len(items)} approved one-off item(s) due before routine work)",
        f"Process these items first. After each item succeeds, mark it done with: `uv run {ctl_script} --state-dir {state_dir} queue-mark <id> --status done` (or `--status skipped` if a precondition no longer holds).",
    ]
    for it in items:
        payload_s = json.dumps(it.get("payload") or {}, ensure_ascii=False)
        lines.append(
            f"- id={it.get('id')} | title={it.get('title')} | approved_by={it.get('approved_by', 'operator')} | approved_at={it.get('approved_at_utc', '')} | payload={payload_s}"
        )
    return "\n".join(lines) + "\n\n"


def _build_v2_target_invoker(
    exec_fn: Callable[[list[str], str, Path, int], subprocess.CompletedProcess[str]],
    *,
    use_mock_binary: bool,
    dsh_home: Path | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def _invoke(spec: dict[str, Any]) -> dict[str, Any]:
        agent = str(spec["agent"])
        binary = agent if use_mock_binary else resolve_runner_binary(agent)
        if not binary:
            return {"ok": False, "error": f"binary not found: {agent}"}
        prof = copy.deepcopy(spec.get("profile_cfg") or {})
        prov = str(spec.get("provider") or "")
        model = str(spec.get("model") or "")
        effort = str(spec.get("effort") or "")
        if agent == "dsh":
            dsh_prof = str(prof.get("profile") or "headless").strip()
            prof["profile"] = dsh_prof
            prof["default_model"] = model
            prof["default_effort"] = effort
            fallback_eff = str(prof.get("fallback_reasoning_effort") or "high").strip().lower()
            overlay_path, eff_used = _build_dsh_overlay_patch(
                Path(spec["state_dir"]),
                profile=dsh_prof,
                provider=prov,
                model=model,
                reasoning_effort=effort,
                fallback_reasoning_effort=fallback_eff,
                allow_effort_inject=True,
                dsh_home=dsh_home,
            )
            cmd, stdin_text, hint = build_runner_invocation(
                "dsh", binary, spec["prompt"], Path(spec["repo_root"]), int(spec["timeout_s"]), profile_cfg=prof, overlay_path=overlay_path
            )
            proc = exec_fn(cmd, stdin_text, Path(spec["repo_root"]), int(spec["timeout_s"]))
            parsed = _parse_runner_output("dsh", proc, default_hint=hint)
            parsed["provider_used"] = prov or "default"
            parsed["model_used"] = model or "(default)"
            parsed["effort_used"] = eff_used or effort or "(default)"
            parsed["stdout"] = proc.stdout or ""
            parsed["stderr"] = proc.stderr or ""
            return parsed

        prof["model"] = model
        if agent == "codex":
            prof["reasoning_effort"] = effort or str(prof.get("reasoning_effort") or "high")
        elif effort:
            prof["effort"] = effort
        tmp_dir = Path(spec["state_dir"]) / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        last_msg_path = (tmp_dir / f"codex-last-{uuid.uuid4().hex[:6]}.txt") if agent == "codex" else None
        cmd, stdin_text, hint = build_runner_invocation(
            agent, binary, spec["prompt"], Path(spec["repo_root"]), int(spec["timeout_s"]), profile_cfg=prof, output_last_path=last_msg_path
        )
        try:
            proc = exec_fn(cmd, stdin_text, Path(spec["repo_root"]), int(spec["timeout_s"]))
            parsed = _parse_runner_output(agent, proc, default_hint=hint, output_last_path=last_msg_path)
            parsed["provider_used"] = prov or ("native" if agent == "agy" else "gateway")
            parsed["model_used"] = model or "(default)"
            parsed["effort_used"] = effort or "(default)"
            parsed["stdout"] = proc.stdout or ""
            parsed["stderr"] = proc.stderr or ""
            return parsed
        finally:
            if last_msg_path is not None and last_msg_path.is_file():
                try:
                    last_msg_path.unlink()
                except OSError:
                    pass

    return _invoke


def execute_task(
    *,
    task_id: str,
    repo_root: Path,
    state_dir: Path,
    trigger_source: str = "manual",
    slot_key: str = "",
    force: bool = False,
    dry_run: bool = False,
    runner_override: str = "",
    force_profile: str = "",
    global_dir: Path | str | None = None,
    use_global_routing: bool | None = None,
    repo_slug: str = "",
    verify_cmd: str = "",
    verify_fn: Callable[[], dict[str, Any]] | None = None,
    now_utc: dt.datetime | None = None,
    runner_fn: Callable[[list[str], str, Path, int], subprocess.CompletedProcess[str]] | None = None,
    dsh_home: Path | None = None,
    desktop_probe_fn: Callable[[list[str] | str, int], Any] | None = None,
    desktop_launcher_fn: Callable[[str | Path], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    reg, cfg = _load_registry_and_config(state_dir)
    op_tz = reg.get("operator_timezone", "Asia/Shanghai")
    entry = next((a for a in reg.get("automations", []) if a.get("id") == task_id), None)
    if not entry:
        return {"ok": False, "task_id": task_id, "error": f"Unknown task: {task_id}"}

    ref = ensure_utc(now_utc or utc_now())
    skey = slot_key or ref.strftime("%Y-%m-%dT%H:%MZ")
    if dry_run:
        return {"ok": True, "dry_run": True, "task_id": task_id, "slot_key": skey}

    lease = acquire_slot_lease(state_dir, task_id=task_id, slot_key=skey, trigger_source=trigger_source, operator_tz=op_tz, now_utc=ref, force=force)
    if not lease.get("acquired"):
        return {"ok": True, "task_id": task_id, "status": "already_claimed", "slot_key": skey, "existing_run_id": lease.get("existing_run_id")}

    run_id = lease["run_id"]
    due_priority = list_priority_items(state_dir, task_id=task_id, due_only=True, now_utc=ref)
    precheck_env = {
        "SCHEDULER_PRIORITY_COUNT": str(len(due_priority)),
        "SCHEDULER_PRIORITY_JSON": json.dumps(due_priority, ensure_ascii=False),
    }
    should_run, skip_reason = _run_precheck(str(entry.get("precheck_cmd") or ""), repo_root, extra_env=precheck_env)
    if not should_run:
        finish_slot_lease(state_dir, run_id=run_id, status="skipped_precheck", zero_token=True, summary=skip_reason, now_utc=ref)
        return {"ok": True, "task_id": task_id, "run_id": run_id, "status": "skipped_precheck", "zero_token": True, "summary": skip_reason}

    desktop_check = ensure_desktop_app_ready(
        desktop_app=str(entry.get("desktop_app") or ""),
        probe_cmd=str(entry.get("desktop_probe_cmd") or ""),
        launch_cmd=str(entry.get("desktop_launch_cmd") or ""),
        wait_seconds=int(entry.get("desktop_wait_seconds") or 20),
        cwd=repo_root,
        probe_fn=desktop_probe_fn,
        launcher_fn=desktop_launcher_fn,
        sleep_fn=sleep_fn,
    )
    if not desktop_check.get("ok"):
        summary = str(desktop_check.get("summary") or desktop_check.get("reason") or "Desktop app not ready")
        rev = record_review_item(
            state_dir,
            task_id=task_id,
            slot_key=skey,
            title=f"Desktop app not ready: {summary[:140]}",
            details=json.dumps(desktop_check, ensure_ascii=False),
            operator_tz=op_tz,
            now_utc=ref,
        )
        finish_slot_lease(state_dir, run_id=run_id, status="needs_human_input", zero_token=True, summary=summary, now_utc=ref)
        return {
            "ok": True,
            "task_id": task_id,
            "run_id": run_id,
            "status": "needs_human_input",
            "zero_token": True,
            "desktop_check": desktop_check,
            "review_item": rev,
        }

    prompt_body = (state_dir / entry["prompt_file"]).read_text(encoding="utf-8-sig").rstrip()
    priority_block = _format_priority_prompt_block(due_priority, state_dir).strip()
    # Static-first / dynamic-last layout: keeps byte-0 static instructions identical
    # across runs so DeepSeek, Codex, and Claude prefix caches hit reliably.
    dynamic_tail = [
        f"[TIME CONTEXT] UTC={to_utc_iso(ref)} | Operator={format_operator_time(ref, op_tz)} | Cron={entry['cron']}"
    ]
    if priority_block:
        dynamic_tail.append(priority_block)
    prompt = (
        "[HUMAN HANDOFF] If context, inputs, or layout approval are missing, emit `NEEDS_HUMAN_INPUT: <short title>` instead of waiting interactively.\n\n"
        f"{prompt_body}\n\n"
        + "\n\n".join(dynamic_tail)
        + "\n"
    )

    exec_fn = runner_fn or _default_subprocess_runner
    timeout_s = int(entry.get("timeout_seconds") or 300)

    resolved_gdir = config_store.resolve_global_dir(global_dir) if global_dir is not None else config_store.resolve_global_dir(None)
    should_use_global = (
        bool(use_global_routing)
        if use_global_routing is not None
        else (global_dir is not None or (runner_fn is None and (resolved_gdir / "global.json").is_file()))
    )
    if should_use_global and not runner_override:
        gcfg = config_store.load_global_config(resolved_gdir, create_if_missing=False)
        rslug = repo_slug or config_store.make_repo_slug(repo_root)
        breaker = runner_engine.get_task_breaker(resolved_gdir, rslug, task_id)
        routing_info = config_store.resolve_effective_profile(
            gcfg,
            repo_slug=rslug,
            task_id=task_id,
            task_entry=entry,
            circuit_broken=bool(breaker.get("circuit_broken")),
            force_profile=force_profile,
        )
        invoker = _build_v2_target_invoker(exec_fn, use_mock_binary=runner_fn is not None, dsh_home=dsh_home)
        effective_verify = verify_cmd or str(entry.get("verify_cmd") or "")
        discover_fn = (lambda: discover_dsh_providers(dsh_home=dsh_home)) if (runner_fn is None or dsh_home is not None) else None
        qres = quality_gate.run_with_quality_gate(
            global_dir=resolved_gdir,
            global_cfg=gcfg,
            repo_slug=rslug,
            task_id=task_id,
            slot_key=skey,
            routing_info=routing_info,
            prompt=prompt,
            repo_root=repo_root,
            state_dir=state_dir,
            timeout_s=timeout_s,
            verify_cmd=effective_verify,
            verify_fn=verify_fn,
            invoke_target_fn=invoker,
            discover_providers_fn=discover_fn,
            now_utc=ref,
        )
        log_file = state_dir / "logs" / "runs" / f"{run_id}.json"
        _write_json_atomic(
            log_file,
            {
                "run_id": run_id,
                "task_id": task_id,
                "runner": qres.get("agent_used", ""),
                "provider_used": qres.get("provider_used", ""),
                "model_used": qres.get("model_used", ""),
                "effort_used": qres.get("effort_used", ""),
                "profile_used": qres.get("profile_used", ""),
                "audit_run_id": qres.get("audit_run_id", ""),
                "slot_key": skey,
                "attempts": qres.get("attempts", []),
                "stdout": qres.get("stdout", ""),
                "stderr": qres.get("stderr", ""),
            },
        )
        if not qres.get("ok"):
            finish_slot_lease(
                state_dir,
                run_id=run_id,
                status="failed",
                runner=str(qres.get("agent_used") or ""),
                summary=str(qres.get("error") or qres.get("l2_reason") or qres.get("final_status") or "failed")[:200],
                log_path=str(log_file),
                now_utc=ref,
            )
            return {
                "ok": False,
                "task_id": task_id,
                "run_id": run_id,
                "status": str(qres.get("final_status") or "failed"),
                **qres,
            }
        hint = str(qres.get("resume_hint") or "")
        sid = str(qres.get("session_id") or "")
        resp_txt = str(qres.get("response_text") or "")
        match = NEEDS_INPUT_RE.search(f"{resp_txt}\n{qres.get('stdout') or ''}")
        if match:
            title = match.group(1).strip()
            rev = record_review_item(
                state_dir,
                task_id=task_id,
                slot_key=skey,
                title=title,
                details=resp_txt[:600],
                operator_tz=op_tz,
                now_utc=ref,
            )
            finish_slot_lease(
                state_dir,
                run_id=run_id,
                status="needs_human_input",
                runner=str(qres.get("agent_used") or ""),
                native_session_id=sid,
                resume_hint=hint,
                summary=title,
                log_path=str(log_file),
                now_utc=ref,
            )
            return {
                "ok": True,
                "task_id": task_id,
                "run_id": run_id,
                "status": "needs_human_input",
                "runner": qres.get("agent_used", ""),
                "review_item": rev,
                **qres,
            }
        finish_slot_lease(
            state_dir,
            run_id=run_id,
            status="succeeded",
            runner=str(qres.get("agent_used") or ""),
            native_session_id=sid,
            resume_hint=hint,
            summary=(resp_txt or "completed").strip()[:200],
            log_path=str(log_file),
            now_utc=ref,
        )
        return {
            "ok": True,
            "task_id": task_id,
            "run_id": run_id,
            "status": "succeeded",
            "runner": qres.get("agent_used", ""),
            **qres,
        }

    order = [runner_override] if runner_override else list(cfg.get("runner_order") or DEFAULT_RUNNER_ORDER)
    profiles = cfg.get("runner_profiles") or copy.deepcopy(DEFAULT_RUNNER_PROFILES)
    health = get_runner_health(state_dir, runners=order, now_utc=ref)
    cd_mins = int(cfg.get("cooldown_minutes") or 30)

    attempts: list[dict[str, Any]] = []
    for rname in order:
        if rname not in VALID_RUNNERS:
            continue
        if not runner_override and health.get(rname, {}).get("in_cooldown"):
            attempts.append({"runner": rname, "skipped": "in_cooldown"})
            continue
        binary = rname if runner_fn else resolve_runner_binary(rname)
        if not binary:
            attempts.append({"runner": rname, "skipped": "binary_not_found"})
            continue

        try:
            res = _invoke_single_runner(
                runner=rname,
                binary=binary,
                prompt=prompt,
                repo_root=repo_root,
                state_dir=state_dir,
                timeout_s=timeout_s,
                profiles=profiles,
                exec_fn=exec_fn,
                dsh_home=dsh_home,
            )
        except Exception as exc:
            err = str(exc)
            q_hit = bool(QUOTA_ERROR_RE.search(err))
            record_runner_result(state_dir, runner=rname, ok=False, error=err, quota_hit=q_hit, cooldown_minutes=cd_mins, now_utc=ref)
            attempts.append({"runner": rname, "error": err, "quota_hit": q_hit})
            continue

        combined = f"{res.get('response_text') or ''}\n{res.get('stderr') or ''}\n{res.get('error') or ''}".strip()
        if not res.get("ok"):
            err_msg = str(res.get("error") or combined or f"{rname} failed")[:300]
            q_hit = bool(QUOTA_ERROR_RE.search(err_msg) or QUOTA_ERROR_RE.search(combined))
            record_runner_result(state_dir, runner=rname, ok=False, error=err_msg, quota_hit=q_hit, cooldown_minutes=cd_mins, now_utc=ref)
            attempts.append({"runner": rname, "quota_hit": q_hit, "error": err_msg[:200]})
            continue

        record_runner_result(state_dir, runner=rname, ok=True, now_utc=ref)
        log_file = state_dir / "logs" / "runs" / f"{run_id}.json"
        _write_json_atomic(
            log_file,
            {
                "run_id": run_id,
                "task_id": task_id,
                "runner": rname,
                "provider_used": res.get("provider_used", ""),
                "model_used": res.get("model_used", ""),
                "effort_used": res.get("effort_used", ""),
                "slot_key": skey,
                "attempts": attempts,
                "stdout": res.get("stdout", ""),
                "stderr": res.get("stderr", ""),
            },
        )

        hint = str(res.get("resume_hint") or "")
        sid = str(res.get("session_id") or "")
        resp_txt = str(res.get("response_text") or "")
        match = NEEDS_INPUT_RE.search(f"{resp_txt}\n{res.get('stdout') or ''}")
        if match:
            title = match.group(1).strip()
            rev = record_review_item(state_dir, task_id=task_id, slot_key=skey, title=title, details=combined[:600], operator_tz=op_tz, now_utc=ref)
            finish_slot_lease(state_dir, run_id=run_id, status="needs_human_input", runner=rname, native_session_id=sid, resume_hint=hint, summary=title, log_path=str(log_file), now_utc=ref)
            return {"ok": True, "task_id": task_id, "run_id": run_id, "status": "needs_human_input", "runner": rname, "review_item": rev, "attempts": attempts}

        finish_slot_lease(state_dir, run_id=run_id, status="succeeded", runner=rname, native_session_id=sid, resume_hint=hint, summary=(resp_txt or "completed").strip()[:200], log_path=str(log_file), now_utc=ref)
        return {"ok": True, "task_id": task_id, "run_id": run_id, "status": "succeeded", "runner": rname, "provider_used": res.get("provider_used", ""), "model_used": res.get("model_used", ""), "effort_used": res.get("effort_used", ""), "attempts": attempts}

    finish_slot_lease(state_dir, run_id=run_id, status="failed", summary=f"All runners exhausted: {attempts}", now_utc=ref)
    return {"ok": False, "task_id": task_id, "run_id": run_id, "status": "failed", "attempts": attempts}


def _spawn_detached_task(*, task_id: str, slot_key: str, repo_root: Path, state_dir: Path) -> int:
    uv_bin = shutil.which("uv")
    base_cmd = [uv_bin, "run", str(Path(__file__).resolve())] if uv_bin else [sys.executable, str(Path(__file__).resolve())]
    cmd = [*base_cmd, "--root", str(repo_root.resolve()), "--state-dir", str(state_dir.resolve()), "run", "--id", task_id, "--slot-key", slot_key]
    kwargs: dict[str, Any] = {
        "cwd": str(repo_root),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs.update(windows_no_window_kwargs(True, new_process_group=True))
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    return int(proc.pid)


def run_tick(
    *,
    repo_root: Path,
    state_dir: Path,
    now_utc: dt.datetime | None = None,
    dry_run: bool = False,
    dispatch_async: bool = False,
    global_dir: Path | str | None = None,
    use_global_routing: bool | None = None,
    repo_slug: str = "",
    runner_fn: Callable[[list[str], str, Path, int], subprocess.CompletedProcess[str]] | None = None,
    spawner_fn: Callable[..., int] | None = None,
) -> dict[str, Any]:
    reg, cfg = _load_registry_and_config(state_dir)
    ref = ensure_utc(now_utc or utc_now())
    if cfg.get("paused_all"):
        return {"ok": True, "paused_all": True, "utc": to_utc_iso(ref), "triggered": []}

    disabled = set(cfg.get("disabled_tasks") or [])
    triggered: list[dict[str, Any]] = []
    with file_lock(state_dir / "tick.lock"):
        for entry in reg.get("automations", []):
            tid = str(entry.get("id") or "")
            if not tid or tid in disabled:
                continue
            slot = latest_due_slot(str(entry["cron"]), ref, lookback_minutes=15)
            if not slot:
                continue
            if dispatch_async and not dry_run and runner_fn is None:
                peek = peek_slot_status(state_dir, task_id=tid, slot_key=slot, now_utc=ref)
                if peek.get("claimed"):
                    triggered.append(
                        {
                            "ok": True,
                            "task_id": tid,
                            "slot_key": slot,
                            "status": peek.get("reason", "already_claimed"),
                            "zero_token": True,
                        }
                    )
                    continue
                spawner = spawner_fn or _spawn_detached_task
                pid = spawner(task_id=tid, slot_key=slot, repo_root=repo_root, state_dir=state_dir)
                triggered.append(
                    {
                        "ok": True,
                        "task_id": tid,
                        "slot_key": slot,
                        "status": "dispatched_async",
                        "pid": pid,
                        "zero_token": True,
                    }
                )
                continue
            res = execute_task(
                task_id=tid,
                repo_root=repo_root,
                state_dir=state_dir,
                trigger_source="tick",
                slot_key=slot,
                dry_run=dry_run,
                global_dir=global_dir,
                use_global_routing=use_global_routing,
                repo_slug=repo_slug,
                now_utc=ref,
                runner_fn=runner_fn,
            )
            triggered.append(res)
    # Process due silent one-shot jobs in standard repo tick
    try:
        from agent_scheduler_pkg import oneshot_store

        os_meta = {"path": str(repo_root), "adapter": "standard", "state_rel": str(state_dir)}
        os_hits = oneshot_store.process_due_standard_oneshot_jobs(os_meta, now_utc=ref, dry_run=dry_run)
        for item in os_hits:
            triggered.append({"task_id": f"once:{item.get('id')}", **item})
    except Exception:
        pass
    if not dry_run and runner_fn is None and spawner_fn is None:
        try:
            gdir = config_store.resolve_global_dir(global_dir)
            if (gdir / "global.json").is_file():
                quality_gate.maybe_auto_prune_daily(gdir, now_utc=ref)
        except Exception:
            pass
    return {"ok": True, "utc": to_utc_iso(ref), "operator_time": format_operator_time(ref, reg.get("operator_timezone", "Asia/Shanghai")), "triggered": triggered}


def _repo_slug(repo_root: Path) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "-", repo_root.name).strip("-").lower() or "repo"
    digest = hashlib.sha1(str(repo_root.resolve()).encode("utf-8")).hexdigest()[:6]
    return f"{clean}-{digest}"


def _default_cmd_runner(cmd: list[str], *, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        **windows_no_window_kwargs(True),
    )


def _target_platform(platform: str) -> str:
    p = (platform or "auto").lower()
    if p != "auto":
        return p
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def install_scheduler(
    *,
    repo_root: Path,
    state_dir: Path,
    interval_minutes: int = 5,
    platform: str = "auto",
    dry_run: bool = False,
    home_dir: Path | None = None,
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    plat = _target_platform(platform)
    slug = _repo_slug(repo_root)
    runner = cmd_runner or _default_cmd_runner
    launcher_py = Path(__file__).resolve()

    tick_python = ""
    if plat == "windows":
        task_name = rf"\AgentScheduler\{slug}"
        pyw = state_dir / "bin" / "tick-hidden.pyw"
        exe = resolve_windows_pythonw(repo_root=repo_root)
        tick_python = exe
        if not dry_run:
            pyw.parent.mkdir(parents=True, exist_ok=True)
            pyw.write_text(
                "import pathlib, shutil, subprocess, sys\n"
                f"ctl = pathlib.Path({str(launcher_py)!r})\n"
                f"repo = pathlib.Path({str(repo_root.resolve())!r})\n"
                f"sdir = pathlib.Path({str(state_dir.resolve())!r})\n"
                "uv_bin = shutil.which('uv')\n"
                "base = [uv_bin, 'run', str(ctl)] if uv_bin else [sys.executable, str(ctl)]\n"
                "kwargs = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL}\n"
                "if sys.platform == 'win32':\n"
                "    kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)\n"
                "    si_cls = getattr(subprocess, 'STARTUPINFO', None)\n"
                "    if si_cls is not None:\n"
                "        si = si_cls()\n"
                "        si.dwFlags |= getattr(subprocess, 'STARTF_USESHOWWINDOW', 1)\n"
                "        si.wShowWindow = getattr(subprocess, 'SW_HIDE', 0)\n"
                "        kwargs['startupinfo'] = si\n"
                "subprocess.run([*base, '--root', str(repo), '--state-dir', str(sdir), 'tick', '--async'], **kwargs)\n",
                encoding="utf-8",
            )
            proc = runner(["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", str(interval_minutes), "/TN", task_name, "/TR", f'"{exe}" "{pyw}"'])
            if proc.returncode != 0:
                return {"ok": False, "platform": plat, "identifier": task_name, "error": proc.stderr or proc.stdout}
    elif plat == "linux":
        marker = f"# AGENT_SCHEDULER_{slug}"
        task_name = marker
        if not dry_run:
            cur = runner(["crontab", "-l"])
            existing = [ln for ln in (cur.stdout or "").splitlines() if marker not in ln]
            uv_bin = shutil.which("uv")
            cmd_prefix = f"{shlex.quote(uv_bin)} run" if uv_bin else shlex.quote(sys.executable)
            cmd_line = f'*/{interval_minutes} * * * * {cmd_prefix} {shlex.quote(str(launcher_py))} --root {shlex.quote(str(repo_root.resolve()))} tick --async {marker}'
            proc = runner(["crontab", "-"], stdin_text="\n".join([*existing, cmd_line]) + "\n")
            if proc.returncode != 0:
                return {"ok": False, "platform": plat, "identifier": task_name, "error": proc.stderr or proc.stdout}
    else:
        label = f"io.agent-scheduler.{slug}"
        task_name = label
        home = home_dir or Path.home()
        plist_path = home / "Library" / "LaunchAgents" / f"{label}.plist"
        if not dry_run:
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            uv_bin = shutil.which("uv")
            prog_args = (
                [uv_bin, "run", str(launcher_py), "--root", str(repo_root.resolve()), "tick", "--async"]
                if uv_bin
                else [sys.executable, str(launcher_py), "--root", str(repo_root.resolve()), "tick", "--async"]
            )
            payload = {"Label": label, "ProgramArguments": prog_args, "StartInterval": interval_minutes * 60, "RunAtLoad": True}
            plist_path.write_bytes(plistlib.dumps(payload))
            proc = runner(["launchctl", "load", str(plist_path)])
            if proc.returncode != 0:
                return {"ok": False, "platform": plat, "identifier": label, "error": proc.stderr or proc.stdout}

    if not dry_run:
        _, cfg = _load_registry_and_config(state_dir)
        cfg["scheduler_installed"] = True
        cfg["scheduler_platform"] = plat
        cfg["scheduler_id"] = task_name
        if tick_python:
            cfg["scheduler_python"] = tick_python
        _write_json_atomic(state_dir / "config.json", cfg)
    res: dict[str, Any] = {"ok": True, "dry_run": dry_run, "platform": plat, "identifier": task_name, "interval_minutes": interval_minutes}
    if plat == "windows":
        res["tick_python"] = tick_python
        res["tick_python_gui"] = is_windows_gui_pe(Path(tick_python)) if tick_python else None
    return res


def uninstall_scheduler(
    *,
    repo_root: Path,
    state_dir: Path,
    platform: str = "auto",
    dry_run: bool = False,
    home_dir: Path | None = None,
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    plat = _target_platform(platform)
    slug = _repo_slug(repo_root)
    runner = cmd_runner or _default_cmd_runner
    residual = False

    if plat == "windows":
        task_name = rf"\AgentScheduler\{slug}"
        if not dry_run:
            q = runner(["schtasks", "/Query", "/TN", task_name])
            if q.returncode == 0:
                runner(["schtasks", "/Delete", "/TN", task_name, "/F"])
            residual = runner(["schtasks", "/Query", "/TN", task_name]).returncode == 0
    elif plat == "linux":
        marker = f"# AGENT_SCHEDULER_{slug}"
        task_name = marker
        if not dry_run:
            cur = runner(["crontab", "-l"])
            kept = [ln for ln in (cur.stdout or "").splitlines() if marker not in ln]
            runner(["crontab", "-"], stdin_text=("\n".join(kept) + "\n") if kept else "")
            after = runner(["crontab", "-l"])
            residual = marker in (after.stdout or "")
    else:
        label = f"io.agent-scheduler.{slug}"
        task_name = label
        home = home_dir or Path.home()
        plist_path = home / "Library" / "LaunchAgents" / f"{label}.plist"
        if not dry_run:
            if plist_path.is_file():
                runner(["launchctl", "unload", str(plist_path)])
                plist_path.unlink()
            residual = plist_path.is_file()

    if not dry_run:
        _, cfg = _load_registry_and_config(state_dir)
        cfg["scheduler_installed"] = False
        _write_json_atomic(state_dir / "config.json", cfg)
    return {"ok": not residual, "dry_run": dry_run, "platform": plat, "identifier": task_name, "residual_installed": residual}


def decommission_host(
    *,
    repo_root: Path,
    state_dir: Path,
    backup_dest: str = "",
    platform: str = "auto",
    home_dir: Path | None = None,
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    dest_dir = Path(backup_dest) if backup_dest else repo_root / ".agent-scheduler-backups"
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = utc_now().strftime("%Y%m%d-%H%M%SZ")
    zip_path = dest_dir / f"agent-scheduler-backup-{stamp}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(state_dir.rglob("*")):
            if path.is_file() and path.name != "tick.lock":
                zf.write(path, path.relative_to(state_dir.parent).as_posix())

    env_keys: list[str] = []
    env_file = repo_root / ".env"
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8-sig").splitlines():
            ln = raw.strip()
            if ln and not ln.startswith("#") and "=" in ln:
                env_keys.append(ln.split("=", 1)[0].strip())

    uninst = uninstall_scheduler(repo_root=repo_root, state_dir=state_dir, platform=platform, home_dir=home_dir, cmd_runner=cmd_runner)
    return {"ok": bool(uninst.get("ok")), "backup_zip": str(zip_path), "env_key_names": env_keys, "uninstall": uninst}


def build_doctor_report(
    *,
    repo_root: Path,
    state_dir: Path,
    platform: str = "auto",
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    dsh_home: Path | None = None,
) -> dict[str, Any]:
    reg, cfg = _load_registry_and_config(state_dir)
    op_tz = reg.get("operator_timezone", "Asia/Shanghai")
    ref = utc_now()
    order = cfg.get("runner_order") or DEFAULT_RUNNER_ORDER
    profiles = cfg.get("runner_profiles") or copy.deepcopy(DEFAULT_RUNNER_PROFILES)
    health = get_runner_health(state_dir, runners=order, now_utc=ref)
    runners: list[dict[str, Any]] = []
    for idx, r in enumerate(order, 1):
        prof = profiles.get(r, {})
        item: dict[str, Any] = {
            "priority": idx,
            "runner": r,
            "binary": resolve_runner_binary(r),
            "profile": prof,
            **health.get(r, {}),
        }
        if r == "dsh":
            item["routes"] = resolve_dsh_routes(prof, dsh_home=dsh_home)
        runners.append(item)
    open_reviews = 0
    if (state_dir / "state.db").is_file():
        with _open_db(state_dir) as conn:
            open_reviews = int(conn.execute("SELECT COUNT(*) FROM review_items WHERE status = 'open'").fetchone()[0])

    cost_cache_hints: list[dict[str, str]] = []
    for entry in reg.get("automations", []):
        if not isinstance(entry, dict):
            continue
        p_rel = str(entry.get("prompt_file") or "").strip()
        p_txt = ""
        if p_rel and (state_dir / p_rel).is_file():
            try:
                p_txt = (state_dir / p_rel).read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                p_txt = ""
        cost_cache_hints.extend(lint_task_cache_and_cost(entry, p_txt))

    plat = _target_platform(platform)
    rep: dict[str, Any] = {
        "ok": True,
        "utc": to_utc_iso(ref),
        "operator_time": format_operator_time(ref, op_tz),
        "platform": plat,
        "scheduler_installed": bool(cfg.get("scheduler_installed")),
        "paused_all": bool(cfg.get("paused_all")),
        "active_tasks": len(reg.get("automations", [])),
        "retired_tasks": len(reg.get("retired_automations", [])),
        "open_review_items": open_reviews,
        "pending_priority_items": len(list_priority_items(state_dir, include_closed=False)),
        "runners": runners,
        "cost_cache_hints": cost_cache_hints,
    }
    if plat == "windows":
        saved_py = str(cfg.get("scheduler_python") or "").strip()
        tick_py = saved_py if (saved_py and Path(saved_py).is_file()) else resolve_windows_pythonw(repo_root=repo_root)
        rep["tick_python"] = tick_py
        rep["tick_python_gui"] = is_windows_gui_pe(Path(tick_py))
    return rep


def parse_dsh_routes_spec(
    spec: str,
    *,
    default_model: str = "",
    default_effort: str = "max",
) -> list[dict[str, Any]]:
    routes: list[dict[str, Any]] = []
    for raw_tok in (spec or "").split(","):
        tok = raw_tok.strip()
        if not tok:
            continue
        parts = [p.strip() for p in tok.split(":")]
        prov = parts[0]
        if not prov:
            raise ValueError(f"Invalid route entry: {raw_tok}")
        mod = (parts[1] if len(parts) >= 2 and parts[1] else "") or (
            "deepseek-flash" if prov == "deepseek-official" and (not default_model or default_model == "deepseek-v4.1-flash") else default_model
        )
        raw_eff = parts[2].lower() if len(parts) >= 3 and parts[2] != "" else default_effort.lower()
        eff = "" if raw_eff == "none" else raw_eff
        routes.append({"provider": prov, "model": mod, "effort": eff, "enabled": True})
    return routes


def configure_dsh_routes(
    state_dir: Path,
    *,
    routes_spec: str = "",
    enable_official: bool = False,
    disable_official: bool = False,
    official_model: str = "",
    official_effort: str = "",
    official_priority: str = "",
    auto_discover: str = "",
    default_model: str = "",
    default_effort: str = "",
    dsh_home: Path | None = None,
) -> dict[str, Any]:
    _reg, cfg = _load_registry_and_config(state_dir)
    profiles = cfg.get("runner_profiles") or {}
    prof = dict(profiles.get("dsh", {}))

    if default_model:
        prof["default_model"] = default_model.strip()
    if default_effort:
        eff_d = default_effort.strip().lower()
        prof["default_effort"] = "" if eff_d == "none" else eff_d
    if auto_discover in {"true", "false"}:
        prof["auto_discover_providers"] = auto_discover == "true"

    def_mod = str(prof.get("default_model") or "").strip()
    def_eff = str(prof.get("default_effort") or "max").strip()
    existing_routes = [dict(r) for r in (prof.get("routes") or []) if isinstance(r, dict) and r.get("provider")]

    if routes_spec.strip():
        parsed = parse_dsh_routes_spec(routes_spec, default_model=def_mod, default_effort=def_eff)
        if not parsed:
            raise ValueError("Route list cannot be empty")
        if "deepseek-official" not in {r["provider"] for r in parsed}:
            prev_off = next((r for r in existing_routes if r.get("provider") == "deepseek-official"), None)
            if prev_off is not None:
                parsed.append(dict(prev_off))
        routes = parsed
    else:
        routes = existing_routes

    off_idx = next((i for i, r in enumerate(routes) if r.get("provider") == "deepseek-official"), -1)
    if off_idx == -1 and any((enable_official, disable_official, official_model, official_effort, official_priority)):
        routes.append({"provider": "deepseek-official", "model": "deepseek-flash", "effort": def_eff or "max", "enabled": False})
        off_idx = len(routes) - 1

    if off_idx != -1:
        off_entry = dict(routes[off_idx])
        if enable_official:
            off_entry["enabled"] = True
        if disable_official:
            off_entry["enabled"] = False
        if official_model:
            off_entry["model"] = official_model.strip()
        if official_effort:
            oe = official_effort.strip().lower()
            off_entry["effort"] = "" if oe == "none" else oe
        routes[off_idx] = off_entry
        if official_priority in {"first", "last"}:
            routes.pop(off_idx)
            if official_priority == "first":
                routes.insert(0, off_entry)
            else:
                routes.append(off_entry)

    prof["routes"] = routes
    for stale_key in ("providers", "model", "reasoning_effort"):
        prof.pop(stale_key, None)
    profiles["dsh"] = prof
    cfg["runner_profiles"] = profiles
    _write_json_atomic(state_dir / "config.json", cfg)
    return {
        "ok": True,
        "profile": prof,
        "effective_routes": resolve_dsh_routes(prof, dsh_home=dsh_home),
    }


def export_plugin(dest: Path, *, overwrite: bool = False) -> dict[str, Any]:
    target = Path(dest).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": "multi-agent-scheduler",
        "version": "1.2.0",
        "description": "Repo-hosted deterministic cron scheduler, priority one-off override queue, desktop browser readiness probe, per-runner model/effort profiles, dynamic dsh routing, and headless multi-agent failover.",
        "skills": ["skills/multi-agent-scheduler"],
        "rules": ["rules/AGENTS.md"],
    }
    _write_json_atomic(target / "plugin.json", manifest)
    (target / "rules").mkdir(parents=True, exist_ok=True)
    (target / "rules" / "AGENTS.md").write_text(
        "# Multi-Agent Scheduler Rules\n\n"
        "- If a repository contains `.agent-scheduler/registry.json`, load `multi-agent-scheduler` before editing or creating scheduled jobs.\n"
        "- Do not create duplicate desktop-UI automations when OS tick scheduling is active.\n"
        "- Keep timestamps stored as `UTC` internally and rendered in the configured `operator_timezone`.\n"
        "- Route approved one-off overrides through `.agent-scheduler/priority-queue.json` (`queue-add` / `queue-mark`) before routine backlog, and check desktop browser/app readiness before waking headless LLM runners.\n",
        encoding="utf-8",
    )
    skill_dest = target / "skills" / "multi-agent-scheduler"
    if skill_dest.exists() and overwrite:
        shutil.rmtree(skill_dest)
    shutil.copytree(SKILL_ROOT, skill_dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".venv"))
    return {"ok": True, "plugin_dir": str(target), "version": "1.2.0", "config_json_untouched": True}


def _handle_v2_cli(args: argparse.Namespace, repo_root: Path) -> dict[str, Any]:
    gdir = config_store.resolve_global_dir(getattr(args, "global_dir", "") or None)
    cmd = args.cmd

    if cmd == "status":
        return build_global_status_brief(
            gdir,
            repo_slug=getattr(args, "repo", "") or "",
            probe_agy=bool(getattr(args, "refresh", False)),
        )

    if cmd == "catalog":
        subcmd = getattr(args, "subcmd", None) or "list"
        if subcmd == "list":
            cat = build_unified_catalog(gdir, probe_agy=bool(getattr(args, "refresh", False)))
            ag = (getattr(args, "agent", "") or "").strip().lower()
            if ag:
                if ag not in config_store.VALID_AGENTS:
                    return {"ok": False, "error": f"Invalid agent {ag!r}; valid={config_store.VALID_AGENTS}"}
                return {"ok": True, "agent": ag, "catalog": {ag: cat.get(ag) or {}}}
            return {"ok": True, "catalog": cat}

    if cmd == "pool":
        subcmd = getattr(args, "subcmd", None) or "list"
        cfg = config_store.load_global_config(gdir, create_if_missing=(subcmd not in {"list", "show"}))
        pools = cfg.get("provider_pools") or {}
        if subcmd == "list":
            ag = (getattr(args, "agent", "") or "").strip().lower()
            filtered = {
                k: v for k, v in pools.items()
                if not ag or str((v or {}).get("agent") or "dsh").lower() == ag
            }
            return {"ok": True, "pools": filtered}
        if subcmd == "show":
            if args.name not in pools:
                return {"ok": False, "error": f"Unknown pool: {args.name}"}
            return {"ok": True, "name": args.name, "pool": pools[args.name]}
        if subcmd == "create":
            try:
                return config_store.create_pool(
                    gdir,
                    args.name,
                    agent=args.agent,
                    display_name=args.display_name,
                    actor="cli",
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd == "delete":
            try:
                return config_store.delete_pool(gdir, args.name, actor="cli")
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd == "add-route":
            pool_obj = pools.get(args.pool)
            if not pool_obj:
                return {"ok": False, "error": f"Unknown pool: {args.pool}"}
            p_agent = str(pool_obj.get("agent") or "dsh").strip().lower()
            if not getattr(args, "force", False):
                cat = build_unified_catalog(gdir, probe_agy=False)
                val = validate_endpoint_against_catalog(cat, p_agent, args.provider, args.model, args.effort)
                if not val.get("ok"):
                    return val
            try:
                return config_store.upsert_pool_route(
                    gdir,
                    args.pool,
                    provider=args.provider,
                    model=args.model,
                    effort=args.effort,
                    enabled=(args.enabled == "true"),
                    route_id=args.route_id,
                    priority=args.priority,
                    max_concurrency=args.concurrency,
                    actor="cli",
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd == "remove-route":
            try:
                return config_store.remove_pool_route(gdir, args.pool, args.route_id, actor="cli")
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd == "toggle-route":
            try:
                return config_store.toggle_pool_route(
                    gdir, args.pool, args.route_id, enabled=(args.enabled == "true"), actor="cli"
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd == "reorder":
            try:
                ids = [x.strip() for x in args.ordered_ids_csv.split(",") if x.strip()]
                return config_store.reorder_pool_routes(gdir, args.pool, ids, actor="cli")
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd == "set-routes":
            pool_obj = pools.get(args.pool)
            if not pool_obj:
                return {"ok": False, "error": f"Unknown pool: {args.pool}"}
            p_agent = str(pool_obj.get("agent") or "dsh").strip().lower()
            try:
                parsed = json.loads(args.routes_json)
            except json.JSONDecodeError as exc:
                return {"ok": False, "error": f"Invalid --routes-json: {exc}"}
            if not isinstance(parsed, list):
                return {"ok": False, "error": "--routes-json must be a JSON array"}
            if not getattr(args, "force", False):
                cat = build_unified_catalog(gdir, probe_agy=False)
                for idx, rt in enumerate(parsed):
                    if not isinstance(rt, dict):
                        return {"ok": False, "error": f"route[{idx}] must be an object"}
                    val = validate_endpoint_against_catalog(
                        cat, p_agent, str(rt.get("provider") or ""), str(rt.get("model") or ""), str(rt.get("effort") or "")
                    )
                    if not val.get("ok"):
                        return val
            try:
                return config_store.set_pool_routes(
                    gdir, args.pool, parsed, display_name=args.display_name, actor="cli"
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}

    if cmd == "mode":
        subcmd = getattr(args, "subcmd", None) or "show"
        if subcmd == "show":
            cfg = config_store.load_global_config(gdir, create_if_missing=False)
            return {
                "ok": True,
                "global_dir": str(gdir),
                "mode": cfg.get("mode"),
                "single_primary_profile": cfg.get("single_primary_profile"),
                "default_escalation_profile": cfg.get("default_escalation_profile"),
            }
        if subcmd == "set":
            try:
                return config_store.set_global_mode(
                    gdir,
                    args.mode,
                    primary_profile=args.primary_profile,
                    actor="cli",
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}

    if cmd == "profile":
        subcmd = getattr(args, "subcmd", None) or "list"
        cfg = config_store.load_global_config(
            gdir,
            create_if_missing=(subcmd in {"set-targets", "toggle-target", "create", "delete", "add-target", "remove-target", "reorder"}),
        )
        profs = cfg.get("profiles") or {}
        if subcmd == "list":
            return {"ok": True, "profiles": profs}
        if subcmd == "show":
            if args.name not in profs:
                return {"ok": False, "error": f"Unknown profile: {args.name}"}
            return {"ok": True, "name": args.name, "profile": profs[args.name]}
        if subcmd == "create":
            parsed_targets = None
            if args.targets_json:
                try:
                    parsed_targets = json.loads(args.targets_json)
                except json.JSONDecodeError as exc:
                    return {"ok": False, "error": f"Invalid --targets-json: {exc}"}
                if not isinstance(parsed_targets, list):
                    return {"ok": False, "error": "--targets-json must be a JSON array"}
            try:
                return config_store.create_profile(
                    gdir, args.name, description=args.description, targets=parsed_targets, actor="cli"
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd == "delete":
            try:
                return config_store.delete_profile(gdir, args.name, actor="cli")
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd == "add-target":
            ag = args.agent.strip().lower()
            pool_name = (args.pool or "").strip()
            prov = (args.provider or "").strip()
            mod = (args.model or "").strip()
            eff = (args.effort or "").strip()
            if pool_name:
                tgt: dict[str, Any] = {
                    "id": args.target_id or f"{ag}-{pool_name}",
                    "agent": ag,
                    "route_mode": "pool",
                    "provider_pool": pool_name,
                    "model": "",
                    "effort": eff,
                    "enabled": args.enabled == "true",
                }
            else:
                if not prov:
                    prov = config_store._default_provider_for_agent(ag)
                if not mod:
                    return {"ok": False, "error": "--model is required when adding a direct target without --pool"}
                if not getattr(args, "force", False):
                    cat = build_unified_catalog(gdir, probe_agy=False)
                    val = validate_endpoint_against_catalog(cat, ag, prov, mod, eff)
                    if not val.get("ok"):
                        return val
                if ag == "agy" and not config_store.agy_model_supports_effort(mod):
                    eff = ""
                tgt = {
                    "id": args.target_id or f"{ag}-{prov}",
                    "agent": ag,
                    "route_mode": "direct",
                    "provider": prov,
                    "model": mod,
                    "effort": eff if (ag == "agy" and not config_store.agy_model_supports_effort(mod)) else (eff or "high"),
                    "enabled": args.enabled == "true",
                }
            idx_val = args.index if args.index >= 0 else None
            try:
                return config_store.add_profile_target(gdir, args.name, tgt, index=idx_val, actor="cli")
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd == "remove-target":
            try:
                return config_store.remove_profile_target(gdir, args.name, args.target_id, actor="cli")
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd == "reorder":
            try:
                ids = [x.strip() for x in args.ordered_ids_csv.split(",") if x.strip()]
                return config_store.reorder_profile_targets(gdir, args.name, ids, actor="cli")
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd == "set-targets":
            if args.name not in profs:
                profs[args.name] = {"description": args.description or args.name, "targets": []}
            try:
                parsed = json.loads(args.targets_json)
            except json.JSONDecodeError as exc:
                return {"ok": False, "error": f"Invalid --targets-json: {exc}"}
            if not isinstance(parsed, list):
                return {"ok": False, "error": "--targets-json must be a JSON array"}
            profs[args.name]["targets"] = parsed
            try:
                res = config_store.save_global_config(gdir, cfg, actor="cli", reason=f"profile:set-targets:{args.name}")
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            return {"ok": True, "name": args.name, "profile": profs[args.name], "snapshot_id": res["snapshot_id"]}
        if subcmd == "toggle-target":
            if args.name not in profs:
                return {"ok": False, "error": f"Unknown profile: {args.name}"}
            found = False
            for tgt in profs[args.name].get("targets") or []:
                if isinstance(tgt, dict) and str(tgt.get("id") or "") == args.target_id:
                    tgt["enabled"] = args.enabled == "true"
                    found = True
                    break
            if not found:
                return {"ok": False, "error": f"Unknown target id {args.target_id!r} in profile {args.name!r}"}
            res = config_store.save_global_config(
                gdir, cfg, actor="cli", reason=f"profile:toggle-target:{args.name}/{args.target_id}"
            )
            return {"ok": True, "name": args.name, "target_id": args.target_id, "enabled": args.enabled == "true", "snapshot_id": res["snapshot_id"]}

    if cmd == "provider":
        subcmd = getattr(args, "subcmd", None) or "list"
        cfg = config_store.load_global_config(
            gdir,
            create_if_missing=(subcmd in {"enable", "disable", "set-order", "set-concurrency", "set", "sync-dsh", "align-dsh"}),
        )
        pool_name = getattr(args, "pool", "dsh_default")
        pools = cfg.setdefault("provider_pools", {})
        pool = pools.setdefault(pool_name, {"agent": "dsh", "display_name": pool_name, "auto_discover": False, "routes": []})
        routes = pool.setdefault("routes", [])
        if subcmd == "list":
            health = runner_engine.get_provider_health(gdir)
            return {
                "ok": True,
                "pool": pool_name,
                "routes": routes,
                "provider_settings": cfg.get("provider_settings") or {},
                "health": health,
                "health_summary": runner_engine.summarize_provider_health(health),
            }
        if subcmd == "health":
            health = runner_engine.get_provider_health(gdir)
            return {
                "ok": True,
                "health": health,
                "health_summary": runner_engine.summarize_provider_health(health),
                "active_slots": runner_engine.list_active_provider_slots(gdir),
            }
        if subcmd == "set":
            try:
                en_arg = None if not args.enabled else (args.enabled == "true")
                conc_arg = args.concurrency if args.concurrency > 0 else None
                res = config_store.set_provider_setting(
                    gdir,
                    args.provider_key,
                    enabled=en_arg,
                    max_concurrency=conc_arg,
                    disabled_reason=args.reason if args.reason else None,
                    actor="cli",
                )
                pkey = res["provider_key"]
                if en_arg is not None:
                    runner_engine.set_provider_manual_status(gdir, pkey, enabled=en_arg, reason=args.reason)
                return res
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd == "sync-dsh":
            return web_console._sync_dsh_pool_into_global(
                gdir, prune_missing=(args.prune_missing == "true"), actor="cli"
            )
        if subcmd == "align-dsh":
            try:
                al = align_dsh_profiles(args.source)
                sy = web_console._sync_dsh_pool_into_global(gdir, prune_missing=True, actor="cli")
                return {
                    "ok": True,
                    "source": al["source"],
                    "updated_profiles": al["updated_profiles"],
                    "backups": al["backups"],
                    "sync": sy,
                    "dsh_drift": al["drift"],
                }
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd == "smoke":
            parsed_targets: list[dict[str, str]] | None = None
            raw_targets = getattr(args, "targets", None) or []
            if raw_targets:
                parsed_targets = []
                for spec in raw_targets:
                    parts = [p.strip() for p in str(spec).split(":", 2)]
                    if len(parts) < 2 or not parts[0] or not parts[1]:
                        return {"ok": False, "error": f"Invalid --target {spec!r}; expected 'agent:provider[:model]'"}
                    parsed_targets.append(
                        {
                            "runner": parts[0].lower(),
                            "provider": parts[1],
                            "model": parts[2] if len(parts) == 3 else "",
                        }
                    )
            return web_console.run_smoke_targets(
                gdir,
                targets=parsed_targets,
                pool_name=getattr(args, "pool", "") or "",
            )
        if subcmd in {"enable", "disable"}:
            want_en = subcmd == "enable"
            pname = args.name.strip()
            pkey = pname if ":" in pname else f"dsh:{pname}"
            bare_prov = pkey.split(":", 1)[1]
            for rt in routes:
                if str(rt.get("provider") or "") == bare_prov:
                    rt["enabled"] = want_en
                    if want_en:
                        rt.pop("disabled_reason", None)
                    elif args.reason:
                        rt["disabled_reason"] = args.reason
            cfg.setdefault("provider_settings", {})[pkey] = {
                **dict((cfg.get("provider_settings") or {}).get(pkey) or {"max_concurrency": 2}),
                "enabled": want_en,
                **({"disabled_reason": args.reason} if (not want_en and args.reason) else {}),
            }
            if want_en:
                cfg["provider_settings"][pkey].pop("disabled_reason", None)
            res = config_store.save_global_config(gdir, cfg, actor="cli", reason=f"provider:{subcmd}:{pname}")
            hres = runner_engine.set_provider_manual_status(gdir, pkey, enabled=want_en, reason=getattr(args, "reason", ""))
            return {"ok": True, "provider": pname, "enabled": want_en, "health": hres, "snapshot_id": res["snapshot_id"]}
        if subcmd == "set-order":
            wanted = [x.strip() for x in args.order_csv.split(",") if x.strip()]
            by_name = {str(rt.get("provider") or ""): rt for rt in routes}
            new_routes: list[dict[str, Any]] = []
            for idx, pname in enumerate(wanted, start=1):
                item = dict(by_name.pop(pname, {"provider": pname, "model": "deepseek-v4.1-flash", "effort": "max", "enabled": True, "max_concurrency": 2}))
                item["priority"] = idx
                new_routes.append(item)
            offset = len(new_routes)
            for idx, item in enumerate(by_name.values(), start=1):
                copied = dict(item)
                copied["priority"] = offset + idx
                new_routes.append(copied)
            pool["routes"] = new_routes
            res = config_store.save_global_config(gdir, cfg, actor="cli", reason=f"provider:set-order:{pool_name}")
            return {"ok": True, "pool": pool_name, "routes": new_routes, "snapshot_id": res["snapshot_id"]}
        if subcmd == "set-concurrency":
            if int(args.max_concurrency) < 1:
                return {"ok": False, "error": "max_concurrency must be >= 1"}
            pname = args.name.strip()
            pkey = pname if ":" in pname else f"dsh:{pname}"
            bare_prov = pkey.split(":", 1)[1]
            matched = False
            for rt in routes:
                if str(rt.get("provider") or "") == bare_prov:
                    rt["max_concurrency"] = int(args.max_concurrency)
                    matched = True
            if not matched:
                routes.append(
                    {"provider": bare_prov, "model": "deepseek-v4.1-flash", "effort": "max", "enabled": True, "max_concurrency": int(args.max_concurrency), "priority": len(routes) + 1}
                )
            cfg.setdefault("provider_settings", {})[pkey] = {
                **dict((cfg.get("provider_settings") or {}).get(pkey) or {"enabled": True}),
                "max_concurrency": int(args.max_concurrency),
            }
            res = config_store.save_global_config(gdir, cfg, actor="cli", reason=f"provider:concurrency:{pname}")
            return {"ok": True, "provider": pname, "max_concurrency": int(args.max_concurrency), "snapshot_id": res["snapshot_id"]}
        if subcmd == "reset":
            target_key = (args.provider or "").strip()
            cleared = runner_engine.reset_provider_health(gdir, target_key)
            for pkey, pset in (cfg.get("provider_settings") or {}).items():
                if not isinstance(pset, dict) or pset.get("enabled") is not False:
                    continue
                if target_key and pkey != target_key:
                    continue
                runner_engine.set_provider_manual_status(
                    gdir, pkey, enabled=False, reason=str(pset.get("disabled_reason") or "manual")
                )
            return {"ok": True, "cleared": cleared, "provider": target_key or "all"}

    if cmd == "task-route":
        subcmd = getattr(args, "subcmd", None) or "list"
        if subcmd == "list":
            cfg = config_store.load_global_config(gdir, create_if_missing=False)
            slug = args.repo or ""
            routes = cfg.get("task_routes") or {}
            canaries = cfg.get("canary_tasks") or {}
            if slug:
                return {"ok": True, "repo_slug": slug, "task_routes": routes.get(slug) or {}, "canary_tasks": canaries.get(slug) or []}
            return {"ok": True, "task_routes": routes, "canary_tasks": canaries}
        if subcmd == "set":
            try:
                en_val = None if not args.enabled else (args.enabled == "true")
                return config_store.set_task_route(
                    gdir,
                    args.repo,
                    args.task_id,
                    profile=args.profile,
                    escalation_profile=args.escalation,
                    enabled=en_val,
                    actor="cli",
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd in {"canary-add", "canary-remove"}:
            return config_store.set_canary_task(gdir, args.repo, args.task_id, in_canary=(subcmd == "canary-add"), actor="cli")
        if subcmd == "reset-breaker":
            return runner_engine.reset_task_breaker(gdir, args.repo, args.task_id)

    if cmd == "repo":
        subcmd = getattr(args, "subcmd", None) or "list"
        if subcmd == "list":
            cfg = config_store.load_global_config(gdir, create_if_missing=False)
            return {"ok": True, "repos": cfg.get("repos") or {}}
        if subcmd == "register":
            try:
                return config_store.register_repo(
                    gdir,
                    args.path or repo_root,
                    slug=args.slug,
                    adapter=args.adapter,
                    state_rel=args.state_rel,
                    actor="cli",
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if subcmd == "unregister":
            return config_store.unregister_repo(gdir, args.slug, actor="cli")

    if cmd == "audit":
        subcmd = getattr(args, "subcmd", None) or "report"
        if subcmd == "report":
            return quality_gate.build_profile_scorecard(gdir, repo_slug=args.repo, days=args.days)
        if subcmd == "runs":
            runs = quality_gate.list_audit_runs(gdir, repo_slug=args.repo, task_id=args.task_id, limit=args.limit)
            return {"ok": True, "count": len(runs), "runs": runs}
        if subcmd == "snapshots":
            snaps = config_store.list_config_snapshots(gdir)
            return {"ok": True, "count": len(snaps), "snapshots": snaps}
        if subcmd == "rollback":
            return config_store.rollback_global_config(gdir, args.snapshot_id, actor="cli")
        if subcmd == "prune":
            return quality_gate.prune_storage(
                gdir,
                audit_days=args.audit_days,
                config_audit_days=args.config_days,
                run_file_days=args.run_days,
                dry_run=args.dry_run,
            )

    return {"ok": False, "error": f"Unknown command: {cmd}"}


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Portable multi-agent repo scheduler & failover CLI.")
    parser.add_argument("--root", default="", help="Target repository root (defaults to cwd)")
    parser.add_argument("--state-dir", default="", help="Override .agent-scheduler directory")
    parser.add_argument("--global-dir", default="", help="Override global ~/.agent-scheduler directory")
    sub = parser.add_subparsers(dest="cmd")

    p_init = sub.add_parser("init")
    p_init.add_argument("--operator-tz", default="Asia/Shanghai")
    p_init.add_argument("--order", default=",".join(DEFAULT_RUNNER_ORDER))
    p_init.add_argument("--json", action="store_true")

    p_add = sub.add_parser("add")
    p_add.add_argument("--id", required=True)
    p_add.add_argument("--name", default="")
    p_add.add_argument("--cron", required=True)
    p_add.add_argument("--prompt", default="")
    p_add.add_argument("--prompt-file", default="")
    p_add.add_argument("--precheck-cmd", default="")
    p_add.add_argument("--timeout", type=int, default=300)
    p_add.add_argument("--desktop-app", default="", choices=VALID_DESKTOP_APPS)
    p_add.add_argument("--desktop-probe-cmd", default="")
    p_add.add_argument("--desktop-launch-cmd", default="")
    p_add.add_argument("--desktop-wait", type=int, default=20)
    p_add.add_argument("--default-profile", default="")
    p_add.add_argument("--escalation-profile", default="")
    p_add.add_argument("--verify-cmd", default="")
    p_add.add_argument("--exclusive-resource", default="")
    p_add.add_argument("--json", action="store_true")

    for cmd_name in ("list", "pause-all", "resume-all"):
        p = sub.add_parser(cmd_name)
        p.add_argument("--json", action="store_true")

    p_doc = sub.add_parser("doctor")
    p_doc.add_argument("--smoke-test", action="store_true")
    p_doc.add_argument("--runner", default="")
    p_doc.add_argument("--timeout", type=int, default=90)
    p_doc.add_argument("--json", action="store_true")

    for cmd_name in ("enable", "disable"):
        p = sub.add_parser(cmd_name)
        p.add_argument("task_id")
        p.add_argument("--json", action="store_true")

    p_ret = sub.add_parser("retire")
    p_ret.add_argument("task_id")
    p_ret.add_argument("--reason", default="")
    p_ret.add_argument("--purge-files", action="store_true")
    p_ret.add_argument("--dry-run", action="store_true")
    p_ret.add_argument("--json", action="store_true")

    p_ord = sub.add_parser("set-order")
    p_ord.add_argument("order_csv")
    p_ord.add_argument("--json", action="store_true")

    p_prof = sub.add_parser("set-runner-profile")
    p_prof.add_argument("runner", choices=VALID_RUNNERS)
    p_prof.add_argument("--model", default=None)
    p_prof.add_argument("--effort", default="")
    p_prof.add_argument("--mode", default="")
    p_prof.add_argument("--skip-permissions", default="", choices=("", "true", "false"))
    p_prof.add_argument("--auto-discover", default="", choices=("", "true", "false"))
    p_prof.add_argument("--permission-mode", default="")
    p_prof.add_argument("--allowed-tools", default="")
    p_prof.add_argument("--json", action="store_true")

    p_dsh_prov = sub.add_parser("dsh-providers")
    p_dsh_prov.add_argument("--profile", default="")
    p_dsh_prov.add_argument("--json", action="store_true")

    p_dsh_rt = sub.add_parser("set-dsh-routes")
    p_dsh_rt.add_argument("--routes", default="")
    p_dsh_rt.add_argument("--enable-official", action="store_true")
    p_dsh_rt.add_argument("--disable-official", action="store_true")
    p_dsh_rt.add_argument("--official-model", default="")
    p_dsh_rt.add_argument("--official-effort", default="")
    p_dsh_rt.add_argument("--official-priority", default="", choices=("", "first", "last"))
    p_dsh_rt.add_argument("--auto-discover", default="", choices=("", "true", "false"))
    p_dsh_rt.add_argument("--default-model", default="")
    p_dsh_rt.add_argument("--default-effort", default="")
    p_dsh_rt.add_argument("--json", action="store_true")

    p_rst = sub.add_parser("reset-health")
    p_rst.add_argument("--runner", default="")
    p_rst.add_argument("--json", action="store_true")

    p_inst = sub.add_parser("install")
    p_inst.add_argument("--interval", type=int, default=5)
    p_inst.add_argument("--platform", default="auto")
    p_inst.add_argument("--dry-run", action="store_true")
    p_inst.add_argument("--json", action="store_true")

    p_un = sub.add_parser("uninstall")
    p_un.add_argument("--platform", default="auto")
    p_un.add_argument("--dry-run", action="store_true")
    p_un.add_argument("--json", action="store_true")

    p_dec = sub.add_parser("decommission")
    p_dec.add_argument("--backup-dest", default="")
    p_dec.add_argument("--platform", default="auto")
    p_dec.add_argument("--json", action="store_true")

    p_tick = sub.add_parser("tick")
    p_tick.add_argument("--now-utc", default="")
    p_tick.add_argument("--dry-run", action="store_true")
    p_tick.add_argument("--async", dest="async_mode", action="store_true")
    p_tick.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run")
    p_run.add_argument("--id", required=True)
    p_run.add_argument("--slot-key", default="")
    p_run.add_argument("--force", action="store_true")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--runner", default="")
    p_run.add_argument("--json", action="store_true")

    p_logs = sub.add_parser("logs")
    p_logs.add_argument("--id", default="")
    p_logs.add_argument("--limit", type=int, default=20)
    p_logs.add_argument("--json", action="store_true")

    p_res = sub.add_parser("resume")
    p_res.add_argument("--run-id", default="")
    p_res.add_argument("--last", action="store_true")
    p_res.add_argument("--json", action="store_true")

    p_rev = sub.add_parser("resolve-review")
    p_rev.add_argument("item_id")
    p_rev.add_argument("--json", action="store_true")

    p_exp = sub.add_parser("export-plugin")
    p_exp.add_argument("--dest", required=True)
    p_exp.add_argument("--overwrite", action="store_true")
    p_exp.add_argument("--json", action="store_true")

    p_qadd = sub.add_parser("queue-add")
    p_qadd.add_argument("--task-id", default="", help="Target task ID (omit for any task)")
    p_qadd.add_argument("--title", required=True)
    p_qadd.add_argument("--payload-json", default="")
    p_qadd.add_argument("--payload-file", default="")
    p_qadd.add_argument("--not-before-utc", default="")
    p_qadd.add_argument("--approved-by", default="operator")
    p_qadd.add_argument("--id", dest="item_id", default="")
    p_qadd.add_argument("--json", action="store_true")

    p_qlist = sub.add_parser("queue-list")
    p_qlist.add_argument("--task-id", default="")
    p_qlist.add_argument("--all", dest="include_closed", action="store_true")
    p_qlist.add_argument("--due-only", action="store_true")
    p_qlist.add_argument("--json", action="store_true")

    p_qmark = sub.add_parser("queue-mark")
    p_qmark.add_argument("item_id")
    p_qmark.add_argument("--status", required=True, choices=VALID_PRIORITY_STATUSES)
    p_qmark.add_argument("--note", default="")
    p_qmark.add_argument("--json", action="store_true")

    p_desk = sub.add_parser("check-desktop")
    p_desk.add_argument("--app", default="ego-lite", choices=("", "ego-lite"))
    p_desk.add_argument("--probe-cmd", default="")
    p_desk.add_argument("--launch-cmd", default="")
    p_desk.add_argument("--wait", type=int, default=20)
    p_desk.add_argument("--json", action="store_true")

    p_status = sub.add_parser("status")
    p_status.add_argument("--repo", default="")
    p_status.add_argument("--refresh", action="store_true")
    p_status.add_argument("--json", action="store_true")

    p_cat = sub.add_parser("catalog")
    cat_sub = p_cat.add_subparsers(dest="subcmd")
    c_list = cat_sub.add_parser("list")
    c_list.add_argument("--agent", default="")
    c_list.add_argument("--refresh", action="store_true")
    c_list.add_argument("--json", action="store_true")

    p_pool = sub.add_parser("pool")
    pool_sub = p_pool.add_subparsers(dest="subcmd")
    pl_list = pool_sub.add_parser("list")
    pl_list.add_argument("--agent", default="")
    pl_list.add_argument("--json", action="store_true")
    pl_show = pool_sub.add_parser("show")
    pl_show.add_argument("name")
    pl_show.add_argument("--json", action="store_true")
    pl_cr = pool_sub.add_parser("create")
    pl_cr.add_argument("name")
    pl_cr.add_argument("--agent", default="dsh", choices=config_store.VALID_AGENTS)
    pl_cr.add_argument("--display-name", default="")
    pl_cr.add_argument("--json", action="store_true")
    pl_del = pool_sub.add_parser("delete")
    pl_del.add_argument("name")
    pl_del.add_argument("--json", action="store_true")
    pl_add = pool_sub.add_parser("add-route")
    pl_add.add_argument("pool")
    pl_add.add_argument("--provider", required=True)
    pl_add.add_argument("--model", required=True)
    pl_add.add_argument("--effort", default="max")
    pl_add.add_argument("--enabled", default="true", choices=("true", "false"))
    pl_add.add_argument("--route-id", default="")
    pl_add.add_argument("--priority", type=int, default=0)
    pl_add.add_argument("--concurrency", type=int, default=2)
    pl_add.add_argument("--force", action="store_true")
    pl_add.add_argument("--json", action="store_true")
    pl_rm = pool_sub.add_parser("remove-route")
    pl_rm.add_argument("pool")
    pl_rm.add_argument("route_id")
    pl_rm.add_argument("--json", action="store_true")
    pl_tog = pool_sub.add_parser("toggle-route")
    pl_tog.add_argument("pool")
    pl_tog.add_argument("route_id")
    pl_tog.add_argument("--enabled", required=True, choices=("true", "false"))
    pl_tog.add_argument("--json", action="store_true")
    pl_ro = pool_sub.add_parser("reorder")
    pl_ro.add_argument("pool")
    pl_ro.add_argument("ordered_ids_csv")
    pl_ro.add_argument("--json", action="store_true")
    pl_sr = pool_sub.add_parser("set-routes")
    pl_sr.add_argument("pool")
    pl_sr.add_argument("--routes-json", required=True)
    pl_sr.add_argument("--display-name", default="")
    pl_sr.add_argument("--force", action="store_true")
    pl_sr.add_argument("--json", action="store_true")

    p_mode = sub.add_parser("mode")
    mode_sub = p_mode.add_subparsers(dest="subcmd")
    m_show = mode_sub.add_parser("show")
    m_show.add_argument("--json", action="store_true")
    m_set = mode_sub.add_parser("set")
    m_set.add_argument("mode", choices=config_store.VALID_MODES)
    m_set.add_argument("--primary-profile", default="")
    m_set.add_argument("--json", action="store_true")

    p_vprof = sub.add_parser("profile")
    vprof_sub = p_vprof.add_subparsers(dest="subcmd")
    vp_list = vprof_sub.add_parser("list")
    vp_list.add_argument("--json", action="store_true")
    vp_show = vprof_sub.add_parser("show")
    vp_show.add_argument("name")
    vp_show.add_argument("--json", action="store_true")
    vp_cr = vprof_sub.add_parser("create")
    vp_cr.add_argument("name")
    vp_cr.add_argument("--description", default="")
    vp_cr.add_argument("--targets-json", default="")
    vp_cr.add_argument("--json", action="store_true")
    vp_del = vprof_sub.add_parser("delete")
    vp_del.add_argument("name")
    vp_del.add_argument("--json", action="store_true")
    vp_add = vprof_sub.add_parser("add-target")
    vp_add.add_argument("name")
    vp_add.add_argument("--agent", required=True, choices=config_store.VALID_AGENTS)
    vp_add.add_argument("--pool", default="")
    vp_add.add_argument("--provider", default="")
    vp_add.add_argument("--model", default="")
    vp_add.add_argument("--effort", default="")
    vp_add.add_argument("--target-id", default="")
    vp_add.add_argument("--index", type=int, default=-1)
    vp_add.add_argument("--enabled", default="true", choices=("true", "false"))
    vp_add.add_argument("--force", action="store_true")
    vp_add.add_argument("--json", action="store_true")
    vp_rm = vprof_sub.add_parser("remove-target")
    vp_rm.add_argument("name")
    vp_rm.add_argument("target_id")
    vp_rm.add_argument("--json", action="store_true")
    vp_ro = vprof_sub.add_parser("reorder")
    vp_ro.add_argument("name")
    vp_ro.add_argument("ordered_ids_csv")
    vp_ro.add_argument("--json", action="store_true")
    vp_set = vprof_sub.add_parser("set-targets")
    vp_set.add_argument("name")
    vp_set.add_argument("--targets-json", required=True)
    vp_set.add_argument("--description", default="")
    vp_set.add_argument("--json", action="store_true")
    vp_tog = vprof_sub.add_parser("toggle-target")
    vp_tog.add_argument("name")
    vp_tog.add_argument("target_id")
    vp_tog.add_argument("--enabled", required=True, choices=("true", "false"))
    vp_tog.add_argument("--json", action="store_true")

    p_prov = sub.add_parser("provider")
    prov_sub = p_prov.add_subparsers(dest="subcmd")
    pr_list = prov_sub.add_parser("list")
    pr_list.add_argument("--pool", default="dsh_default")
    pr_list.add_argument("--json", action="store_true")
    pr_hlth = prov_sub.add_parser("health")
    pr_hlth.add_argument("--json", action="store_true")
    pr_set = prov_sub.add_parser("set")
    pr_set.add_argument("provider_key")
    pr_set.add_argument("--enabled", default="", choices=("", "true", "false"))
    pr_set.add_argument("--concurrency", type=int, default=0)
    pr_set.add_argument("--reason", default="")
    pr_set.add_argument("--json", action="store_true")
    pr_sync = prov_sub.add_parser("sync-dsh")
    pr_sync.add_argument("--prune-missing", default="true", choices=("true", "false"))
    pr_sync.add_argument("--json", action="store_true")
    pr_al = prov_sub.add_parser("align-dsh")
    pr_al.add_argument("--source", required=True, choices=("desktop", "web", "headless"))
    pr_al.add_argument("--json", action="store_true")
    pr_smk = prov_sub.add_parser("smoke")
    pr_smk.add_argument("--target", dest="targets", action="append", default=[])
    pr_smk.add_argument("--pool", default="")
    pr_smk.add_argument("--json", action="store_true")
    for act_name in ("enable", "disable"):
        pr_tog = prov_sub.add_parser(act_name)
        pr_tog.add_argument("name")
        pr_tog.add_argument("--pool", default="dsh_default")
        pr_tog.add_argument("--reason", default="")
        pr_tog.add_argument("--json", action="store_true")
    pr_ord = prov_sub.add_parser("set-order")
    pr_ord.add_argument("order_csv")
    pr_ord.add_argument("--pool", default="dsh_default")
    pr_ord.add_argument("--json", action="store_true")
    pr_conc = prov_sub.add_parser("set-concurrency")
    pr_conc.add_argument("name")
    pr_conc.add_argument("max_concurrency", type=int)
    pr_conc.add_argument("--pool", default="dsh_default")
    pr_conc.add_argument("--json", action="store_true")
    pr_rst = prov_sub.add_parser("reset")
    pr_rst.add_argument("--provider", default="")
    pr_rst.add_argument("--json", action="store_true")

    p_tr = sub.add_parser("task-route")
    tr_sub = p_tr.add_subparsers(dest="subcmd")
    tr_list = tr_sub.add_parser("list")
    tr_list.add_argument("--repo", default="")
    tr_list.add_argument("--json", action="store_true")
    tr_set = tr_sub.add_parser("set")
    tr_set.add_argument("task_id")
    tr_set.add_argument("--repo", required=True)
    tr_set.add_argument("--profile", default="")
    tr_set.add_argument("--escalation", default="")
    tr_set.add_argument("--enabled", default="", choices=("", "true", "false"))
    tr_set.add_argument("--json", action="store_true")
    for act_name in ("canary-add", "canary-remove", "reset-breaker"):
        tr_c = tr_sub.add_parser(act_name)
        tr_c.add_argument("task_id")
        tr_c.add_argument("--repo", required=True)
        tr_c.add_argument("--json", action="store_true")

    p_repo = sub.add_parser("repo")
    repo_sub = p_repo.add_subparsers(dest="subcmd")
    rp_list = repo_sub.add_parser("list")
    rp_list.add_argument("--json", action="store_true")
    rp_reg = repo_sub.add_parser("register")
    rp_reg.add_argument("path", nargs="?", default="")
    rp_reg.add_argument("--slug", default="")
    rp_reg.add_argument("--adapter", default="standard", choices=config_store.VALID_ADAPTERS)
    rp_reg.add_argument("--state-rel", default="")
    rp_reg.add_argument("--json", action="store_true")
    rp_un = repo_sub.add_parser("unregister")
    rp_un.add_argument("slug")
    rp_un.add_argument("--json", action="store_true")

    p_aud = sub.add_parser("audit")
    aud_sub = p_aud.add_subparsers(dest="subcmd")
    au_rep = aud_sub.add_parser("report")
    au_rep.add_argument("--repo", default="")
    au_rep.add_argument("--days", type=int, default=7)
    au_rep.add_argument("--json", action="store_true")
    au_runs = aud_sub.add_parser("runs")
    au_runs.add_argument("--repo", default="")
    au_runs.add_argument("--task-id", default="")
    au_runs.add_argument("--limit", type=int, default=20)
    au_runs.add_argument("--json", action="store_true")
    au_sn = aud_sub.add_parser("snapshots")
    au_sn.add_argument("--json", action="store_true")
    au_rb = aud_sub.add_parser("rollback")
    au_rb.add_argument("--snapshot-id", default="")
    au_rb.add_argument("--json", action="store_true")
    au_pr = aud_sub.add_parser("prune")
    au_pr.add_argument("--audit-days", type=int, default=60)
    au_pr.add_argument("--config-days", type=int, default=90)
    au_pr.add_argument("--run-days", type=int, default=30)
    au_pr.add_argument("--dry-run", action="store_true")
    au_pr.add_argument("--json", action="store_true")

    p_ui = sub.add_parser("ui")
    p_ui.add_argument("--host", default="127.0.0.1")
    p_ui.add_argument("--port", type=int, default=8787)
    p_ui.add_argument("--no-browser", action="store_true")
    p_ui.add_argument("--strict-port", action="store_true")
    p_ui.add_argument("--token", default="")
    p_ui.add_argument("--json", action="store_true")

    p_once = sub.add_parser("once", help="Manage silent one-shot scheduled jobs (now / at / in)")
    once_sub = p_once.add_subparsers(dest="once_cmd", required=True)
    p_oa = once_sub.add_parser("add")
    p_oa.add_argument("--repo", default="", help="Registered repo slug (optional; defaults to --root/cwd)")
    p_oa.add_argument("--id", required=True)
    p_oa.add_argument("--title", default="")
    p_oa.add_argument("--run-now", action="store_true")
    p_oa.add_argument("--run-at", default="", help="Beijing 'YYYY-MM-DD HH:MM' or ISO UTC")
    p_oa.add_argument("--in", dest="run_in", default="", help="Relative delay like '30m', '2h', '1d2h'")
    p_oa.add_argument("--disable-task", default="")
    p_oa.add_argument("--script", default="")
    p_oa.add_argument("--script-args", nargs="*", default=[])
    p_oa.add_argument("--prompt-file", default="")
    p_oa.add_argument("--runner", default="dsh")
    p_oa.add_argument("--overwrite", action="store_true")
    p_oa.add_argument("--json", action="store_true")

    p_ol = once_sub.add_parser("list")
    p_ol.add_argument("--repo", default="")
    p_ol.add_argument("--all", action="store_true")
    p_ol.add_argument("--json", action="store_true")

    p_or = once_sub.add_parser("run")
    p_or.add_argument("--repo", default="")
    p_or.add_argument("--id", required=True)
    p_or.add_argument("--json", action="store_true")

    p_oc = once_sub.add_parser("cancel")
    p_oc.add_argument("--repo", default="")
    p_oc.add_argument("--id", required=True)
    p_oc.add_argument("--json", action="store_true")

    p_olog = once_sub.add_parser("logs")
    p_olog.add_argument("--repo", default="")
    p_olog.add_argument("--id", required=True)
    p_olog.add_argument("--lines", type=int, default=80)
    p_olog.add_argument("--json", action="store_true")

    p_opr = once_sub.add_parser("prune")
    p_opr.add_argument("--repo", default="")
    p_opr.add_argument("--json", action="store_true")

    p_tr = sub.add_parser("task-restore", help="Restore a retired task from tombstones")
    p_tr.add_argument("--repo", default="")
    p_tr.add_argument("--id", required=True)
    p_tr.add_argument("--disabled", action="store_true")
    p_tr.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    cmd = args.cmd or "doctor"
    repo_root = Path(args.root).resolve() if args.root else Path.cwd().resolve()
    sdir = state_dir_for(repo_root, args.state_dir or None)

    def _emit(payload: dict[str, Any]) -> int:
        if sys.stdout is not None:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if payload.get("ok", True) else 1

    if cmd == "ui":
        gdir_arg = (getattr(args, "global_dir", "") or "").strip() or None
        web_console.serve_console(
            gdir_arg,
            host=args.host,
            port=args.port,
            strict_port=args.strict_port,
            open_browser=not args.no_browser,
            token=args.token,
            as_json=args.json,
        )
        return 0

    if cmd in {"status", "catalog", "pool", "mode", "profile", "provider", "task-route", "repo", "audit"}:
        return _emit(_handle_v2_cli(args, repo_root))

    if cmd == "init":
        return _emit(init_workspace(repo_root=repo_root, state_dir=sdir, operator_tz=args.operator_tz, runner_order=[x.strip() for x in args.order.split(",") if x.strip()]))
    if cmd == "add":
        return _emit(
            add_task(
                task_id=args.id,
                name=args.name,
                cron=args.cron,
                prompt_text=args.prompt,
                prompt_source=args.prompt_file,
                precheck_cmd=args.precheck_cmd,
                timeout_seconds=args.timeout,
                desktop_app=args.desktop_app,
                desktop_probe_cmd=args.desktop_probe_cmd,
                desktop_launch_cmd=args.desktop_launch_cmd,
                desktop_wait_seconds=args.desktop_wait,
                default_profile=args.default_profile,
                escalation_profile=args.escalation_profile,
                verify_cmd=args.verify_cmd,
                exclusive_resource=args.exclusive_resource,
                repo_root=repo_root,
                state_dir=sdir,
            )
        )
    if cmd == "list":
        reg, cfg = _load_registry_and_config(sdir)
        return _emit({"ok": True, "automations": reg.get("automations", []), "retired": reg.get("retired_automations", []), "paused_all": cfg.get("paused_all", False)})
    if cmd in ("enable", "disable"):
        return _emit(set_task_enabled(args.task_id, cmd == "enable", state_dir=sdir))
    if cmd == "retire":
        return _emit(retire_task(args.task_id, reason=args.reason, purge_files=args.purge_files, dry_run=args.dry_run, state_dir=sdir))
    if cmd in ("pause-all", "resume-all"):
        _, cfg = _load_registry_and_config(sdir)
        cfg["paused_all"] = cmd == "pause-all"
        _write_json_atomic(sdir / "config.json", cfg)
        return _emit({"ok": True, "paused_all": cfg["paused_all"]})
    if cmd == "set-order":
        order = [x.strip().lower() for x in args.order_csv.split(",") if x.strip()]
        invalid = [x for x in order if x not in VALID_RUNNERS]
        if not order or invalid:
            return _emit({"ok": False, "error": f"Invalid runner(s): {invalid or args.order_csv}"})
        _, cfg = _load_registry_and_config(sdir)
        cfg["runner_order"] = order
        _write_json_atomic(sdir / "config.json", cfg)
        return _emit({"ok": True, "runner_order": order})
    if cmd == "set-runner-profile":
        _, cfg = _load_registry_and_config(sdir)
        profiles = cfg.get("runner_profiles") or {}
        prof = dict(profiles.get(args.runner, {}))
        if args.runner == "dsh":
            if args.auto_discover in {"true", "false"}:
                prof["auto_discover_providers"] = args.auto_discover == "true"
            if args.model is not None:
                prof["default_model"] = args.model.strip()
            if args.effort:
                ev = args.effort.strip().lower()
                prof["default_effort"] = "" if ev == "none" else ev
        else:
            if args.model is not None:
                prof["model"] = args.model.strip()
            if args.effort:
                ev = args.effort.strip().lower()
                if args.runner == "codex":
                    prof["reasoning_effort"] = ev
                else:
                    prof["effort"] = ev
            if args.mode:
                prof["mode"] = args.mode.strip()
            if args.skip_permissions in {"true", "false"}:
                prof["skip_permissions"] = args.skip_permissions == "true"
            if args.permission_mode:
                prof["permission_mode"] = args.permission_mode.strip()
            if args.allowed_tools:
                prof["allowed_tools"] = args.allowed_tools.strip()
        profiles[args.runner] = prof
        cfg["runner_profiles"] = profiles
        _write_json_atomic(sdir / "config.json", cfg)
        return _emit({"ok": True, "runner": args.runner, "profile": prof})
    if cmd == "dsh-providers":
        cfg_file = sdir / "config.json"
        cfg = _read_json(cfg_file, {}) if cfg_file.is_file() else {}
        dsh_prof = dict((cfg.get("runner_profiles") or {}).get("dsh", {}))
        prof_name = (args.profile or dsh_prof.get("profile") or "headless").strip()
        return _emit(
            {
                "ok": True,
                "profile": prof_name,
                "auto_discover_providers": bool(dsh_prof.get("auto_discover_providers", True)),
                "providers": discover_dsh_providers(profile=prof_name),
                "configured_routes": dsh_prof.get("routes") or [],
                "effective_routes": resolve_dsh_routes(dsh_prof),
            }
        )
    if cmd == "set-dsh-routes":
        try:
            res = configure_dsh_routes(
                sdir,
                routes_spec=args.routes,
                enable_official=args.enable_official,
                disable_official=args.disable_official,
                official_model=args.official_model,
                official_effort=args.official_effort,
                official_priority=args.official_priority,
                auto_discover=args.auto_discover,
                default_model=args.default_model,
                default_effort=args.default_effort,
            )
            return _emit(res)
        except ValueError as exc:
            return _emit({"ok": False, "error": str(exc)})
    if cmd == "reset-health":
        target = (args.runner or "").strip().lower()
        if target and target not in VALID_RUNNERS:
            return _emit({"ok": False, "error": f"Invalid runner: {target}"})
        return _emit({"ok": True, "runner": target or "all", "cleared": reset_runner_health(sdir, runner=target)})
    if cmd == "install":
        return _emit(install_scheduler(repo_root=repo_root, state_dir=sdir, interval_minutes=args.interval, platform=args.platform, dry_run=args.dry_run))
    if cmd == "uninstall":
        return _emit(uninstall_scheduler(repo_root=repo_root, state_dir=sdir, platform=args.platform, dry_run=args.dry_run))
    if cmd == "decommission":
        return _emit(decommission_host(repo_root=repo_root, state_dir=sdir, backup_dest=args.backup_dest, platform=args.platform))
    if cmd == "tick":
        ref = parse_utc_iso(args.now_utc) if args.now_utc else None
        gdir_arg = (getattr(args, "global_dir", "") or "").strip() or None
        return _emit(run_tick(repo_root=repo_root, state_dir=sdir, now_utc=ref, dry_run=args.dry_run, dispatch_async=args.async_mode, global_dir=gdir_arg))
    if cmd == "run":
        gdir_arg = (getattr(args, "global_dir", "") or "").strip() or None
        return _emit(execute_task(task_id=args.id, repo_root=repo_root, state_dir=sdir, slot_key=args.slot_key, force=args.force, dry_run=args.dry_run, runner_override=args.runner, global_dir=gdir_arg))
    if cmd == "doctor":
        rep = build_doctor_report(repo_root=repo_root, state_dir=sdir)
        if getattr(args, "smoke_test", False):
            target_r = (getattr(args, "runner", "") or "").strip().lower()
            if target_r and target_r not in VALID_RUNNERS:
                return _emit({"ok": False, "error": f"Invalid runner: {target_r}"})
            _, cfg_now = _load_registry_and_config(sdir)
            targets = [target_r] if target_r else list(cfg_now.get("runner_order") or DEFAULT_RUNNER_ORDER)
            smoke_res = [smoke_test_runner(rn, repo_root=repo_root, state_dir=sdir, timeout_seconds=args.timeout) for rn in targets]
            rep["smoke_tests"] = smoke_res
            rep["ok"] = all(bool(x.get("ok")) for x in smoke_res)
        return _emit(rep)
    if cmd == "logs":
        rows: list[dict[str, Any]] = []
        if (sdir / "state.db").is_file():
            with _open_db(sdir) as conn:
                if args.id:
                    q = conn.execute("SELECT * FROM slot_leases WHERE task_id = ? ORDER BY started_at_utc DESC LIMIT ?", (args.id, args.limit))
                else:
                    q = conn.execute("SELECT * FROM slot_leases ORDER BY started_at_utc DESC LIMIT ?", (args.limit,))
                rows = [dict(r) for r in q.fetchall()]
        return _emit({"ok": True, "runs": rows})
    if cmd == "resume":
        with _open_db(sdir) as conn:
            if args.run_id:
                row = conn.execute("SELECT * FROM slot_leases WHERE run_id = ?", (args.run_id,)).fetchone()
            else:
                row = conn.execute("SELECT * FROM slot_leases ORDER BY started_at_utc DESC LIMIT 1").fetchone()
        if not row:
            return _emit({"ok": False, "error": "No run records found"})
        return _emit({"ok": True, "run": dict(row), "inbox_path": str(sdir / "inbox" / "REVIEW_INBOX.md")})
    if cmd == "resolve-review":
        reg, _ = _load_registry_and_config(sdir)
        return _emit(resolve_review_item(sdir, args.item_id, operator_tz=reg.get("operator_timezone", "Asia/Shanghai")))
    if cmd == "export-plugin":
        return _emit(export_plugin(Path(args.dest), overwrite=args.overwrite))
    if cmd == "queue-add":
        payload_obj: Any = {}
        if args.payload_file:
            payload_obj = json.loads(Path(args.payload_file).read_text(encoding="utf-8-sig"))
        elif args.payload_json:
            payload_obj = json.loads(args.payload_json)
        return _emit(
            enqueue_priority_item(
                sdir,
                task_id=args.task_id,
                title=args.title,
                payload=payload_obj,
                item_id=args.item_id,
                not_before_utc=args.not_before_utc,
                approved_by=args.approved_by,
            )
        )
    if cmd == "queue-list":
        rows = list_priority_items(
            sdir,
            task_id=args.task_id,
            include_closed=args.include_closed,
            due_only=args.due_only,
        )
        return _emit({"ok": True, "count": len(rows), "items": rows})
    if cmd == "queue-mark":
        return _emit(update_priority_item_status(sdir, args.item_id, status=args.status, note=args.note))
    if cmd == "check-desktop":
        return _emit(
            ensure_desktop_app_ready(
                desktop_app=args.app,
                probe_cmd=args.probe_cmd,
                launch_cmd=args.launch_cmd,
                wait_seconds=args.wait,
                cwd=repo_root,
            )
        )
    if cmd == "once":
        from agent_scheduler_pkg import oneshot_store

        gcfg = config_store.load_global_config(args.global_dir or None, create_if_missing=False)
        repos = gcfg.get("repos") or {}
        if args.repo and args.repo in repos:
            meta = repos[args.repo]
        elif (repo_root / "scripts" / "automations" / "registry.json").is_file():
            meta = {"path": str(repo_root), "adapter": "pengbridge", "state_rel": ".soho-state"}
        else:
            meta = {"path": str(repo_root), "adapter": "standard", "state_rel": ".agent-scheduler"}
        oc = args.once_cmd
        if oc == "list":
            jobs = oneshot_store.list_repo_oneshot_jobs(meta, include_finished=args.all, reap_dead=True)
            return _emit({"ok": True, "count": len(jobs), "jobs": jobs})
        if oc == "cancel":
            return _emit(oneshot_store.cancel_repo_oneshot_job(meta, args.id))
        if oc == "run":
            return _emit(oneshot_store.dispatch_repo_oneshot_now(meta, args.id))
        if oc == "logs":
            return _emit(oneshot_store.read_repo_oneshot_log_tail(meta, args.id, lines=args.lines))
        if oc == "prune":
            return _emit(oneshot_store.prune_repo_oneshot_jobs(meta))
        if oc == "add":
            if args.disable_task:
                kind, payload = "disable_task", {"task_id": args.disable_task}
            elif args.script:
                kind, payload = "python_script", {"script": args.script, "args": list(args.script_args or [])}
            elif args.prompt_file:
                kind, payload = "agent_task", {"prompt_file": args.prompt_file, "runner": args.runner}
            else:
                return _emit({"ok": False, "error": "Specify --disable-task, --script, or --prompt-file"})
            tmode = "now" if args.run_now else ("in" if args.run_in else "at")
            try:
                res = oneshot_store.add_repo_oneshot_job(
                    meta,
                    job_id=args.id,
                    title=args.title or args.id,
                    kind=kind,
                    payload=payload,
                    trigger_mode=tmode,
                    run_at=args.run_at,
                    run_in=args.run_in,
                    overwrite=args.overwrite,
                )
                return _emit(res)
            except ValueError as exc:
                return _emit({"ok": False, "error": str(exc)})
    if cmd == "task-restore":
        from agent_scheduler_pkg import repo_adapter

        gcfg = config_store.load_global_config(args.global_dir or None, create_if_missing=False)
        repos = gcfg.get("repos") or {}
        if args.repo and args.repo in repos:
            meta = repos[args.repo]
        elif (repo_root / "scripts" / "automations" / "registry.json").is_file():
            meta = {"path": str(repo_root), "adapter": "pengbridge", "state_rel": ".soho-state"}
        else:
            meta = {"path": str(repo_root), "adapter": "standard", "state_rel": ".agent-scheduler"}
        return _emit(repo_adapter.restore_repo_task(meta, args.id, enable=not args.disabled))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Strict YAML configuration loader, validator, and atomic saver.

Two single sources of truth (zero implicit migrations or silent write-backs):
  1. Machine config: ~/.agent-scheduler/config.yaml
  2. Repo config:    <repo>/.agent-scheduler/scheduler.yaml
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

SUPPORTED_AGENTS: tuple[str, ...] = ("agy", "claude", "codex", "dsh")
VALID_WORKSPACES: tuple[str, ...] = ("repo", "isolated", "worktree")
VALID_STEP_KINDS: tuple[str, ...] = ("shell", "agent", "parallel", "review")
SCHEMA_VERSION = 1


class ConfigError(ValueError):
    """Raised when a YAML configuration violates schema rules."""


class ConfigConflictError(RuntimeError):
    """Raised when a file on disk was modified concurrently before save."""


def resolve_home_dir(home_dir: str | Path | None = None) -> Path:
    if home_dir is not None and str(home_dir).strip():
        return Path(home_dir).expanduser().resolve()
    env_val = (os.environ.get("AGENT_SCHEDULER_HOME") or "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    return (Path.home() / ".agent-scheduler").resolve()


def machine_config_path(home_dir: str | Path | None = None) -> Path:
    return resolve_home_dir(home_dir) / "config.yaml"


def repo_config_path(repo_root: str | Path) -> Path:
    return Path(repo_root).expanduser().resolve() / ".agent-scheduler" / "scheduler.yaml"


def default_machine_config() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "runtime": {
            "concurrency_wait_seconds": 120,
            "default_timeout_seconds": 900,
            "idle_timeout_seconds": 240,
            "loop_repeat_threshold": 4,
            "loop_error_threshold": 6,
            "run_retention_days": 14,
            "db_retention_days": 90,
            "reserved_realtime_slots": 1,
            "ui_host": "127.0.0.1",
            "ui_port": 8787,
        },
        "agents": {
            "agy": {"enabled": True, "binary": "", "max_concurrency": 4},
            "claude": {"enabled": True, "binary": "", "max_concurrency": 4},
            "codex": {"enabled": True, "binary": "", "max_concurrency": 4},
            "dsh": {"enabled": True, "binary": "", "profile": "headless", "max_concurrency": 8},
        },
        "model_aliases": {},
        "repos": {},
    }


def default_repo_config(project_id: str, project_name: str = "", timezone: str = "UTC") -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "project": {
            "id": project_id,
            "name": project_name or project_id,
            "timezone": timezone,
        },
        "defaults": {
            "workspace": "repo",
            "on_failure_cmd": "",
            "consecutive_failures_alert": 3,
            "first_attempt_budget_ratio": 0.65,
        },
        "tiers": {
            "default": {
                "name": "Default Tier",
                "description": "Configure ordered (agent, model, effort) steps from available models.",
                "prompt_hint": "",
                "steps": [],
            }
        },
        "tasks": [],
    }


def _read_yaml_file(path: Path) -> tuple[dict[str, Any], float]:
    if not path.is_file():
        raise FileNotFoundError(f"Config file not found: {path}")
    mtime = path.stat().st_mtime
    raw = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top-level YAML document must be a mapping")
    return raw, mtime


def _write_yaml_atomic(path: Path, data: dict[str, Any], expected_mtime: float | None = None) -> float:
    path.parent.mkdir(parents=True, exist_ok=True)
    if expected_mtime is not None and path.is_file():
        current = path.stat().st_mtime
        if abs(current - expected_mtime) > 1e-4:
            raise ConfigConflictError(
                f"Concurrent modification detected on {path} (expected mtime={expected_mtime}, current={current})"
            )
    text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=120)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path.stat().st_mtime


def _require_mapping(obj: Any, ctx: str) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise ConfigError(f"{ctx}: must be a mapping")
    return obj


def _require_pos_int(val: Any, ctx: str, *, allow_zero: bool = False) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"{ctx}: must be an integer")
    if val < (0 if allow_zero else 1):
        raise ConfigError(f"{ctx}: must be >= {0 if allow_zero else 1}")
    return val


def validate_machine_config(data: dict[str, Any]) -> dict[str, Any]:
    cfg = _require_mapping(data, "config.yaml")
    if cfg.get("schema_version") != SCHEMA_VERSION:
        raise ConfigError(f"config.yaml.schema_version must be {SCHEMA_VERSION}")

    rt = _require_mapping(cfg.get("runtime", {}), "config.yaml.runtime")
    _require_pos_int(rt.get("concurrency_wait_seconds", 120), "runtime.concurrency_wait_seconds", allow_zero=True)
    _require_pos_int(rt.get("default_timeout_seconds", 900), "runtime.default_timeout_seconds")
    _require_pos_int(rt.get("idle_timeout_seconds", 240), "runtime.idle_timeout_seconds", allow_zero=True)
    _require_pos_int(rt.get("loop_repeat_threshold", 4), "runtime.loop_repeat_threshold", allow_zero=True)
    _require_pos_int(rt.get("loop_error_threshold", 6), "runtime.loop_error_threshold", allow_zero=True)
    _require_pos_int(rt.get("run_retention_days", 14), "runtime.run_retention_days")
    _require_pos_int(rt.get("db_retention_days", 90), "runtime.db_retention_days")
    _require_pos_int(rt.get("reserved_realtime_slots", 1), "runtime.reserved_realtime_slots", allow_zero=True)
    _require_pos_int(rt.get("ui_port", 8787), "runtime.ui_port")

    agents = _require_mapping(cfg.get("agents"), "config.yaml.agents")
    for name, acfg in agents.items():
        if name not in SUPPORTED_AGENTS:
            raise ConfigError(f"config.yaml.agents.{name}: unsupported agent (expected one of {SUPPORTED_AGENTS})")
        m = _require_mapping(acfg, f"agents.{name}")
        _require_pos_int(m.get("max_concurrency", 1), f"agents.{name}.max_concurrency")

    aliases = cfg.get("model_aliases", {})
    if not isinstance(aliases, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in aliases.items()):
        raise ConfigError("config.yaml.model_aliases must be a string-to-string mapping")

    repos = _require_mapping(cfg.get("repos", {}), "config.yaml.repos")
    for rid, rmeta in repos.items():
        rm = _require_mapping(rmeta, f"repos.{rid}")
        if not str(rm.get("path") or "").strip():
            raise ConfigError(f"repos.{rid}.path is required")
    return cfg


def validate_repo_config(data: dict[str, Any]) -> dict[str, Any]:
    cfg = _require_mapping(data, "scheduler.yaml")
    if cfg.get("schema_version") != SCHEMA_VERSION:
        raise ConfigError(f"scheduler.yaml.schema_version must be {SCHEMA_VERSION}")

    proj = _require_mapping(cfg.get("project"), "scheduler.yaml.project")
    if not str(proj.get("id") or "").strip():
        raise ConfigError("scheduler.yaml.project.id is required")

    defaults = _require_mapping(cfg.get("defaults", {}), "scheduler.yaml.defaults")
    ws_def = str(defaults.get("workspace") or "repo")
    if ws_def not in VALID_WORKSPACES:
        raise ConfigError(f"defaults.workspace must be one of {VALID_WORKSPACES}")
    if "first_attempt_budget_ratio" in defaults:
        ratio = defaults["first_attempt_budget_ratio"]
        if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not (0.2 <= float(ratio) <= 1.0):
            raise ConfigError("defaults.first_attempt_budget_ratio must be a number in [0.2, 1.0]")

    tiers = _require_mapping(cfg.get("tiers"), "scheduler.yaml.tiers")
    for tid, tcfg in tiers.items():
        tm = _require_mapping(tcfg, f"tiers.{tid}")
        steps = tm.get("steps")
        if not isinstance(steps, list):
            raise ConfigError(f"tiers.{tid}.steps must be a list")
        for idx, st in enumerate(steps):
            sm = _require_mapping(st, f"tiers.{tid}.steps[{idx}]")
            ag = str(sm.get("agent") or "").strip()
            if ag not in SUPPORTED_AGENTS:
                raise ConfigError(f"tiers.{tid}.steps[{idx}].agent must be one of {SUPPORTED_AGENTS}")
            if not str(sm.get("model") or "").strip():
                raise ConfigError(f"tiers.{tid}.steps[{idx}].model is required")
            if "timeout_seconds" in sm and sm["timeout_seconds"] not in (None, "", 0):
                _require_pos_int(sm["timeout_seconds"], f"tiers.{tid}.steps[{idx}].timeout_seconds")

    if "cost_policy" in cfg and cfg["cost_policy"] is not None:
        cp = _require_mapping(cfg["cost_policy"], "scheduler.yaml.cost_policy")
        if "pools" in cp and cp["pools"] is not None:
            _require_mapping(cp["pools"], "cost_policy.pools")
        if "elite" in cp and cp["elite"] is not None:
            _require_mapping(cp["elite"], "cost_policy.elite")

    tasks = cfg.get("tasks", [])
    if not isinstance(tasks, list):
        raise ConfigError("scheduler.yaml.tasks must be a list")
    seen_ids: set[str] = set()
    for idx, task in enumerate(tasks):
        tm = _require_mapping(task, f"tasks[{idx}]")
        tid = str(tm.get("id") or "").strip()
        if not tid:
            raise ConfigError(f"tasks[{idx}].id is required")
        if tid in seen_ids:
            raise ConfigError(f"Duplicate task id: {tid}")
        seen_ids.add(tid)
        tier_ref = str(tm.get("tier") or "").strip()
        if tier_ref and tier_ref not in tiers:
            raise ConfigError(f"tasks.{tid}.tier '{tier_ref}' is not defined in tiers")
        esc_ref = str(tm.get("escalate_tier") or "").strip()
        if esc_ref and esc_ref not in tiers:
            raise ConfigError(f"tasks.{tid}.escalate_tier '{esc_ref}' is not defined in tiers")
        ws = str(tm.get("workspace") or ws_def)
        if ws not in VALID_WORKSPACES:
            raise ConfigError(f"tasks.{tid}.workspace must be one of {VALID_WORKSPACES}")
        on_int = str(tm.get("on_interrupt") or "abort").strip().lower()
        if on_int not in ("abort", "retry"):
            raise ConfigError(f"tasks.{tid}.on_interrupt must be 'abort' or 'retry'")
        if "misfire_grace_minutes" in tm:
            _require_pos_int(tm["misfire_grace_minutes"], f"tasks.{tid}.misfire_grace_minutes")
        tsteps = tm.get("steps")
        if not isinstance(tsteps, list) or not tsteps:
            raise ConfigError(f"tasks.{tid}.steps must be a non-empty list")
        for sidx, st in enumerate(tsteps):
            sm = _require_mapping(st, f"tasks.{tid}.steps[{sidx}]")
            kind = str(sm.get("kind") or "").strip()
            if kind not in VALID_STEP_KINDS:
                raise ConfigError(f"tasks.{tid}.steps[{sidx}].kind must be one of {VALID_STEP_KINDS}")
            if kind == "shell" and not str(sm.get("cmd") or "").strip():
                raise ConfigError(f"tasks.{tid}.steps[{sidx}].cmd is required for shell step")
            if kind in ("agent", "parallel", "review") and not (
                str(sm.get("prompt_file") or "").strip() or str(sm.get("prompt") or "").strip()
            ):
                raise ConfigError(f"tasks.{tid}.steps[{sidx}] requires prompt_file or prompt")
    return cfg


@dataclass(frozen=True)
class LoadedConfig:
    path: Path
    data: dict[str, Any]
    mtime: float


def load_machine_config(home_dir: str | Path | None = None) -> LoadedConfig:
    path = machine_config_path(home_dir)
    data, mtime = _read_yaml_file(path)
    return LoadedConfig(path=path, data=validate_machine_config(data), mtime=mtime)


def save_machine_config(
    data: dict[str, Any],
    home_dir: str | Path | None = None,
    *,
    expected_mtime: float | None = None,
) -> LoadedConfig:
    validated = validate_machine_config(data)
    path = machine_config_path(home_dir)
    new_mtime = _write_yaml_atomic(path, validated, expected_mtime=expected_mtime)
    return LoadedConfig(path=path, data=validated, mtime=new_mtime)


def load_repo_config(repo_root: str | Path) -> LoadedConfig:
    path = repo_config_path(repo_root)
    data, mtime = _read_yaml_file(path)
    return LoadedConfig(path=path, data=validate_repo_config(data), mtime=mtime)


def save_repo_config(
    repo_root: str | Path,
    data: dict[str, Any],
    *,
    expected_mtime: float | None = None,
) -> LoadedConfig:
    validated = validate_repo_config(data)
    path = repo_config_path(repo_root)
    new_mtime = _write_yaml_atomic(path, validated, expected_mtime=expected_mtime)
    return LoadedConfig(path=path, data=validated, mtime=new_mtime)


def resolve_model_alias(machine_cfg: dict[str, Any], model: str) -> str:
    aliases = machine_cfg.get("model_aliases") or {}
    return str(aliases.get(model, model))

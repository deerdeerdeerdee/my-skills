"""Three-layer configuration store, validation, atomic persistence, snapshots, and profile routing."""
from __future__ import annotations

from contextlib import contextmanager
import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Iterator
import uuid

GLOBAL_SCHEMA_VERSION = 2
DEFAULT_GLOBAL_DIRNAME = ".agent-scheduler"
VALID_MODES = ("single_primary", "canary_split", "full_tiered_split")
VALID_AGENTS = ("agy", "dsh", "codex", "claude")
VALID_ADAPTERS = ("standard", "pengbridge")
MAX_SNAPSHOTS = 30
_AGY_EFFORT_SUFFIX_RE = re.compile(r"-(?:low|medium|high|xhigh)$", re.IGNORECASE)


def normalize_agy_model_name(model: str, effort: str = "") -> str:
    """Strip trailing intensity suffixes from agy model IDs when an explicit effort flag is provided."""
    clean = (model or "").strip()
    if not clean:
        return ""
    if (effort or "").strip():
        clean = _AGY_EFFORT_SUFFIX_RE.sub("", clean)
    return clean


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def ensure_utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def to_utc_iso(value: dt.datetime | None = None) -> str:
    return ensure_utc(value or utc_now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso(raw: str) -> dt.datetime:
    text = (raw or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return ensure_utc(dt.datetime.fromisoformat(text))


def resolve_global_dir(global_dir: str | Path | None = None) -> Path:
    if global_dir is not None and str(global_dir).strip():
        return Path(global_dir).expanduser().resolve()
    env_home = (os.environ.get("AGENT_SCHEDULER_HOME") or "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / DEFAULT_GLOBAL_DIRNAME).resolve()


@contextmanager
def file_lock(lock_path: Path, timeout_seconds: float = 10.0) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.1, float(timeout_seconds))
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.close(fd)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for lock: {lock_path}")
            time.sleep(0.03)
    try:
        yield
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return copy.deepcopy(default)
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return copy.deepcopy(default)


def _health_db_path(gdir: Path) -> Path:
    return gdir / "provider-health.db"


@contextmanager
def open_health_db(global_dir: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    gdir = resolve_global_dir(global_dir)
    gdir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(_health_db_path(gdir)), timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS provider_health (
                provider_key TEXT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'healthy',
                cooldown_until_utc TEXT NOT NULL DEFAULT '',
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                last_error_kind TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                total_calls INTEGER NOT NULL DEFAULT 0,
                total_failures INTEGER NOT NULL DEFAULT 0,
                updated_at_utc TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS task_circuit_breakers (
                repo_slug TEXT NOT NULL,
                task_id TEXT NOT NULL,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                circuit_broken INTEGER NOT NULL DEFAULT 0,
                tripped_at_utc TEXT NOT NULL DEFAULT '',
                tripped_from_profile TEXT NOT NULL DEFAULT '',
                last_reason TEXT NOT NULL DEFAULT '',
                updated_at_utc TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (repo_slug, task_id)
            );
            CREATE TABLE IF NOT EXISTS config_audit (
                audit_id TEXT PRIMARY KEY,
                created_at_utc TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                snapshot_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS audit_runs (
                audit_run_id TEXT PRIMARY KEY,
                repo_slug TEXT NOT NULL,
                task_id TEXT NOT NULL,
                slot_key TEXT NOT NULL DEFAULT '',
                routing_reason TEXT NOT NULL DEFAULT '',
                profile_used TEXT NOT NULL DEFAULT '',
                agent_used TEXT NOT NULL DEFAULT '',
                provider_used TEXT NOT NULL DEFAULT '',
                model_used TEXT NOT NULL DEFAULT '',
                effort_used TEXT NOT NULL DEFAULT '',
                elapsed_sec REAL NOT NULL DEFAULT 0.0,
                l1_passed INTEGER NOT NULL DEFAULT 1,
                l1_score INTEGER NOT NULL DEFAULT 100,
                l1_hard_fails_json TEXT NOT NULL DEFAULT '[]',
                l1_anomaly_flags_json TEXT NOT NULL DEFAULT '[]',
                retried_same_profile INTEGER NOT NULL DEFAULT 0,
                escalated INTEGER NOT NULL DEFAULT 0,
                escalation_profile TEXT NOT NULL DEFAULT '',
                l2_invoked INTEGER NOT NULL DEFAULT 0,
                l2_verdict TEXT NOT NULL DEFAULT '',
                l2_reason TEXT NOT NULL DEFAULT '',
                final_status TEXT NOT NULL DEFAULT 'succeeded',
                summary TEXT NOT NULL DEFAULT '',
                created_at_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS l3_spot_audits (
                spot_id TEXT PRIMARY KEY,
                audit_run_id TEXT NOT NULL,
                repo_slug TEXT NOT NULL,
                task_id TEXT NOT NULL,
                profile_used TEXT NOT NULL DEFAULT '',
                reviewer_profile TEXT NOT NULL DEFAULT '',
                score INTEGER NOT NULL DEFAULT 0,
                notes TEXT NOT NULL DEFAULT '',
                created_at_utc TEXT NOT NULL
            );
            """
        )
        conn.commit()
        yield conn
    finally:
        conn.close()


def default_global_config() -> dict[str, Any]:
    return {
        "schema_version": GLOBAL_SCHEMA_VERSION,
        "mode": "single_primary",
        "single_primary_profile": "all-agy",
        "default_escalation_profile": "escalation-pro",
        "cooldown_minutes_rate_limit": 30,
        "cooldown_minutes_error": 15,
        "auto_circuit_break_after": 2,
        "provider_pools": {
            "dsh_default": {
                "auto_discover": True,
                "routes": [
                    {"provider": "xcodexs02x", "enabled": True, "max_concurrency": 2, "priority": 1},
                    {"provider": "qimux03x", "enabled": True, "max_concurrency": 2, "priority": 2},
                    {"provider": "codekey", "enabled": True, "max_concurrency": 2, "priority": 3},
                    {
                        "provider": "codekey-copy",
                        "enabled": False,
                        "max_concurrency": 2,
                        "priority": 4,
                        "disabled_reason": "403_balance",
                    },
                    {"provider": "deepseek-official", "enabled": False, "max_concurrency": 2, "priority": 99},
                ],
            }
        },
        "profiles": {
            "all-agy": {
                "description": "Primary Antigravity profile with low-cost failover tail.",
                "targets": [
                    {
                        "id": "agy-primary",
                        "agent": "agy",
                        "provider": "native",
                        "model": "gemini-4-neon",
                        "effort": "high",
                        "enabled": True,
                        "mode": "accept-edits",
                        "skip_permissions": True,
                    },
                    {
                        "id": "dsh-backup",
                        "agent": "dsh",
                        "provider_pool": "dsh_default",
                        "model": "deepseek-v4.1-flash",
                        "effort": "high",
                        "enabled": True,
                    },
                    {
                        "id": "claude-backup",
                        "agent": "claude",
                        "provider": "cc-switch",
                        "model": "opus",
                        "effort": "max",
                        "enabled": True,
                        "permission_mode": "bypassPermissions",
                    },
                ],
            },
            "deep-work": {
                "description": "Low-cost thorough web research, qualification, and background drafting.",
                "targets": [
                    {
                        "id": "dsh-primary",
                        "agent": "dsh",
                        "provider_pool": "dsh_default",
                        "model": "deepseek-v4.1-flash",
                        "effort": "high",
                        "enabled": True,
                    },
                    {
                        "id": "agy-fallback",
                        "agent": "agy",
                        "provider": "native",
                        "model": "gemini-4-neon",
                        "effort": "high",
                        "enabled": True,
                        "mode": "accept-edits",
                        "skip_permissions": True,
                    },
                    {
                        "id": "claude-fallback",
                        "agent": "claude",
                        "provider": "cc-switch",
                        "model": "opus",
                        "effort": "max",
                        "enabled": True,
                        "permission_mode": "bypassPermissions",
                    },
                ],
            },
            "browser-pro": {
                "description": "Complex browser DOM interaction and authenticated channel writes.",
                "targets": [
                    {
                        "id": "agy-browser",
                        "agent": "agy",
                        "provider": "native",
                        "model": "gemini-4-neon",
                        "effort": "high",
                        "enabled": True,
                        "mode": "accept-edits",
                        "skip_permissions": True,
                    },
                    {
                        "id": "dsh-fallback",
                        "agent": "dsh",
                        "provider_pool": "dsh_default",
                        "model": "deepseek-v4.1-flash",
                        "effort": "high",
                        "enabled": True,
                    },
                ],
            },
            "fast-copy": {
                "description": "Fast bilingual/English drafting backed by dsh and agy.",
                "targets": [
                    {
                        "id": "claude-fast",
                        "agent": "claude",
                        "provider": "cc-switch",
                        "model": "opus",
                        "effort": "max",
                        "enabled": True,
                        "permission_mode": "bypassPermissions",
                    },
                    {
                        "id": "dsh-fallback",
                        "agent": "dsh",
                        "provider_pool": "dsh_default",
                        "model": "deepseek-v4.1-flash",
                        "effort": "high",
                        "enabled": True,
                    },
                    {
                        "id": "agy-fallback",
                        "agent": "agy",
                        "provider": "native",
                        "model": "gemini-4-neon",
                        "effort": "high",
                        "enabled": True,
                        "mode": "accept-edits",
                        "skip_permissions": True,
                    },
                ],
            },
            "escalation-pro": {
                "description": "High-capability profile for L1 retries, L2 audits, and circuit-breaker fallback.",
                "targets": [
                    {
                        "id": "agy-esc",
                        "agent": "agy",
                        "provider": "native",
                        "model": "gemini-4-neon",
                        "effort": "high",
                        "enabled": True,
                        "mode": "accept-edits",
                        "skip_permissions": True,
                    },
                    {
                        "id": "claude-esc",
                        "agent": "claude",
                        "provider": "cc-switch",
                        "model": "opus",
                        "effort": "max",
                        "enabled": True,
                        "permission_mode": "bypassPermissions",
                    },
                    {
                        "id": "dsh-esc",
                        "agent": "dsh",
                        "provider_pool": "dsh_default",
                        "model": "deepseek-v4.1-flash",
                        "effort": "high",
                        "enabled": True,
                    },
                ],
            },
            "codex-lab": {
                "description": "Experimental Codex profile (disabled by default until lean headless MCP config is active).",
                "targets": [
                    {
                        "id": "codex-manual",
                        "agent": "codex",
                        "provider": "cc-switch",
                        "model": "gpt-6.1-sol",
                        "effort": "high",
                        "enabled": False,
                        "approve_for_me": True,
                    },
                    {
                        "id": "agy-fallback",
                        "agent": "agy",
                        "provider": "native",
                        "model": "gemini-4-neon",
                        "effort": "high",
                        "enabled": True,
                        "mode": "accept-edits",
                        "skip_permissions": True,
                    },
                ],
            },
        },
        "repos": {},
        "canary_tasks": {},
        "task_routes": {},
    }


def _merge_with_defaults(raw: Any) -> dict[str, Any]:
    merged = default_global_config()
    if not isinstance(raw, dict):
        return merged
    for key, val in raw.items():
        if key == "profiles" and isinstance(val, dict):
            # Merge missing default profiles only if user omitted all; preserve user customizations inside existing profiles.
            profs = copy.deepcopy(val)
            for pname, pval in merged["profiles"].items():
                if pname not in profs:
                    profs[pname] = copy.deepcopy(pval)
            merged["profiles"] = profs
        elif key == "provider_pools" and isinstance(val, dict):
            pools = copy.deepcopy(val)
            for kpool, vpool in merged["provider_pools"].items():
                if kpool not in pools:
                    pools[kpool] = copy.deepcopy(vpool)
            merged["provider_pools"] = pools
        else:
            merged[key] = copy.deepcopy(val)
    merged["schema_version"] = GLOBAL_SCHEMA_VERSION
    return merged


def validate_global_config(cfg: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not isinstance(cfg, dict):
        return ["global config must be a JSON object"]

    mode = str(cfg.get("mode") or "")
    if mode not in VALID_MODES:
        errors.append(f"invalid mode {mode!r}; expected one of {VALID_MODES}")

    profiles = cfg.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        errors.append("profiles must be a non-empty object")
        return errors

    prim = str(cfg.get("single_primary_profile") or "")
    if prim not in profiles:
        errors.append(f"single_primary_profile {prim!r} missing from profiles")

    esc = str(cfg.get("default_escalation_profile") or "")
    if esc not in profiles:
        errors.append(f"default_escalation_profile {esc!r} missing from profiles")

    pools = cfg.get("provider_pools")
    if not isinstance(pools, dict):
        errors.append("provider_pools must be an object")
        pools = {}

    for pname, pdata in profiles.items():
        if not isinstance(pdata, dict):
            errors.append(f"profile {pname!r} must be an object")
            continue
        targets = pdata.get("targets")
        if not isinstance(targets, list) or not targets:
            errors.append(f"profile {pname!r} targets must be a non-empty list")
            continue
        seen_ids: set[str] = set()
        for idx, tgt in enumerate(targets):
            if not isinstance(tgt, dict):
                errors.append(f"profile {pname!r} target[{idx}] must be an object")
                continue
            tid = str(tgt.get("id") or f"{tgt.get('agent', 'target')}-{idx}")
            if tid in seen_ids:
                errors.append(f"profile {pname!r} duplicate target id {tid!r}")
            seen_ids.add(tid)
            agent = str(tgt.get("agent") or "").strip().lower()
            if agent not in VALID_AGENTS:
                errors.append(f"profile {pname!r} target {tid!r} has invalid agent {agent!r}")
            pool_name = str(tgt.get("provider_pool") or "").strip()
            if pool_name and pool_name not in pools:
                errors.append(f"profile {pname!r} target {tid!r} references missing provider_pool {pool_name!r}")

    for pool_name, pool_cfg in pools.items():
        if not isinstance(pool_cfg, dict):
            errors.append(f"provider_pool {pool_name!r} must be an object")
            continue
        routes = pool_cfg.get("routes")
        if not isinstance(routes, list):
            errors.append(f"provider_pool {pool_name!r}.routes must be a list")
            continue
        for idx, rt in enumerate(routes):
            if not isinstance(rt, dict) or not str(rt.get("provider") or "").strip():
                errors.append(f"provider_pool {pool_name!r} route[{idx}] missing provider")
                continue
            try:
                mc = int(rt.get("max_concurrency", 2))
            except (TypeError, ValueError):
                mc = 0
            if mc < 1:
                errors.append(f"provider_pool {pool_name!r} route {rt['provider']!r} max_concurrency must be >= 1")

    task_routes = cfg.get("task_routes")
    if isinstance(task_routes, dict):
        for slug, by_task in task_routes.items():
            if not isinstance(by_task, dict):
                errors.append(f"task_routes[{slug!r}] must be an object")
                continue
            for tid, rcfg in by_task.items():
                if not isinstance(rcfg, dict):
                    errors.append(f"task_routes[{slug!r}][{tid!r}] must be an object")
                    continue
                p_ref = str(rcfg.get("profile") or "").strip()
                if p_ref and p_ref not in profiles:
                    errors.append(f"task_routes[{slug!r}][{tid!r}] unknown profile {p_ref!r}")
                e_ref = str(rcfg.get("escalation_profile") or "").strip()
                if e_ref and e_ref not in profiles:
                    errors.append(f"task_routes[{slug!r}][{tid!r}] unknown escalation_profile {e_ref!r}")

    repos = cfg.get("repos")
    if isinstance(repos, dict):
        for slug, rmeta in repos.items():
            if not isinstance(rmeta, dict) or not str(rmeta.get("path") or "").strip():
                errors.append(f"repos[{slug!r}] missing path")
                continue
            adapter = str(rmeta.get("adapter") or "standard")
            if adapter not in VALID_ADAPTERS:
                errors.append(f"repos[{slug!r}] invalid adapter {adapter!r}")

    return errors


def load_global_config(
    global_dir: str | Path | None = None,
    *,
    create_if_missing: bool = False,
) -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    cfg_path = gdir / "global.json"
    if not cfg_path.is_file():
        cfg = default_global_config()
        if create_if_missing:
            save_global_config(gdir, cfg, actor="system", reason="init_default", create_snapshot=False)
        return cfg
    raw = read_json(cfg_path, {})
    return _merge_with_defaults(raw)


def _record_config_audit(
    global_dir: Path,
    *,
    actor: str,
    action: str,
    reason: str,
    snapshot_id: str,
) -> None:
    try:
        with open_health_db(global_dir) as conn:
            conn.execute(
                """
                INSERT INTO config_audit (audit_id, created_at_utc, actor, action, reason, snapshot_id)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    f"cfg-{uuid.uuid4().hex[:10]}",
                    to_utc_iso(),
                    actor or "cli",
                    action or "save",
                    reason or "",
                    snapshot_id or "",
                ),
            )
            conn.commit()
    except sqlite3.Error:
        pass


def save_global_config(
    global_dir: str | Path | None,
    cfg: dict[str, Any],
    *,
    actor: str = "cli",
    reason: str = "update",
    create_snapshot: bool = True,
) -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    normalized = _merge_with_defaults(cfg)
    errors = validate_global_config(normalized)
    if errors:
        raise ValueError("Invalid global config: " + "; ".join(errors))

    cfg_path = gdir / "global.json"
    snap_dir = gdir / "snapshots"
    snap_id = ""
    with file_lock(gdir / "global.json.lock"):
        if create_snapshot and cfg_path.is_file():
            old_cfg = read_json(cfg_path, {})
            if old_cfg:
                snap_id = f"{utc_now().strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
                snap_payload = {
                    "snapshot_id": snap_id,
                    "created_at_utc": to_utc_iso(),
                    "actor": actor or "cli",
                    "reason": reason or "update",
                    "config": old_cfg,
                }
                write_json_atomic(snap_dir / f"{snap_id}.json", snap_payload)
                existing_snaps = sorted(snap_dir.glob("*.json"))
                for stale in existing_snaps[:-MAX_SNAPSHOTS]:
                    try:
                        stale.unlink()
                    except OSError:
                        pass
        write_json_atomic(cfg_path, normalized)
    _record_config_audit(gdir, actor=actor, action=reason or "save", reason=reason, snapshot_id=snap_id)
    return {"ok": True, "global_dir": str(gdir), "config_path": str(cfg_path), "snapshot_id": snap_id}


def list_config_snapshots(global_dir: str | Path | None = None) -> list[dict[str, Any]]:
    gdir = resolve_global_dir(global_dir)
    snap_dir = gdir / "snapshots"
    if not snap_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(snap_dir.glob("*.json"), reverse=True):
        raw = read_json(path, {})
        if isinstance(raw, dict) and raw.get("config"):
            items.append(
                {
                    "snapshot_id": str(raw.get("snapshot_id") or path.stem),
                    "created_at_utc": str(raw.get("created_at_utc") or ""),
                    "actor": str(raw.get("actor") or ""),
                    "reason": str(raw.get("reason") or ""),
                    "path": str(path),
                }
            )
    return items


def rollback_global_config(
    global_dir: str | Path | None = None,
    snapshot_id: str = "",
    *,
    actor: str = "cli",
) -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    snaps = list_config_snapshots(gdir)
    if not snaps:
        return {"ok": False, "error": "No snapshots available to rollback"}
    chosen = snaps[0] if not snapshot_id else next((s for s in snaps if s["snapshot_id"] == snapshot_id), None)
    if not chosen:
        return {"ok": False, "error": f"Unknown snapshot_id: {snapshot_id}"}
    raw = read_json(Path(chosen["path"]), {})
    restored_cfg = raw.get("config")
    if not isinstance(restored_cfg, dict):
        return {"ok": False, "error": f"Corrupt snapshot: {chosen['snapshot_id']}"}
    save_res = save_global_config(
        gdir,
        restored_cfg,
        actor=actor,
        reason=f"rollback:{chosen['snapshot_id']}",
        create_snapshot=True,
    )
    return {
        "ok": True,
        "rolled_back_to": chosen["snapshot_id"],
        "backup_before_rollback": save_res["snapshot_id"],
        "config_path": save_res["config_path"],
    }


def make_repo_slug(repo_path: str | Path, explicit_slug: str = "") -> str:
    if (explicit_slug or "").strip():
        clean = re.sub(r"[^a-zA-Z0-9_-]+", "-", explicit_slug.strip()).strip("-").lower()
        return clean or "repo"
    resolved = Path(repo_path).expanduser().resolve()
    base = re.sub(r"[^a-zA-Z0-9_-]+", "-", resolved.name).strip("-").lower() or "repo"
    return base


def register_repo(
    global_dir: str | Path | None,
    repo_path: str | Path,
    *,
    slug: str = "",
    adapter: str = "standard",
    state_rel: str = "",
    actor: str = "cli",
) -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    resolved = Path(repo_path).expanduser().resolve()
    adp = (adapter or "standard").strip().lower()
    if adp not in VALID_ADAPTERS:
        raise ValueError(f"Unsupported adapter: {adapter}")
    rslug = make_repo_slug(resolved, slug)
    cfg = load_global_config(gdir, create_if_missing=True)
    repos = cfg.setdefault("repos", {})
    existing = repos.get(rslug)
    if existing and Path(existing["path"]).resolve() != resolved and not (slug or "").strip():
        digest = hashlib.sha1(str(resolved).encode("utf-8")).hexdigest()[:6]
        rslug = f"{rslug}-{digest}"
    default_rel = ".soho-state" if adp == "pengbridge" else ".agent-scheduler"
    repos[rslug] = {
        "slug": rslug,
        "path": str(resolved),
        "adapter": adp,
        "state_rel": (state_rel or default_rel).strip(),
        "registered_at_utc": to_utc_iso(),
    }
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"register_repo:{rslug}")
    return {"ok": True, "slug": rslug, "repo": repos[rslug], "snapshot_id": save_res["snapshot_id"]}


def unregister_repo(global_dir: str | Path | None, slug: str, *, actor: str = "cli") -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    repos = cfg.get("repos") or {}
    if slug not in repos:
        return {"ok": False, "error": f"Unknown repo slug: {slug}"}
    removed = repos.pop(slug)
    (cfg.get("canary_tasks") or {}).pop(slug, None)
    (cfg.get("task_routes") or {}).pop(slug, None)
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"unregister_repo:{slug}")
    return {"ok": True, "removed": removed, "snapshot_id": save_res["snapshot_id"]}


def set_global_mode(
    global_dir: str | Path | None,
    mode: str,
    *,
    primary_profile: str = "",
    actor: str = "cli",
) -> dict[str, Any]:
    m = (mode or "").strip()
    if m not in VALID_MODES:
        raise ValueError(f"Invalid mode {mode!r}; valid={VALID_MODES}")
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    cfg["mode"] = m
    if (primary_profile or "").strip():
        cfg["single_primary_profile"] = primary_profile.strip()
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"set_mode:{m}")
    return {
        "ok": True,
        "mode": cfg["mode"],
        "single_primary_profile": cfg["single_primary_profile"],
        "snapshot_id": save_res["snapshot_id"],
    }


def set_task_route(
    global_dir: str | Path | None,
    repo_slug: str,
    task_id: str,
    *,
    profile: str = "",
    escalation_profile: str = "",
    enabled: bool | None = None,
    actor: str = "cli",
) -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    routes = cfg.setdefault("task_routes", {}).setdefault(repo_slug, {})
    cur = dict(routes.get(task_id) or {})
    if (profile or "").strip():
        cur["profile"] = profile.strip()
    if (escalation_profile or "").strip():
        cur["escalation_profile"] = escalation_profile.strip()
    if enabled is not None:
        cur["enabled"] = bool(enabled)
    routes[task_id] = cur
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"set_task_route:{repo_slug}/{task_id}")
    return {"ok": True, "repo_slug": repo_slug, "task_id": task_id, "route": cur, "snapshot_id": save_res["snapshot_id"]}


def set_canary_task(
    global_dir: str | Path | None,
    repo_slug: str,
    task_id: str,
    *,
    in_canary: bool,
    actor: str = "cli",
) -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    canaries = cfg.setdefault("canary_tasks", {})
    lst = [str(x) for x in (canaries.get(repo_slug) or []) if str(x)]
    if in_canary and task_id not in lst:
        lst.append(task_id)
    elif not in_canary:
        lst = [x for x in lst if x != task_id]
    canaries[repo_slug] = lst
    save_res = save_global_config(
        gdir,
        cfg,
        actor=actor,
        reason=f"canary:{'add' if in_canary else 'remove'}:{repo_slug}/{task_id}",
    )
    return {"ok": True, "repo_slug": repo_slug, "canary_tasks": lst, "snapshot_id": save_res["snapshot_id"]}


def resolve_effective_profile(
    global_cfg: dict[str, Any],
    *,
    repo_slug: str,
    task_id: str,
    task_entry: dict[str, Any] | None = None,
    circuit_broken: bool = False,
    force_profile: str = "",
) -> dict[str, Any]:
    profiles = global_cfg.get("profiles") or {}
    primary_name = str(global_cfg.get("single_primary_profile") or "all-agy")
    default_esc = str(global_cfg.get("default_escalation_profile") or "escalation-pro")
    mode = str(global_cfg.get("mode") or "single_primary")
    route = ((global_cfg.get("task_routes") or {}).get(repo_slug) or {}).get(task_id) or {}
    entry = task_entry or {}

    configured_profile = (
        str(route.get("profile") or "").strip()
        or str(entry.get("default_profile") or "").strip()
        or primary_name
    )
    esc_profile = (
        str(route.get("escalation_profile") or "").strip()
        or str(entry.get("escalation_profile") or "").strip()
        or default_esc
    )
    if esc_profile not in profiles:
        esc_profile = default_esc

    if force_profile and force_profile in profiles:
        chosen = force_profile
        reason = "forced_profile"
    elif circuit_broken:
        chosen = primary_name if primary_name in profiles else configured_profile
        reason = "circuit_breaker_primary"
    elif mode == "single_primary":
        chosen = primary_name if primary_name in profiles else configured_profile
        reason = "mode:single_primary"
    elif mode == "canary_split":
        canaries = set(str(x) for x in ((global_cfg.get("canary_tasks") or {}).get(repo_slug) or []))
        if task_id in canaries or route.get("canary") is True:
            chosen = configured_profile if configured_profile in profiles else primary_name
            reason = "mode:canary_selected"
        else:
            chosen = primary_name if primary_name in profiles else configured_profile
            reason = "mode:canary_non_canary_primary"
    else:
        chosen = configured_profile if configured_profile in profiles else primary_name
        reason = "mode:full_tiered_split"

    prof_obj = copy.deepcopy(profiles.get(chosen) or {"targets": []})
    all_targets = [copy.deepcopy(t) for t in (prof_obj.get("targets") or []) if isinstance(t, dict)]
    enabled_targets = [t for t in all_targets if t.get("enabled", True)]
    return {
        "mode": mode,
        "profile_name": chosen,
        "escalation_profile": esc_profile,
        "primary_profile": primary_name,
        "configured_profile": configured_profile,
        "routing_reason": reason,
        "targets": enabled_targets,
        "all_targets": all_targets,
        "route_enabled": route.get("enabled", True),
    }

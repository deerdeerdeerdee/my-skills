"""Repository adapter supporting standard (.agent-scheduler) and pengbridge (scripts/automations) layouts."""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from typing import Any, Callable

from .config_store import (
    cleanup_task_global_refs,
    file_lock,
    read_json,
    resolve_effective_profile,
    utc_now,
    write_json_atomic,
)
from .oneshot_store import list_repo_oneshot_jobs
from .runner_engine import get_task_breaker, list_active_provider_slots, run_subprocess_tree


def _parse_simple_cron(expr: str) -> None:
    text = (expr or "").strip()
    if not text:
        raise ValueError("Cron expression cannot be empty")
    if text.startswith("CRON_TZ="):
        parts = text.split(None, 1)
        if len(parts) != 2:
            raise ValueError(f"Invalid CRON_TZ cron expression: {expr!r}")
        _, fields_str = parts
    else:
        fields_str = text
    fields = fields_str.split()
    if len(fields) != 5:
        raise ValueError(f"Cron must have 5 time fields: {expr!r}")


def _pengbridge_paths(repo_root: Path, state_rel: str = ".soho-state") -> dict[str, Path]:
    sdir = (repo_root / (state_rel or ".soho-state")).resolve()
    return {
        "registry": repo_root / "scripts" / "automations" / "registry.json",
        "config": sdir / "automation-config.json",
        "db": sdir / "outreach.db",
        "prompts_dir": repo_root / "scripts" / "automations" / "prompts",
        "state_dir": sdir,
    }


def _standard_paths(repo_root: Path, state_rel: str = ".agent-scheduler") -> dict[str, Path]:
    sdir = (repo_root / (state_rel or ".agent-scheduler")).resolve()
    return {
        "registry": sdir / "registry.json",
        "config": sdir / "config.json",
        "db": sdir / "state.db",
        "prompts_dir": sdir / "prompts",
        "state_dir": sdir,
    }


def _repo_paths(repo_meta: dict[str, Any]) -> tuple[str, Path, dict[str, Path]]:
    adapter = str(repo_meta.get("adapter") or "standard").strip().lower()
    repo_root = Path(str(repo_meta.get("path") or "")).expanduser().resolve()
    state_rel = str(repo_meta.get("state_rel") or (".soho-state" if adapter == "pengbridge" else ".agent-scheduler"))
    if adapter == "pengbridge":
        return adapter, repo_root, _pengbridge_paths(repo_root, state_rel)
    return "standard", repo_root, _standard_paths(repo_root, state_rel)


def _latest_runs_by_task(db_path: Path, adapter: str) -> dict[str, dict[str, Any]]:
    if not db_path.is_file():
        return {}
    out: dict[str, dict[str, Any]] = {}
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        table = "automation_runs" if adapter == "pengbridge" else "slot_leases"
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (table,),
        ).fetchone()
        if not has_tbl:
            return {}
        rows = conn.execute(
            f"SELECT * FROM {table} ORDER BY started_at_utc DESC LIMIT 120"
        ).fetchall()
        for row in rows:
            d = dict(row)
            tid = str(d.get("task_id") or "")
            if tid and tid not in out:
                out[tid] = {
                    "run_id": str(d.get("run_id") or ""),
                    "status": str(d.get("status") or ""),
                    "runner": str(d.get("runner") or ""),
                    "provider_used": str(d.get("provider_used") or ""),
                    "model_used": str(d.get("model_used") or ""),
                    "started_at_utc": str(d.get("started_at_utc") or ""),
                    "zero_token": bool(d.get("zero_token")),
                    "summary": str(d.get("summary") or "")[:240],
                }
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return out


def inspect_repo(
    repo_meta: dict[str, Any],
    global_cfg: dict[str, Any],
    global_dir: str | Path | None = None,
) -> dict[str, Any]:
    slug = str(repo_meta.get("slug") or "")
    adapter, repo_root, paths = _repo_paths(repo_meta)
    reg_exists = paths["registry"].is_file()
    reg = read_json(paths["registry"], {"automations": [], "retired_automations": []})
    cfg = read_json(paths["config"], {"paused_all": False, "disabled_tasks": []})
    disabled = set(str(x) for x in (cfg.get("disabled_tasks") or []))
    canaries = set(str(x) for x in ((global_cfg.get("canary_tasks") or {}).get(slug) or []))
    latest_runs = _latest_runs_by_task(paths["db"], adapter)
    oneshot_jobs = list_repo_oneshot_jobs(repo_meta, include_finished=True, reap_dead=False)
    pending_sunsets: dict[str, dict[str, Any]] = {}
    for oj in oneshot_jobs:
        if oj.get("status") == "pending" and oj.get("kind") == "disable_task":
            tgt = str((oj.get("payload") or {}).get("task_id") or "").strip()
            if tgt and tgt not in pending_sunsets:
                pending_sunsets[tgt] = {
                    "job_id": oj.get("id"),
                    "run_at_utc": oj.get("run_at_utc"),
                    "run_at_beijing": oj.get("run_at_beijing"),
                    "title": oj.get("title"),
                }

    active_slot_map: dict[str, dict[str, Any]] = {}
    try:
        for sl in list_active_provider_slots(global_dir):
            owner = str(sl.get("owner") or "")
            if owner.startswith(f"{slug}:"):
                active_slot_map[owner.split(":", 1)[1]] = sl
    except Exception:
        pass

    tasks: list[dict[str, Any]] = []
    for entry in reg.get("automations") or []:
        if not isinstance(entry, dict):
            continue
        tid = str(entry.get("id") or "").strip()
        if not tid:
            continue
        breaker = get_task_breaker(global_dir, slug, tid)
        eff = resolve_effective_profile(
            global_cfg,
            repo_slug=slug,
            task_id=tid,
            task_entry=entry,
            circuit_broken=bool(breaker.get("circuit_broken")),
        )
        enabled = tid not in disabled
        in_canary = tid in canaries
        tasks.append(
            {
                "id": tid,
                "display_name": str(entry.get("display_name") or tid),
                "tier": str(entry.get("tier") or ""),
                "group": str(entry.get("group") or ""),
                "cron": str(entry.get("cron") or ""),
                "schedule_zh": str(entry.get("schedule_zh") or ""),
                "purpose": str(entry.get("purpose") or ""),
                "prompt_file": str(entry.get("prompt_file") or ""),
                "harness": entry.get("harness") if isinstance(entry.get("harness"), dict) else None,
                "enabled": enabled,
                "in_canary": in_canary,
                "stale_canary": (not enabled) and in_canary,
                "effective_profile": eff["profile_name"],
                "configured_profile": eff["configured_profile"],
                "escalation_profile": eff["escalation_profile"],
                "routing_reason": eff["routing_reason"],
                "circuit_broken": bool(breaker.get("circuit_broken")),
                "consecutive_failures": int(breaker.get("consecutive_failures") or 0),
                "last_run": latest_runs.get(tid),
                "active_slot": active_slot_map.get(tid),
                "pending_sunset": pending_sunsets.get(tid),
            }
        )

    stale_canary_ids = [t["id"] for t in tasks if t["stale_canary"]]
    active_ids = {t["id"] for t in tasks}
    orphan_canary_ids = [cid for cid in canaries if cid not in active_ids]

    return {
        "ok": True,
        "slug": slug,
        "adapter": adapter,
        "path": str(repo_root),
        "registry_found": reg_exists,
        "paused_all": bool(cfg.get("paused_all", False)),
        "tasks": tasks,
        "retired": list(reg.get("retired_automations") or []),
        "oneshot_jobs": oneshot_jobs,
        "stale_canary_ids": sorted(set(stale_canary_ids + orphan_canary_ids)),
    }


def set_repo_paused(repo_meta: dict[str, Any], paused_all: bool) -> dict[str, Any]:
    _, _, paths = _repo_paths(repo_meta)
    cfg_path = paths["config"]
    with file_lock(cfg_path.with_suffix(".json.lock")):
        cfg = read_json(cfg_path, {"paused_all": False, "disabled_tasks": []})
        cfg["paused_all"] = bool(paused_all)
        write_json_atomic(cfg_path, cfg)
    return {"ok": True, "paused_all": bool(paused_all), "config_path": str(cfg_path)}


def toggle_repo_task(repo_meta: dict[str, Any], task_id: str, enabled: bool) -> dict[str, Any]:
    _, _, paths = _repo_paths(repo_meta)
    reg = read_json(paths["registry"], {"automations": []})
    known = {str(a.get("id") or "") for a in (reg.get("automations") or []) if isinstance(a, dict)}
    if task_id not in known:
        return {"ok": False, "error": f"Unknown task_id: {task_id}"}
    cfg_path = paths["config"]
    with file_lock(cfg_path.with_suffix(".json.lock")):
        cfg = read_json(cfg_path, {"paused_all": False, "disabled_tasks": []})
        disabled = [str(x) for x in (cfg.get("disabled_tasks") or []) if str(x) != task_id]
        if not enabled:
            disabled.append(task_id)
        cfg["disabled_tasks"] = disabled
        write_json_atomic(cfg_path, cfg)
    return {"ok": True, "task_id": task_id, "enabled": bool(enabled), "disabled_tasks": disabled}


def bulk_toggle_repo_tasks(repo_meta: dict[str, Any], task_ids: list[str], enabled: bool) -> dict[str, Any]:
    _, _, paths = _repo_paths(repo_meta)
    reg = read_json(paths["registry"], {"automations": []})
    known = {str(a.get("id") or "") for a in (reg.get("automations") or []) if isinstance(a, dict)}
    targets = [str(t).strip() for t in (task_ids or []) if str(t).strip() in known]
    if not targets:
        return {"ok": False, "error": "No valid task_ids provided"}
    cfg_path = paths["config"]
    with file_lock(cfg_path.with_suffix(".json.lock")):
        cfg = read_json(cfg_path, {"paused_all": False, "disabled_tasks": []})
        disabled = set(str(x) for x in (cfg.get("disabled_tasks") or []) if str(x))
        for tid in targets:
            if enabled:
                disabled.discard(tid)
            else:
                disabled.add(tid)
        cfg["disabled_tasks"] = sorted(disabled)
        write_json_atomic(cfg_path, cfg)
    return {"ok": True, "updated": targets, "enabled": bool(enabled), "disabled_tasks": cfg["disabled_tasks"]}


def edit_repo_task(
    repo_meta: dict[str, Any],
    task_id: str,
    *,
    cron: str = "",
    display_name: str = "",
    purpose: str = "",
    group: str | None = None,
) -> dict[str, Any]:
    _, _, paths = _repo_paths(repo_meta)
    reg_path = paths["registry"]
    if not reg_path.is_file():
        return {"ok": False, "error": f"Registry missing: {reg_path}"}
    if cron.strip():
        _parse_simple_cron(cron.strip())
    with file_lock(reg_path.with_suffix(".json.lock")):
        reg = read_json(reg_path, {"automations": []})
        target = next((a for a in (reg.get("automations") or []) if isinstance(a, dict) and a.get("id") == task_id), None)
        if not target:
            return {"ok": False, "error": f"Unknown task_id: {task_id}"}
        if cron.strip():
            target["cron"] = cron.strip()
        if display_name.strip():
            target["display_name"] = display_name.strip()
        if purpose.strip():
            target["purpose"] = purpose.strip()
        if group is not None:
            gval = group.strip()
            if gval:
                target["group"] = gval
            else:
                target.pop("group", None)
        write_json_atomic(reg_path, reg)
    return {"ok": True, "task": copy.deepcopy(target)}


def add_repo_task(
    repo_meta: dict[str, Any],
    *,
    task_id: str,
    display_name: str,
    cron: str,
    prompt_text: str,
    default_profile: str = "",
    escalation_profile: str = "",
    verify_cmd: str = "",
) -> dict[str, Any]:
    adapter, repo_root, paths = _repo_paths(repo_meta)
    _parse_simple_cron(cron.strip())
    clean_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", (task_id or "").strip()).strip("-").lower()
    if not clean_id:
        raise ValueError("task_id must not be empty")
    if not (prompt_text or "").strip():
        raise ValueError("prompt_text must not be empty")

    reg_path = paths["registry"]
    paths["prompts_dir"].mkdir(parents=True, exist_ok=True)
    prompt_file = paths["prompts_dir"] / f"{clean_id}.md"
    prompt_file.write_text(prompt_text.rstrip() + "\n", encoding="utf-8")
    rel_prompt = (
        f"scripts/automations/prompts/{clean_id}.md"
        if adapter == "pengbridge"
        else f"prompts/{clean_id}.md"
    )

    entry: dict[str, Any] = {
        "id": clean_id,
        "display_name": (display_name or clean_id).strip(),
        "cron": cron.strip(),
        "prompt_file": rel_prompt,
        "timeout_seconds": 300,
    }
    if adapter == "pengbridge":
        entry["tier"] = "green_auto"
        entry["schedule_zh"] = cron.strip()
        entry["purpose"] = (display_name or clean_id).strip()
    else:
        entry["precheck_cmd"] = ""
    if default_profile.strip():
        entry["default_profile"] = default_profile.strip()
    if escalation_profile.strip():
        entry["escalation_profile"] = escalation_profile.strip()
    if verify_cmd.strip():
        entry["verify_cmd"] = verify_cmd.strip()

    with file_lock(reg_path.with_suffix(".json.lock")):
        default_reg = {"schema_version": 1, "operator_timezone": "Asia/Shanghai", "automations": [], "retired_automations": []}
        reg = read_json(reg_path, default_reg)
        automations = [a for a in (reg.get("automations") or []) if isinstance(a, dict) and a.get("id") != clean_id]
        automations.append(entry)
        reg["automations"] = automations
        write_json_atomic(reg_path, reg)
    return {"ok": True, "task": entry, "prompt_path": str(prompt_file), "repo_root": str(repo_root)}


def retire_repo_task(
    repo_meta: dict[str, Any],
    task_id: str,
    reason: str = "",
    *,
    global_dir: str | Path | None = None,
    slug: str = "",
    actor: str = "web-ui",
) -> dict[str, Any]:
    _, _, paths = _repo_paths(repo_meta)
    reg_path = paths["registry"]
    if not reg_path.is_file():
        return {"ok": False, "error": f"Registry missing: {reg_path}"}
    with file_lock(reg_path.with_suffix(".json.lock")):
        reg = read_json(reg_path, {"automations": [], "retired_automations": []})
        automations = list(reg.get("automations") or [])
        target = next((a for a in automations if isinstance(a, dict) and a.get("id") == task_id), None)
        if not target:
            return {"ok": False, "error": f"Unknown task_id: {task_id}"}
        reg["automations"] = [a for a in automations if not (isinstance(a, dict) and a.get("id") == task_id)]
        retired = [r for r in (reg.get("retired_automations") or []) if isinstance(r, dict) and r.get("id") != task_id]
        tombstone = dict(target)
        tombstone["retired_at_utc"] = utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
        tombstone["retire_reason"] = reason or "retired_from_console"
        retired.append(tombstone)
        reg["retired_automations"] = retired
        write_json_atomic(reg_path, reg)

    # Also clean stale disabled_tasks entry in local repo config
    removed_disabled = False
    cfg_path = paths["config"]
    if cfg_path.is_file():
        with file_lock(cfg_path.with_suffix(".json.lock")):
            cfg = read_json(cfg_path, {"paused_all": False, "disabled_tasks": []})
            old_dis = [str(x) for x in (cfg.get("disabled_tasks") or [])]
            if task_id in old_dis:
                cfg["disabled_tasks"] = [x for x in old_dis if x != task_id]
                write_json_atomic(cfg_path, cfg)
                removed_disabled = True

    # Clean ghost global canary_tasks & task_routes if global context supplied
    global_clean = {"removed_canary": False, "removed_route": False}
    repo_slug = (slug or str(repo_meta.get("slug") or "")).strip()
    if global_dir is not None and repo_slug:
        global_clean = cleanup_task_global_refs(global_dir, repo_slug, task_id, actor=actor)

    return {
        "ok": True,
        "retired": tombstone,
        "cleaned": {
            "disabled_tasks": removed_disabled,
            "canary": bool(global_clean.get("removed_canary")),
            "task_route": bool(global_clean.get("removed_route")),
        },
    }


def restore_repo_task(repo_meta: dict[str, Any], task_id: str, *, enable: bool = True) -> dict[str, Any]:
    """Restore a retired task tombstone back into active automations."""
    _, _, paths = _repo_paths(repo_meta)
    reg_path = paths["registry"]
    if not reg_path.is_file():
        return {"ok": False, "error": f"Registry missing: {reg_path}"}
    with file_lock(reg_path.with_suffix(".json.lock")):
        reg = read_json(reg_path, {"automations": [], "retired_automations": []})
        retired = list(reg.get("retired_automations") or [])
        tomb = next((r for r in retired if isinstance(r, dict) and r.get("id") == task_id), None)
        if not tomb:
            return {"ok": False, "error": f"Retired task not found: {task_id}"}
        restored = {k: v for k, v in tomb.items() if k not in ("retired_at_utc", "retire_reason")}
        automations = [a for a in (reg.get("automations") or []) if not (isinstance(a, dict) and a.get("id") == task_id)]
        automations.append(restored)
        reg["automations"] = automations
        reg["retired_automations"] = [r for r in retired if not (isinstance(r, dict) and r.get("id") == task_id)]
        write_json_atomic(reg_path, reg)

    cfg_path = paths["config"]
    with file_lock(cfg_path.with_suffix(".json.lock")):
        cfg = read_json(cfg_path, {"paused_all": False, "disabled_tasks": []})
        dis = [str(x) for x in (cfg.get("disabled_tasks") or []) if str(x) != task_id]
        if not enable:
            dis.append(task_id)
        cfg["disabled_tasks"] = dis
        write_json_atomic(cfg_path, cfg)
    return {"ok": True, "task": restored, "enabled": bool(enable)}


def trigger_repo_task(
    repo_meta: dict[str, Any],
    task_id: str,
    *,
    dry_run: bool = True,
    force_profile: str = "",
    global_dir: Path | None = None,
    run_fn: Callable[[list[str], Path, int], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    adapter, repo_root, paths = _repo_paths(repo_meta)
    if adapter == "pengbridge":
        gateway = repo_root / "scripts" / "automation_gateway.py"
        if not gateway.is_file():
            return {"ok": False, "error": f"Gateway script not found: {gateway}"}
        cmd = ["uv", "run", str(gateway), "run", "--id", task_id]
        if dry_run:
            cmd.append("--dry-run")
        if force_profile:
            cmd.extend(["--force-profile", force_profile])
        proc = (
            run_fn(cmd, repo_root, 180)
            if run_fn is not None
            else run_subprocess_tree(cmd, "", repo_root, 180)
        )
        return {
            "ok": proc.returncode == 0,
            "task_id": task_id,
            "dry_run": dry_run,
            "force_profile": force_profile,
            "stdout": (proc.stdout or "")[:2000],
            "stderr": (proc.stderr or "")[:1000],
        }

    # Standard repo delegates cleanly to scheduler_ctl
    import scheduler_ctl

    return scheduler_ctl.execute_task(
        task_id=task_id,
        repo_root=repo_root,
        state_dir=paths["state_dir"],
        trigger_source="console",
        force=True,
        dry_run=dry_run,
        force_profile=force_profile,
        global_dir=global_dir,
        use_global_routing=True if global_dir is not None else None,
        repo_slug=str(repo_meta.get("slug") or ""),
    )

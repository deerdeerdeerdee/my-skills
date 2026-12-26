"""Agent-First 7-verb CLI (`init`, `doctor`, `models`, `exec`, `run`, `once`, `inspect`, plus `tick`, `tier`, `task`, `ui`, `gc`)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from .adapters import build_adapters
from .cron import parse_schedule_time, run_tick
from .doctor import run_doctor
from .executor import exec_tier
from .pipeline import run_task
from .schema import (
    SUPPORTED_AGENTS,
    default_machine_config,
    default_repo_config,
    load_machine_config,
    load_repo_config,
    machine_config_path,
    repo_config_path,
    save_machine_config,
    save_repo_config,
)
from .store import SchedulerStore
from .workspace import prune_run_dirs


def _emit(payload: dict[str, Any], as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        status = payload.get("status") or ("ok" if payload.get("ok") else "error")
        summary = payload.get("summary") or payload.get("error") or payload.get("next_action") or ""
        print(f"[{status}] {summary}")
    return 0 if payload.get("ok", True) else 1


def _ensure_gitignore_runs(repo_root: Path) -> bool:
    gi = repo_root / ".gitignore"
    entry = ".agent-scheduler/runs/"
    existing = gi.read_text(encoding="utf-8", errors="ignore") if gi.is_file() else ""
    if entry in existing.splitlines():
        return False
    prefix = "" if not existing or existing.endswith("\n") else "\n"
    gi.write_text(existing + prefix + entry + "\n", encoding="utf-8")
    return True


def _cmd_init(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo).expanduser().resolve()
    home_dir = args.home
    m_path = machine_config_path(home_dir)
    if m_path.is_file():
        m_loaded = load_machine_config(home_dir)
        m_cfg = m_loaded.data
    else:
        m_cfg = default_machine_config()

    repo_id = (args.id or repo_root.name).strip()
    r_path = repo_config_path(repo_root)
    created_repo = False
    if not r_path.is_file():
        r_cfg = default_repo_config(repo_id, project_name=args.name or repo_id, timezone=args.timezone)
        save_repo_config(repo_root, r_cfg)
        (repo_root / ".agent-scheduler" / "prompts").mkdir(parents=True, exist_ok=True)
        created_repo = True

    gi_updated = _ensure_gitignore_runs(repo_root)
    m_cfg.setdefault("repos", {})[repo_id] = {"path": str(repo_root).replace("\\", "/"), "enabled": True}
    save_machine_config(m_cfg, home_dir)
    SchedulerStore(home_dir)
    return _emit(
        {
            "ok": True,
            "repo_id": repo_id,
            "repo_config": str(r_path),
            "machine_config": str(m_path),
            "created_repo_config": created_repo,
            "gitignore_updated": gi_updated,
            "next_action": "Run `agent-scheduler models --json` and configure tiers in .agent-scheduler/scheduler.yaml.",
        },
        args.json,
    )


def _cmd_doctor(args: argparse.Namespace) -> int:
    res = run_doctor(home_dir=args.home, repo_root=args.repo, sync_skills=args.sync_skills)
    return _emit(res, args.json)


def _cmd_models(args: argparse.Namespace) -> int:
    m_cfg = load_machine_config(args.home).data if machine_config_path(args.home).is_file() else default_machine_config()
    adapters = build_adapters(m_cfg)
    targets = [args.agent] if args.agent else list(SUPPORTED_AGENTS)
    out: dict[str, Any] = {}
    for ag in targets:
        override = str(((m_cfg.get("agents") or {}).get(ag) or {}).get("binary") or "")
        out[ag] = [m.to_dict() for m in adapters[ag].list_models(override)]
    return _emit({"ok": True, "models": out}, args.json)


def _read_prompt_arg(args: argparse.Namespace) -> str:
    if getattr(args, "prompt_file", None):
        return Path(args.prompt_file).read_text(encoding="utf-8-sig")
    if getattr(args, "prompt", None):
        return str(args.prompt)
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise ValueError("Provide --prompt-file, --prompt, or pipe prompt via stdin.")


def _spawn_detached_self(argv: list[str]) -> int:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen([sys.executable, "-m", "agent_scheduler.cli", *argv], **kwargs)
    return proc.pid


def _cmd_exec(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo).expanduser().resolve()
    prompt_text = _read_prompt_arg(args)
    input_data = None
    if args.input:
        input_data = json.loads(Path(args.input).read_text(encoding="utf-8-sig"))

    if args.dry_run:
        r_cfg = load_repo_config(repo_root).data
        tier = (r_cfg.get("tiers") or {}).get(args.tier)
        if not tier:
            return _emit({"ok": False, "error": f"Tier '{args.tier}' not found"}, args.json)
        return _emit(
            {
                "ok": True,
                "dry_run": True,
                "repo_root": str(repo_root),
                "tier": args.tier,
                "workspace": args.workspace or (r_cfg.get("defaults") or {}).get("workspace", "repo"),
                "candidates": [s for s in tier.get("steps") or [] if s.get("enabled", True) is not False],
                "forbid_agents": args.forbid_agent or [],
                "preload_skills": args.skill or [],
                "prompt_chars": len(prompt_text),
            },
            args.json,
        )

    if args.async_mode:
        jid = f"exec-{uuid.uuid4().hex[:8]}"
        r_cfg = load_repo_config(repo_root).data
        repo_id = str((r_cfg.get("project") or {}).get("id") or repo_root.name)
        store = SchedulerStore(args.home)
        store.add_oneshot(
            job_id=jid,
            repo_id=repo_id,
            title=args.task_id or f"async exec ({args.tier})",
            run_at_utc=parse_schedule_time(run_now=True),
            payload={"tier": args.tier, "prompt": prompt_text, "workspace": args.workspace},
        )
        tick_args = ["tick"] + (["--home", str(args.home)] if args.home else [])
        pid = _spawn_detached_self(tick_args)
        return _emit(
            {
                "ok": True,
                "status": "queued",
                "job_id": jid,
                "worker_pid": pid,
                "next_action": f"Poll with `agent-scheduler once list --repo {repo_id} --all --json` then `inspect <run_id>`.",
            },
            args.json,
        )

    contract = {"required_keys": args.require_key} if args.require_key else None
    res = exec_tier(
        repo_root=repo_root,
        tier_name=args.tier,
        prompt_text=prompt_text,
        home_dir=args.home,
        task_id=args.task_id or "adhoc-exec",
        workspace_mode=args.workspace,
        input_data=input_data,
        explicit_output_path=args.out,
        forbid_agents=args.forbid_agent,
        preload_skills=args.skill,
        output_contract=contract,
        locks=args.lock,
        timeout_seconds=args.timeout,
    )
    return _emit(res, args.json)


def _cmd_run(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo).expanduser().resolve()
    if args.dry_run:
        r_cfg = load_repo_config(repo_root).data
        task = next((t for t in (r_cfg.get("tasks") or []) if t.get("id") == args.task), None)
        if not task:
            return _emit({"ok": False, "error": f"Task '{args.task}' not found"}, args.json)
        return _emit({"ok": True, "dry_run": True, "task": task, "tier_override": args.tier or ""}, args.json)
    res = run_task(
        repo_root=repo_root,
        task_id=args.task,
        home_dir=args.home,
        trigger_kind="manual",
        tier_override=args.tier or "",
    )
    return _emit(res, args.json)


def _cmd_inspect(args: argparse.Namespace) -> int:
    store = SchedulerStore(args.home)
    rec = store.inspect_run(args.run_id)
    if not rec:
        return _emit({"ok": False, "error": f"Run '{args.run_id}' not found"}, args.json)
    if not args.full:
        compact_steps = []
        for st in rec.get("steps") or []:
            compact_steps.append(
                {
                    "step_id": st["step_id"],
                    "kind": st["kind"],
                    "tier_used": st["tier_used"],
                    "status": st["status"],
                    "elapsed_seconds": st["elapsed_seconds"],
                    "error_summary": st["error_summary"],
                    "attempts": [
                        {
                            "seq": a["seq"],
                            "agent": a["agent"],
                            "model": a["model"],
                            "effort": a["effort"],
                            "exit_code": a["exit_code"],
                            "error_kind": a["error_kind"],
                            "raw_error": a["raw_error"][:240],
                            "elapsed_seconds": a["elapsed_seconds"],
                        }
                        for a in (st.get("attempts") or [])
                    ],
                }
            )
        rec["steps"] = compact_steps
    rec["ok"] = rec.get("status") in {"succeeded", "skipped", "needs_human"}
    rec["next_action"] = "Read output_path for structured output." if rec["ok"] else "Review steps[].attempts[].raw_error."
    return _emit(rec, args.json)


def _cmd_once(args: argparse.Namespace) -> int:
    store = SchedulerStore(args.home)
    if args.once_action == "list":
        rows = store.list_oneshots(repo_id=args.repo_id or "", include_finished=args.all)
        return _emit({"ok": True, "jobs": rows}, args.json)
    if args.once_action == "cancel":
        ok = store.update_oneshot_status(args.id, "cancelled")
        return _emit({"ok": ok, "job_id": args.id, "status": "cancelled" if ok else "not_found"}, args.json)
    if args.once_action == "add":
        repo_root = Path(args.repo).expanduser().resolve()
        r_cfg = load_repo_config(repo_root).data
        repo_id = str((r_cfg.get("project") or {}).get("id") or repo_root.name)
        tz_name = str((r_cfg.get("project") or {}).get("timezone") or "UTC")
        run_at_utc = parse_schedule_time(run_at=args.at or "", delay=args.delay or "", run_now=args.now, timezone_name=tz_name)
        payload: dict[str, Any] = {}
        if args.cmd:
            payload["cmd"] = args.cmd
        elif args.task:
            payload["task_id"] = args.task
        elif args.tier:
            payload["tier"] = args.tier
            if args.prompt_file:
                payload["prompt_file"] = str(args.prompt_file)
            elif args.prompt:
                payload["prompt"] = str(args.prompt)
        jid = args.id or f"once-{uuid.uuid4().hex[:8]}"
        created = store.add_oneshot(job_id=jid, repo_id=repo_id, title=args.title or jid, run_at_utc=run_at_utc, payload=payload)
        if args.now:
            tick_args = ["tick"] + (["--home", str(args.home)] if args.home else [])
            created["worker_pid"] = _spawn_detached_self(tick_args)
        return _emit({"ok": True, **created}, args.json)
    return _emit({"ok": False, "error": "Unknown once action"}, args.json)


def _cmd_tick(args: argparse.Namespace) -> int:
    res = run_tick(home_dir=args.home, window_minutes=args.window)
    return _emit(res, args.json)


def _cmd_gc(args: argparse.Namespace) -> int:
    m_cfg = load_machine_config(args.home).data
    rt = m_cfg.get("runtime") or {}
    store = SchedulerStore(args.home)
    db_res = store.prune(db_retention_days=int(rt.get("db_retention_days", 90)))
    removed_dirs = 0
    for meta in (m_cfg.get("repos") or {}).values():
        if isinstance(meta, dict) and meta.get("path"):
            removed_dirs += prune_run_dirs(meta["path"], retention_days=int(rt.get("run_retention_days", 14)))
    return _emit({"ok": True, **db_res, "run_dirs_removed": removed_dirs}, args.json)


def _cmd_ui(args: argparse.Namespace) -> int:
    from .web.server import serve_console

    serve_console(home_dir=args.home, host=args.host, port=args.port, open_browser=not args.no_browser)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agent-scheduler", description="Agent-first cross-repo multi-agent scheduler.")
    p.add_argument("--home", default=None, help="Override scheduler home dir (default ~/.agent-scheduler)")
    p.add_argument("--json", action="store_true", help="Emit structured JSON to stdout")
    sub = p.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize .agent-scheduler/scheduler.yaml in a repo and register it")
    p_init.add_argument("--repo", default=".")
    p_init.add_argument("--id", default="")
    p_init.add_argument("--name", default="")
    p_init.add_argument("--timezone", default="UTC")
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=_cmd_init)

    p_doc = sub.add_parser("doctor", help="Audit 4-agent CLIs, live models, MCPs, and skill parity")
    p_doc.add_argument("--repo", default=None)
    p_doc.add_argument("--sync-skills", action="store_true")
    p_doc.add_argument("--json", action="store_true")
    p_doc.set_defaults(func=_cmd_doctor)

    p_mod = sub.add_parser("models", help="List real-time available models across 4 agent CLIs")
    p_mod.add_argument("--agent", choices=SUPPORTED_AGENTS, default=None)
    p_mod.add_argument("--json", action="store_true")
    p_mod.set_defaults(func=_cmd_models)

    p_exec = sub.add_parser("exec", help="Execute a prompt via a repo tier (sync or --async)")
    p_exec.add_argument("--repo", default=".")
    p_exec.add_argument("--tier", required=True)
    p_exec.add_argument("--prompt-file", default=None)
    p_exec.add_argument("--prompt", default=None)
    p_exec.add_argument("--input", default=None)
    p_exec.add_argument("--out", default=None)
    p_exec.add_argument("--task-id", default="adhoc-exec")
    p_exec.add_argument("--workspace", choices=("repo", "isolated", "worktree"), default=None)
    p_exec.add_argument("--forbid-agent", action="append", default=[])
    p_exec.add_argument("--skill", action="append", default=[])
    p_exec.add_argument("--lock", action="append", default=[])
    p_exec.add_argument("--require-key", action="append", default=[])
    p_exec.add_argument("--timeout", type=int, default=None)
    p_exec.add_argument("--async", dest="async_mode", action="store_true")
    p_exec.add_argument("--dry-run", action="store_true")
    p_exec.add_argument("--json", action="store_true")
    p_exec.set_defaults(func=_cmd_exec)

    p_run = sub.add_parser("run", help="Run a declared task from scheduler.yaml")
    p_run.add_argument("--repo", default=".")
    p_run.add_argument("--task", required=True)
    p_run.add_argument("--tier", default="")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--json", action="store_true")
    p_run.set_defaults(func=_cmd_run)

    p_ins = sub.add_parser("inspect", help="Inspect run status, artifacts, and raw attempt errors")
    p_ins.add_argument("run_id")
    p_ins.add_argument("--full", action="store_true")
    p_ins.add_argument("--json", action="store_true")
    p_ins.set_defaults(func=_cmd_inspect)

    p_once = sub.add_parser("once", help="Manage silent one-shot jobs")
    once_sub = p_once.add_subparsers(dest="once_action", required=True)
    oa = once_sub.add_parser("add")
    oa.add_argument("--repo", default=".")
    oa.add_argument("--id", default="")
    oa.add_argument("--title", default="")
    oa.add_argument("--at", default="")
    oa.add_argument("--in", dest="delay", default="")
    oa.add_argument("--now", action="store_true")
    oa.add_argument("--cmd", default="")
    oa.add_argument("--task", default="")
    oa.add_argument("--tier", default="")
    oa.add_argument("--prompt-file", default="")
    oa.add_argument("--prompt", default="")
    oa.add_argument("--workspace", choices=("repo", "isolated", "worktree"), default=None)
    oa.add_argument("--json", action="store_true")
    oa.set_defaults(func=_cmd_once)

    ol = once_sub.add_parser("list")
    ol.add_argument("--repo-id", default="")
    ol.add_argument("--all", action="store_true")
    ol.add_argument("--json", action="store_true")
    ol.set_defaults(func=_cmd_once)

    oc = once_sub.add_parser("cancel")
    oc.add_argument("--id", required=True)
    oc.add_argument("--json", action="store_true")
    oc.set_defaults(func=_cmd_once)

    p_tick = sub.add_parser("tick", help="Run one cron + oneshot tick across registered repos")
    p_tick.add_argument("--window", type=int, default=5)
    p_tick.add_argument("--json", action="store_true")
    p_tick.set_defaults(func=_cmd_tick)

    p_gc = sub.add_parser("gc", help="Prune expired run directories and SQLite history")
    p_gc.add_argument("--json", action="store_true")
    p_gc.set_defaults(func=_cmd_gc)

    p_ui = sub.add_parser("ui", help="Launch local YAML-backed Web console")
    p_ui.add_argument("--host", default=None)
    p_ui.add_argument("--port", type=int, default=None)
    p_ui.add_argument("--no-browser", action="store_true")
    p_ui.set_defaults(func=_cmd_ui)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        return _emit({"ok": False, "error": str(exc)}, bool(getattr(args, "json", False)))


if __name__ == "__main__":
    raise SystemExit(main())

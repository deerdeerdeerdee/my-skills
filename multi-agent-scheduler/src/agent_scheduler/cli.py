"""Agent-First 7-verb CLI (`init`, `doctor`, `models`, `exec`, `run`, `once`, `inspect`, plus `tick`, `tier`, `task`, `ui`, `gc`)."""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from typing import Any

from .adapters import build_adapters
from .cron import parse_schedule_time, run_tick
from .doctor import run_doctor
from .executor import exec_tier
from .pipeline import run_task, run_workflow_spec
from .process import spawn_detached_cli
from .workflow import scaffold_workflow, validate_workflow_spec
from .schema import (
    ConfigError,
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
                "required_mcps": args.mcp or [],
                "prompt_chars": len(prompt_text),
            },
            args.json,
        )

    contract = {"required_keys": args.require_key} if args.require_key else None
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
            payload={
                "tier": args.tier,
                "prompt": prompt_text,
                "task_id": args.task_id or f"once:{jid}",
                "workspace": args.workspace,
                "input_data": input_data,
                "explicit_output_path": args.out,
                "forbid_agents": args.forbid_agent or [],
                "preload_skills": args.skill or [],
                "required_mcps": args.mcp or [],
                "output_contract": contract,
                "locks": args.lock or [],
                "timeout_seconds": args.timeout,
                "idle_timeout_seconds": args.idle_timeout,
                "allow_timeout_recovery": bool(args.allow_timeout_recovery),
                "budget_scope_id": args.budget_scope_id or "",
                "allow_elite": True if args.allow_elite else None,
            },
        )
        tick_args = ["tick", "--sync"] + (["--home", str(args.home)] if args.home else [])
        pid = spawn_detached_cli(tick_args)
        return _emit(
            {
                "ok": True,
                "status": "queued",
                "job_id": jid,
                "worker_pid": pid,
                "next_action": f"Poll with `agent-scheduler once list --repo-id {repo_id} --all --json` then `inspect <run_id>`.",
            },
            args.json,
        )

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
        required_mcps=args.mcp,
        output_contract=contract,
        locks=args.lock,
        timeout_seconds=args.timeout,
        idle_timeout_seconds=args.idle_timeout,
        allow_timeout_recovery=bool(args.allow_timeout_recovery),
        budget_scope_id=args.budget_scope_id or "",
        allow_elite=True if args.allow_elite else None,
    )
    return _emit(res, args.json)


def _cmd_workflow(args: argparse.Namespace) -> int:
    import yaml

    if args.wf_action == "scaffold":
        spec = scaffold_workflow(args.pattern, workflow_id=args.id or "")
        if args.out:
            out_p = Path(args.out).expanduser().resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return _emit({"ok": True, "pattern": args.pattern, "out": str(out_p), "steps": [s["id"] for s in spec["steps"]]}, args.json)
        return _emit({"ok": True, "pattern": args.pattern, "spec": spec}, args.json)

    repo_root = Path(args.repo).expanduser().resolve()
    spec_path = Path(args.spec).expanduser().resolve()
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8-sig"))
    if not isinstance(spec, dict) or not isinstance(spec.get("steps"), list):
        raise ValueError(f"Invalid workflow spec file: {spec_path}")
    m_cfg, r_cfg = load_machine_config(args.home).data, load_repo_config(repo_root).data
    chk = validate_workflow_spec(spec, repo_root=repo_root, machine_cfg=m_cfg, repo_cfg=r_cfg)
    if args.dry_run:
        return _emit({"ok": chk["ok"], "dry_run": True, "repo_root": str(repo_root), "id": spec.get("id", ""), **chk}, args.json)
    if not chk["ok"]:
        return _emit({"ok": False, "error": "Pre-flight validation failed", **chk}, args.json)
    if args.async_mode:
        jid = f"wf-{uuid.uuid4().hex[:8]}"
        repo_id = str((r_cfg.get("project") or {}).get("id") or repo_root.name)
        store = SchedulerStore(args.home)
        store.add_oneshot(
            job_id=jid, repo_id=repo_id, title=str(spec.get("name") or spec.get("id") or jid),
            run_at_utc=parse_schedule_time(run_now=True),
            payload={"workflow_spec": spec, "resume_from": args.resume_from or "", "budget_scope_id": args.budget_scope_id or "", "allow_elite": True if args.allow_elite else None},
        )
        tick_args = ["tick", "--sync"] + (["--home", str(args.home)] if args.home else [])
        pid = spawn_detached_cli(tick_args)
        return _emit({"ok": True, "status": "queued", "job_id": jid, "worker_pid": pid, "warnings": chk["warnings"]}, args.json)
    res = run_workflow_spec(
        repo_root=repo_root, spec=spec, home_dir=args.home, trigger_kind="workflow",
        resume_from=args.resume_from or "", budget_scope_id=args.budget_scope_id or "",
        allow_elite=True if args.allow_elite else None,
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
        trigger_kind=args.trigger or "manual",
        slot_key=args.slot or "",
        tier_override=args.tier or "",
        resume_from=args.resume_from or "",
        budget_scope_id=args.budget_scope_id or "",
        allow_elite=True if args.allow_elite else None,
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
                            "input_tokens": a.get("input_tokens", 0),
                            "output_tokens": a.get("output_tokens", 0),
                            "cache_read_tokens": a.get("cache_read_tokens", 0),
                            "est_cost_usd": a.get("est_cost_usd", 0.0),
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
        expires_utc = parse_schedule_time(delay=args.expires_in, timezone_name=tz_name) if args.expires_in else ""
        on_int = "retry" if args.retry_on_interrupt else "abort"
        created = store.add_oneshot(
            job_id=jid, repo_id=repo_id, title=args.title or jid,
            run_at_utc=run_at_utc, payload=payload, expires_at_utc=expires_utc, on_interrupt=on_int,
        )
        if args.now:
            tick_args = ["tick", "--sync"] + (["--home", str(args.home)] if args.home else [])
            created["worker_pid"] = spawn_detached_cli(tick_args)
        return _emit({"ok": True, **created}, args.json)
    return _emit({"ok": False, "error": "Unknown once action"}, args.json)


def _cmd_tick(args: argparse.Namespace) -> int:
    res = run_tick(home_dir=args.home, window_minutes=args.window, async_dispatch=not args.sync)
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

    def _add(parent: Any, name: str, help_txt: str, fn: Any) -> argparse.ArgumentParser:
        sp = parent.add_parser(name, help=help_txt)
        sp.add_argument("--json", action="store_true")
        sp.set_defaults(func=fn)
        return sp

    p_init = _add(sub, "init", "Initialize .agent-scheduler/scheduler.yaml in a repo and register it", _cmd_init)
    for flag, default in (("--repo", "."), ("--id", ""), ("--name", ""), ("--timezone", "UTC")):
        p_init.add_argument(flag, default=default)

    p_doc = _add(sub, "doctor", "Audit 4-agent CLIs, live models, MCPs, and skill parity", _cmd_doctor)
    p_doc.add_argument("--repo", default=None)
    p_doc.add_argument("--sync-skills", action="store_true")

    p_mod = _add(sub, "models", "List real-time available models across 4 agent CLIs", _cmd_models)
    p_mod.add_argument("--agent", choices=SUPPORTED_AGENTS, default=None)

    p_exec = _add(sub, "exec", "Execute a prompt via a repo tier (sync or --async)", _cmd_exec)
    p_exec.add_argument("--repo", default=".")
    p_exec.add_argument("--tier", required=True)
    for flag in ("--prompt-file", "--prompt", "--input", "--out"):
        p_exec.add_argument(flag, default=None)
    p_exec.add_argument("--task-id", default="adhoc-exec")
    p_exec.add_argument("--workspace", choices=("repo", "isolated", "worktree"), default=None)
    for flag in ("--forbid-agent", "--skill", "--mcp", "--lock", "--require-key"):
        p_exec.add_argument(flag, action="append", default=[])
    p_exec.add_argument("--timeout", type=int, default=None)
    p_exec.add_argument("--idle-timeout", dest="idle_timeout", type=int, default=None)
    p_exec.add_argument("--allow-timeout-recovery", dest="allow_timeout_recovery", action="store_true")
    p_exec.add_argument("--budget-scope-id", dest="budget_scope_id", default="")
    p_exec.add_argument("--allow-elite", dest="allow_elite", action="store_true")
    p_exec.add_argument("--async", dest="async_mode", action="store_true")
    p_exec.add_argument("--dry-run", action="store_true")

    p_run = _add(sub, "run", "Run a declared task from scheduler.yaml", _cmd_run)
    p_run.add_argument("--repo", default=".")
    p_run.add_argument("--task", required=True)
    for flag, default in (("--tier", ""), ("--slot", ""), ("--trigger", "manual"), ("--resume-from", ""), ("--budget-scope-id", "")):
        p_run.add_argument(flag, default=default)
    p_run.add_argument("--allow-elite", dest="allow_elite", action="store_true")
    p_run.add_argument("--dry-run", action="store_true")

    p_wf = sub.add_parser("workflow", help="Scaffold, validate, and run multi-step workflows (parallel / relay / review)")
    wf_sub = p_wf.add_subparsers(dest="wf_action", required=True)
    wfs = _add(wf_sub, "scaffold", "Generate a standard workflow starter spec", _cmd_workflow)
    wfs.add_argument("--pattern", required=True, choices=("map-reduce", "draft-gate-review", "chunked-batch", "relay"))
    wfs.add_argument("--id", default="")
    wfs.add_argument("--out", default="")
    wfr = _add(wf_sub, "run", "Validate or run a workflow spec JSON/YAML file", _cmd_workflow)
    wfr.add_argument("--repo", default=".")
    wfr.add_argument("--spec", required=True)
    wfr.add_argument("--resume-from", dest="resume_from", default="")
    wfr.add_argument("--budget-scope-id", dest="budget_scope_id", default="")
    wfr.add_argument("--allow-elite", dest="allow_elite", action="store_true")
    wfr.add_argument("--async", dest="async_mode", action="store_true")
    wfr.add_argument("--dry-run", action="store_true")

    p_ins = _add(sub, "inspect", "Inspect run status, artifacts, and raw attempt errors", _cmd_inspect)
    p_ins.add_argument("run_id")
    p_ins.add_argument("--full", action="store_true")

    p_once = sub.add_parser("once", help="Manage silent one-shot jobs")
    once_sub = p_once.add_subparsers(dest="once_action", required=True)
    oa = _add(once_sub, "add", "Add a one-shot job", _cmd_once)
    for flag, default in (("--repo", "."), ("--id", ""), ("--title", ""), ("--at", ""), ("--cmd", ""), ("--task", ""), ("--tier", ""), ("--prompt-file", ""), ("--prompt", "")):
        oa.add_argument(flag, default=default)
    oa.add_argument("--in", dest="delay", default="")
    oa.add_argument("--expires-in", dest="expires_in", default="")
    oa.add_argument("--workspace", choices=("repo", "isolated", "worktree"), default=None)
    oa.add_argument("--now", action="store_true")
    oa.add_argument("--retry-on-interrupt", action="store_true")

    ol = _add(once_sub, "list", "List one-shot jobs", _cmd_once)
    ol.add_argument("--repo-id", default="")
    ol.add_argument("--all", action="store_true")

    oc = _add(once_sub, "cancel", "Cancel a pending one-shot job", _cmd_once)
    oc.add_argument("--id", required=True)

    p_tick = _add(sub, "tick", "Run one cron + oneshot tick across registered repos", _cmd_tick)
    p_tick.add_argument("--window", type=int, default=5)
    p_tick.add_argument("--sync", action="store_true", help="Run due tasks inline instead of detached workers")

    _add(sub, "gc", "Prune expired run directories and SQLite history", _cmd_gc)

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
    except ConfigError as exc:
        _emit({"ok": False, "error": str(exc)}, bool(getattr(args, "json", False)))
        return 2
    except Exception as exc:
        return _emit({"ok": False, "error": str(exc)}, bool(getattr(args, "json", False)))


if __name__ == "__main__":
    raise SystemExit(main())

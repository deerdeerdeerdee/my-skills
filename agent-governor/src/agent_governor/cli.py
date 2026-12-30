"""Unified CLI entrypoint for `agent-governor` / `agov`."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from .audit import audit_repo, doctor_repo
from .compiler import compile_index, load_or_compile_index
from .config import MANIFEST_REL, load_config, resolve_repo_root, scaffold_governor_yaml, to_posix
from .hooks import handle_hook, mark_agov_find_called, sync_host_hooks
from .host_adapters import DSH_DEFAULT_PROFILES, sync_dsh_plugin
from .receipts import compute_content_hash, gc_receipts, hash_directory_tree, hash_file, issue_receipt, list_receipts, verify_receipt
from .router import check_tool_bypass, find_capabilities, route_path_trigger, route_task_prefetch, route_turn_intent
from .telemetry import build_telemetry_report, record_miss, record_usage


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _emit(data: Any, *, as_json: bool = True) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2 if as_json else None))


def _cmd_init(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo).expanduser().resolve() if args.repo else resolve_repo_root()
    manifest = repo_root / MANIFEST_REL
    manifest.parent.mkdir(parents=True, exist_ok=True)
    created_manifest = False
    if not manifest.is_file() or args.force:
        manifest.write_text(scaffold_governor_yaml(args.id or repo_root.name, args.name or ""), encoding="utf-8")
        created_manifest = True
    gi = repo_root / ".gitignore"
    entries = (".agent-governor/state/", ".codex/")
    gi_updated = False
    if gi.is_file():
        txt = gi.read_text(encoding="utf-8-sig", errors="replace")
        missing = [e for e in entries if e not in txt]
        if missing:
            gi.write_text(txt.rstrip() + "\n" + "\n".join(missing) + "\n", encoding="utf-8", newline="\n")
            gi_updated = True
    else:
        gi.write_text("\n".join(entries) + "\n", encoding="utf-8", newline="\n")
        gi_updated = True
    cfg = load_config(repo_root)
    sync_res = sync_host_hooks(cfg, write_agy=True, write_claude=True, write_codex=True)
    idx = compile_index(cfg, include_global_skills=not args.no_global_skills)
    _emit({"ok": True, "repo_root": to_posix(repo_root), "manifest_path": to_posix(manifest), "created_manifest": created_manifest, "gitignore_updated": gi_updated, "hooks_written": sync_res["written"], "index_counts": idx["counts"]})
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    cfg = load_config(args.repo, state_dir_override=args.state_dir)
    sync_res = sync_host_hooks(cfg, write_agy=not args.skip_agy, write_claude=not args.skip_claude, write_codex=not args.skip_codex)
    idx = compile_index(cfg, include_global_skills=not args.no_global_skills)
    _emit({"ok": True, "project_id": cfg.project_id, "hooks_written": sync_res["written"], "index_counts": idx["counts"], "fingerprint": idx["fingerprint"][:16]})
    return 0


def _cmd_sync_dsh(args: argparse.Namespace) -> int:
    profs = tuple(p.strip() for p in (args.profiles or "").split(",") if p.strip()) or DSH_DEFAULT_PROFILES
    home_override = Path(args.home_dir).expanduser().resolve() if args.home_dir else None
    res = sync_dsh_plugin(profiles=profs, plugin_dir=args.plugin_dir or None, home_dir=home_override, dry_run=bool(args.dry_run))
    _emit(res)
    return 0 if res.get("ok") else 1


def _cmd_doctor(args: argparse.Namespace) -> int:
    home_override = Path(args.home_dir).expanduser().resolve() if args.home_dir else None
    rep = doctor_repo(load_config(args.repo, state_dir_override=args.state_dir), home_dir=home_override)
    _emit(rep)
    return 0 if rep["ok"] else 1


def _cmd_compile(args: argparse.Namespace) -> int:
    cfg = load_config(args.repo, state_dir_override=args.state_dir)
    idx = compile_index(cfg, include_global_skills=not args.no_global_skills, probe_binaries=bool(args.probe_binaries))
    _emit({"ok": True, "project_id": cfg.project_id, "active_stage": idx["active_stage"], "fingerprint": idx["fingerprint"], "counts": idx["counts"]})
    return 0


def _cmd_find(args: argparse.Namespace) -> int:
    cfg = load_config(args.repo, state_dir_override=args.state_dir, allow_missing=True)
    idx = load_or_compile_index(cfg, include_global_skills=not args.no_global_skills)
    mark_agov_find_called(cfg, query=args.query)
    _emit(find_capabilities(idx, args.query, cfg=cfg, top_k=args.top, domain=args.domain, enforcement=args.enforcement))
    return 0


def _cmd_route(args: argparse.Namespace) -> int:
    cfg = load_config(args.repo, state_dir_override=args.state_dir)
    idx = load_or_compile_index(cfg, include_global_skills=not args.no_global_skills)
    mode = args.mode
    if mode == "turn_intent":
        res = route_turn_intent(cfg, idx, args.text)
    elif mode == "path_trigger":
        res = route_path_trigger(cfg, idx, args.path, operation=args.operation or "read")
    elif mode == "task_prefetch":
        trigs = [x.strip() for x in (args.triggers or "").split(",") if x.strip()]
        res = route_task_prefetch(cfg, idx, task_id=args.task_id, domain=args.domain, workflow_stage=args.workflow_stage, triggers=trigs, track_id=args.track_id, market=args.market, workspace_mode=args.workspace_mode, max_bytes=args.max_bytes)
    elif mode == "check_bypass":
        res = check_tool_bypass(cfg, args.tool_name, json.loads(args.tool_args_json) if args.tool_args_json else {})
    else:
        from .hooks import _run_session_start_brief
        brief = _run_session_start_brief(cfg)
        res = {"ok": True, "mode": "session_start", "inject_text": brief, "bytes": len(brief.encode("utf-8"))}
    _emit(res)
    return 0


def _resolve_cli_hash(args: argparse.Namespace) -> str:
    if args.content_hash:
        return args.content_hash
    if args.hash_file:
        return hash_file(args.hash_file)
    if args.hash_dir:
        return hash_directory_tree(args.hash_dir)
    return compute_content_hash(args.hash_text) if args.hash_text else ""


def _cmd_receipt(args: argparse.Namespace) -> int:
    cfg = load_config(args.repo, state_dir_override=args.state_dir)
    act = args.receipt_cmd
    if act == "issue":
        meta = json.loads(args.meta_json) if args.meta_json else {}
        _emit(issue_receipt(cfg.receipt_db, gate_kind=args.kind, subject_key=args.subject, content_hash=_resolve_cli_hash(args), verdict=args.verdict, issuer=args.issuer, caller_mode=args.caller_mode, ttl_hours=args.ttl_hours, meta=meta))
        return 0
    if act == "verify":
        ctx = json.loads(args.context_json) if args.context_json else {}
        res = verify_receipt(cfg, rule_id=args.rule, subject_key=args.subject, content_hash=_resolve_cli_hash(args), context=ctx, emergency_override=bool(args.emergency_override), override_reason=args.override_reason, caller_mode=args.caller_mode)
        _emit(res)
        return 0 if res.get("ok") else 1
    if act == "list":
        rows = list_receipts(cfg.receipt_db, gate_kind=args.kind, subject_key=args.subject, active_only=not args.all, limit=args.limit)
        _emit({"ok": True, "count": len(rows), "receipts": rows})
        return 0
    if act == "gc":
        _emit(gc_receipts(cfg.receipt_db, keep_expired_days=args.keep_days))
        return 0
    return 2


def _cmd_hook(args: argparse.Namespace) -> int:
    raw_stdin = sys.stdin.read() if not sys.stdin.isatty() else "{}"
    try:
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if args.host == "agy" and args.event == "PreInvocation" and int(payload.get("invocationNum", 0) or 0) != 0:
        print("{}")
        return 0
    ws_roots = payload.get("workspacePaths") or payload.get("workspace_roots") or []
    first_root = ws_roots[0] if isinstance(ws_roots, list) and ws_roots else ""
    repo_hint = args.repo or payload.get("workspace_cwd") or payload.get("cwd") or first_root or None
    try:
        cfg = load_config(repo_hint, state_dir_override=args.state_dir)
    except Exception:
        print("{}")
        return 0
    out = handle_hook(cfg, host=args.host, event=args.event, payload=payload)
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    cfg = load_config(args.repo, state_dir_override=args.state_dir)
    rep = audit_repo(cfg, check_routing_eval=not args.skip_routing_eval, include_global_skills=bool(args.include_global_skills))
    _emit(rep, as_json=True)
    return 0 if rep["ok"] else 1


def _cmd_telemetry(args: argparse.Namespace) -> int:
    cfg = load_config(args.repo, state_dir_override=args.state_dir)
    if args.tel_cmd == "record-usage":
        _emit(record_usage(cfg, capability_id=args.capability_id, caller_mode=args.caller_mode, host=args.host, ok=not args.failed), as_json=True)
        return 0
    if args.tel_cmd == "record-miss":
        _emit(record_miss(cfg, miss_type=args.miss_type, rule_id=args.rule_id, mode=args.mode, host=args.host, caller_mode=args.caller_mode, subject=args.subject, reason=args.reason), as_json=True)
        return 0
    _emit(build_telemetry_report(cfg, load_or_compile_index(cfg, include_global_skills=False), days=args.days), as_json=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agov", description="Cross-repo, cross-host agent capability governance CLI.")
    sub = p.add_subparsers(dest="cmd", required=True)

    def _add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--repo", default="", help="Repository root path (defaults to cwd walk-up)")
        sp.add_argument("--state-dir", default="", help="Optional state directory override")
        sp.add_argument("--json", action="store_true", help="Emit structured JSON (default)")

    p_init = sub.add_parser("init", help="Scaffold .agent-governor/governor.yaml and host hooks in a repo")
    _add_common(p_init)
    p_init.add_argument("--id", default="", help="Project ID")
    p_init.add_argument("--name", default="", help="Project display name")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing governor.yaml")
    p_init.add_argument("--no-global-skills", action="store_true")
    p_init.set_defaults(func=_cmd_init)

    p_sync = sub.add_parser("sync", help="Recompile index and render repo-scoped host hooks (agy, claude, codex)")
    _add_common(p_sync)
    p_sync.add_argument("--skip-agy", action="store_true")
    p_sync.add_argument("--skip-claude", action="store_true")
    p_sync.add_argument("--skip-codex", action="store_true")
    p_sync.add_argument("--no-global-skills", action="store_true")
    p_sync.set_defaults(func=_cmd_sync)

    p_sdsh = sub.add_parser("sync-dsh", help="Install/sync the DSH Cordis governance plugin across DSH profiles via official CLI")
    p_sdsh.add_argument("--profiles", default=",".join(DSH_DEFAULT_PROFILES), help="Comma-separated DSH profile names")
    p_sdsh.add_argument("--plugin-dir", default="", help="Optional path to adapters/dsh plugin directory")
    p_sdsh.add_argument("--home-dir", default="", help="Optional home directory override (for isolated testing)")
    p_sdsh.add_argument("--dry-run", action="store_true", help="Print planned commands without modifying DSH profiles")
    p_sdsh.add_argument("--json", action="store_true", help="Emit structured JSON (default)")
    p_sdsh.set_defaults(func=_cmd_sync_dsh)

    p_doc = sub.add_parser("doctor", help="Audit 4-host CLIs, hooks, skills parity, and index health")
    _add_common(p_doc)
    p_doc.add_argument("--home-dir", default="", help="Optional home directory override (for isolated testing)")
    p_doc.set_defaults(func=_cmd_doctor)

    p_comp = sub.add_parser("compile", help="Force recompile capability graph index")
    _add_common(p_comp)
    p_comp.add_argument("--no-global-skills", action="store_true")
    p_comp.add_argument("--probe-binaries", action="store_true")
    p_comp.set_defaults(func=_cmd_compile)

    p_find = sub.add_parser("find", help="0-Token capability discovery across scripts, skills, playbooks, and CLIs")
    p_find.add_argument("query", help="Natural-language intent or keyword")
    _add_common(p_find)
    p_find.add_argument("--top", type=int, default=5)
    p_find.add_argument("--domain", default="")
    p_find.add_argument("--enforcement", default="")
    p_find.add_argument("--no-global-skills", action="store_true")
    p_find.set_defaults(func=_cmd_find)

    p_rt = sub.add_parser("route", help="Run deterministic context routing")
    _add_common(p_rt)
    p_rt.add_argument("--mode", required=True, choices=("session_start", "turn_intent", "path_trigger", "task_prefetch", "check_bypass"))
    for flg in ("--text", "--path", "--operation", "--task-id", "--domain", "--workflow-stage", "--triggers", "--track-id", "--market", "--tool-name", "--tool-args-json"):
        p_rt.add_argument(flg, default="")
    p_rt.add_argument("--workspace-mode", default="repo")
    p_rt.add_argument("--max-bytes", type=int, default=1500)
    p_rt.add_argument("--no-global-skills", action="store_true")
    p_rt.set_defaults(func=_cmd_route)

    p_rc = sub.add_parser("receipt", help="Issue, verify, list, or GC fail-closed Class A receipts")
    rc_sub = p_rc.add_subparsers(dest="receipt_cmd", required=True)

    def _add_hash_flags(sp: argparse.ArgumentParser) -> None:
        for hflg in ("--content-hash", "--hash-file", "--hash-dir", "--hash-text", "--caller-mode"):
            sp.add_argument(hflg, default="")

    rc_is = rc_sub.add_parser("issue")
    _add_common(rc_is)
    rc_is.add_argument("--kind", required=True)
    rc_is.add_argument("--subject", required=True)
    _add_hash_flags(rc_is)
    rc_is.add_argument("--verdict", default="pass")
    rc_is.add_argument("--issuer", default="")
    rc_is.add_argument("--ttl-hours", type=float, default=72.0)
    rc_is.add_argument("--meta-json", default="")
    rc_is.set_defaults(func=_cmd_receipt)

    rc_vf = rc_sub.add_parser("verify")
    _add_common(rc_vf)
    rc_vf.add_argument("--rule", required=True)
    rc_vf.add_argument("--subject", required=True)
    _add_hash_flags(rc_vf)
    rc_vf.add_argument("--context-json", default="")
    rc_vf.add_argument("--emergency-override", action="store_true")
    rc_vf.add_argument("--override-reason", default="")
    rc_vf.set_defaults(func=_cmd_receipt)

    rc_ls = rc_sub.add_parser("list")
    _add_common(rc_ls)
    rc_ls.add_argument("--kind", default="")
    rc_ls.add_argument("--subject", default="")
    rc_ls.add_argument("--all", action="store_true")
    rc_ls.add_argument("--limit", type=int, default=50)
    rc_ls.set_defaults(func=_cmd_receipt)

    rc_gc = rc_sub.add_parser("gc")
    _add_common(rc_gc)
    rc_gc.add_argument("--keep-days", type=int, default=30)
    rc_gc.set_defaults(func=_cmd_receipt)

    p_hk = sub.add_parser("hook", help="Host hook protocol entrypoint (reads stdin JSON)")
    p_hk.add_argument("host", choices=("agy", "claude", "codex", "dsh"))
    p_hk.add_argument("event", choices=("SessionStart", "PreInvocation", "UserPromptSubmit", "PreStep", "PreToolUse", "PostToolUse", "Stop"))
    p_hk.add_argument("--repo", default="")
    p_hk.add_argument("--state-dir", default="")
    p_hk.set_defaults(func=_cmd_hook)

    p_au = sub.add_parser("audit", help="Audit capability registry, hooks, dangling refs, and routing evals")
    _add_common(p_au)
    p_au.add_argument("--skip-routing-eval", action="store_true")
    p_au.add_argument("--include-global-skills", action="store_true")
    p_au.set_defaults(func=_cmd_audit)

    p_tl = sub.add_parser("telemetry", help="Record or report usage and miss telemetry")
    tl_sub = p_tl.add_subparsers(dest="tel_cmd", required=True)
    tl_rep = tl_sub.add_parser("report")
    _add_common(tl_rep)
    tl_rep.add_argument("--days", type=int, default=30)
    tl_rep.set_defaults(func=_cmd_telemetry)

    tl_u = tl_sub.add_parser("record-usage")
    _add_common(tl_u)
    tl_u.add_argument("--capability-id", required=True)
    tl_u.add_argument("--caller-mode", default="interactive")
    tl_u.add_argument("--host", default="")
    tl_u.add_argument("--failed", action="store_true")
    tl_u.set_defaults(func=_cmd_telemetry)

    tl_m = tl_sub.add_parser("record-miss")
    _add_common(tl_m)
    tl_m.add_argument("--miss-type", required=True)
    tl_m.add_argument("--rule-id", required=True)
    tl_m.add_argument("--mode", default="warn_only")
    tl_m.add_argument("--host", default="")
    tl_m.add_argument("--caller-mode", default="interactive")
    tl_m.add_argument("--subject", default="")
    tl_m.add_argument("--reason", default="")
    tl_m.set_defaults(func=_cmd_telemetry)

    return p


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    eff_argv = sys.argv[1:] if argv is None else list(argv)
    if eff_argv[:3] == ["hook", "agy", "PreInvocation"]:
        class _FastNs:
            host = "agy"
            event = "PreInvocation"
            repo = eff_argv[eff_argv.index("--repo") + 1] if "--repo" in eff_argv and eff_argv.index("--repo") + 1 < len(eff_argv) else ""
            state_dir = eff_argv[eff_argv.index("--state-dir") + 1] if "--state-dir" in eff_argv and eff_argv.index("--state-dir") + 1 < len(eff_argv) else ""
        return _cmd_hook(_FastNs())  # type: ignore[arg-type]
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

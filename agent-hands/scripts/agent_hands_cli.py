"""CLI entry point for agent-hands v2.1 (alias: ahands)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import agent_hands_pkg as pkg  # noqa: E402
from agent_hands_pkg.commit_gate import CommitGate, evaluate_pre_tool_use_guard  # noqa: E402
from agent_hands_pkg.config import config_path, default_config, detect_os_name, load_config, save_config  # noqa: E402
from agent_hands_pkg.detect import build_doctor_report, build_probe_report, detect_cli_tools, detect_system_browsers  # noqa: E402
from agent_hands_pkg.ego_profiler import probe_driver_capability_matrix, probe_ego_readonly_spaces, sample_process_memory  # noqa: E402
from agent_hands_pkg.events_bus import NotificationBus  # noqa: E402
from agent_hands_pkg.fencing import SurfaceFencer, create_production_fencer  # noqa: E402
from agent_hands_pkg.host_sync import ALL_HOSTS, backup_v1_state, restore_v1_backup, sync_hosts  # noqa: E402
from agent_hands_pkg.launcher import close_warm_window, open_warm_window  # noqa: E402
from agent_hands_pkg.mcp_server import estimate_schema_tokens, serve_stdio  # noqa: E402
from agent_hands_pkg.profiles import list_chrome_profiles  # noqa: E402
from agent_hands_pkg.router import resolve_identity_route, resolve_route  # noqa: E402
from agent_hands_pkg.state_store import HandsStateStore  # noqa: E402
from agent_hands_pkg.win_health import get_commit_free_info  # noqa: E402


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _parse_allow_list(values: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in values or []:
        for tok in str(raw).split(","):
            t = tok.strip()
            if t and t not in out:
                out.append(t)
    return out


def _cmd_init(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    norm_os = detect_os_name()
    cfg = default_config(os_name=norm_os)
    cfg["system_browsers"] = detect_system_browsers(os_name=norm_os)
    tools = detect_cli_tools()

    discovered = list_chrome_profiles(os_name=norm_os)
    discovered_dirs = [p["dir"] for p in discovered]
    requested_allow = _parse_allow_list(args.allow_profile)
    if requested_allow:
        allowed = requested_allow
    elif "Default" in discovered_dirs:
        allowed = ["Default"]
    elif discovered_dirs:
        allowed = [discovered_dirs[0]]
    else:
        allowed = []

    forbidden = [d for d in discovered_dirs if d not in allowed]
    cfg["warm_profiles"] = {
        "browser": "chrome",
        "allowed": allowed,
        "default_dir": allowed[0] if allowed else "",
        "forbidden": forbidden,
        "max_tabs_per_gate_window": int(args.max_tabs),
        "allow_headless_readonly_fallback": False,
        "headless_lock_scope": "resource:warm-chrome",
        "auto_close_window": True,
    }

    if args.account_im_provider:
        im_prov = args.account_im_provider
    else:
        im_prov = "ego-lite" if tools.get("ego-browser") else "chrome-profile"
    cfg["account_im"] = {
        "provider": im_prov,
        "fallback_provider": "chrome-profile",
        "ego_space_id": int(args.ego_space_id),
        "chrome_profile_dir": args.im_chrome_profile or "",
        "lock_scope": "resource:account-im",
    }

    if tools.get("agent-browser"):
        cfg["headless"]["engine"] = "agent-browser"

    out_path = save_config(cfg, home_dir=home_dir)
    res = {
        "ok": True,
        "config_path": str(out_path),
        "os": norm_os,
        "allowed_profiles": allowed,
        "forbidden_profiles": forbidden,
        "account_im_provider": im_prov,
        "system_browsers": cfg["system_browsers"],
    }
    _emit(res, args.json)
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    cfg = load_config(home_dir=home_dir)
    report = build_doctor_report(cfg)
    report["commit_free"] = get_commit_free_info()
    report["mcp_schema_tokens_est"] = estimate_schema_tokens()
    _emit(report, args.json)
    return 0 if report.get("ok") else 1


def _cmd_probe(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    cfg = load_config(home_dir=home_dir)
    report = build_probe_report(cfg)
    report["commit_free"] = get_commit_free_info()
    _emit({"ok": True, "config_path": str(config_path(home_dir)), **report}, args.json)
    return 0


def _cmd_profiles(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    cfg = load_config(home_dir=home_dir)
    rows = list_chrome_profiles(config=cfg)
    _emit({"ok": True, "profiles": rows, "count": len(rows)}, args.json)
    return 0


def _cmd_route(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    cfg = load_config(home_dir=home_dir)
    probe = build_probe_report(cfg)
    try:
        if args.identity:
            store = HandsStateStore(home_dir=home_dir)
            res = resolve_identity_route(
                args.identity,
                effect=args.effect,
                mode=args.mode,
                config=cfg,
                probe=probe,
                store=store,
            )
            _emit(res, args.json)
            return 0 if res.get("ok") else 2
        res = resolve_route(args.cap, mode=args.mode, config=cfg, probe=probe)
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)}, args.json)
        return 2
    _emit({"ok": True, **res}, args.json)
    return 0


def _cmd_open_warm(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    cfg = load_config(home_dir=home_dir)
    try:
        res = open_warm_window(
            list(args.urls),
            profile_dir=args.profile or "",
            config=cfg,
            home_dir=home_dir,
            dry_run=bool(args.dry_run),
            background=bool(args.background),
        )
    except (PermissionError, ValueError, FileNotFoundError, RuntimeError) as exc:
        _emit({"ok": False, "error": str(exc)}, args.json)
        return 2
    _emit(res, args.json)
    return 0


def _cmd_close_window(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    require_managed = not bool(getattr(args, "allow_unmanaged", False))
    store = HandsStateStore(home_dir=home_dir) if require_managed else None
    try:
        res = close_warm_window(
            int(args.window_id),
            dry_run=bool(args.dry_run),
            store=store,
            require_managed=require_managed,
        )
    except (PermissionError, ValueError, RuntimeError) as exc:
        _emit({"ok": False, "error": str(exc)}, args.json)
        return 2
    _emit(res, args.json)
    return 0


def _cmd_set_warm_policy(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    cfg = load_config(home_dir=home_dir)
    wp = cfg.setdefault("warm_profiles", {})
    if args.allow_headless_readonly is not None:
        wp["allow_headless_readonly_fallback"] = bool(args.allow_headless_readonly)
    if args.auto_close is not None:
        wp["auto_close_window"] = bool(args.auto_close)
    if args.lock_scope:
        wp["headless_lock_scope"] = str(args.lock_scope).strip()
    out_path = save_config(cfg, home_dir=home_dir)
    _emit({"ok": True, "config_path": str(out_path), "warm_profiles": wp}, args.json)
    return 0


def _cmd_lease(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    store = HandsStateStore(home_dir=home_dir)
    fencer = create_production_fencer(store, home_dir=home_dir)
    op = args.lease_cmd
    if op == "acquire":
        res = fencer.acquire_surface(
            args.surface,
            project_id=args.project_id,
            holder_host=args.host,
            allowed_effect=args.effect,
            ttl_seconds=int(args.ttl),
            requires_new_chromium=bool(args.requires_new_chromium),
        )
    elif op == "delegate":
        res = store.delegate_ticket(args.parent_ticket, allowed_effect=args.effect)
    elif op == "pulse":
        res = store.pulse_ticket(args.ticket_id, extend_seconds=int(args.ttl))
    elif op == "release":
        res = fencer.release_ticket_with_cleanup(args.ticket_id)
    elif op == "status":
        res = {
            "ok": True,
            "surfaces": store.list_surface_leases(),
            "commit_free": get_commit_free_info(),
        }
    else:
        res = {"ok": False, "error": f"Unknown lease command: {op}"}
    _emit(res, args.json)
    return 0 if res.get("ok") else 2


def _cmd_events(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    cfg = load_config(home_dir=home_dir)
    store = HandsStateStore(home_dir=home_dir)
    wpn_p = Path(args.db_path) if getattr(args, "db_path", "") else None
    bus = NotificationBus(store=store, config=cfg, wpn_db_path=wpn_p)
    if args.events_cmd == "poll":
        res = bus.poll_events(
            args.consumer,
            limit=int(args.limit),
            include_recent_minutes=args.include_recent_minutes,
        )
    elif args.events_cmd == "ack":
        res = bus.ack_events(args.consumer, list(args.event_ids))
    else:
        res = {"ok": False, "error": f"Unknown events command: {args.events_cmd}"}
    _emit(res, args.json)
    return 0 if res.get("ok") else 2


def _cmd_commit(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    store = HandsStateStore(home_dir=home_dir)
    gate = CommitGate(store)
    if args.commit_cmd == "status":
        act = store.get_action_by_idempotency_key(args.idempotency_key)
        res = {"ok": act is not None, "action": act}
    elif args.commit_cmd == "resolve":
        res = gate.resolve_unresolved_action(
            idempotency_key=args.idempotency_key,
            human_decision=args.decision,
            operator=args.operator,
            note=args.note,
        )
    else:
        res = {"ok": False, "error": f"Unknown commit command: {args.commit_cmd}"}
    _emit(res, args.json)
    return 0 if res.get("ok") else 2


def _cmd_hook(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    store = HandsStateStore(home_dir=home_dir)
    raw = args.payload_json or ("" if sys.stdin.isatty() else sys.stdin.read())
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {"tool_input": raw}
    eff_ticket = str(payload.get("ticket_id") or args.ticket_id or os.environ.get("AHANDS_TICKET") or "").strip()
    res = evaluate_pre_tool_use_guard(
        tool_name=str(payload.get("tool_name") or args.tool_name or ""),
        tool_input=payload.get("tool_input") if "tool_input" in payload else payload,
        store=store,
        ticket_id=eff_ticket,
        commit_token=str(payload.get("commit_token") or ""),
        protected_surface=bool(payload.get("protected_surface") or args.protected_surface),
    )
    if res.get("decision") == "allow":
        _emit(res, True)
        return 0
    reason = str(res.get("reason") or "Blocked by agent-hands PreToolUse guard")
    out_payload = {
        **res,
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
    }
    _emit(out_payload, True)
    print(reason, file=sys.stderr)
    return 2


def _cmd_diag(args: argparse.Namespace) -> int:
    if args.diag_cmd == "ego-memory":
        res = sample_process_memory()
        if args.probe_spaces:
            res["ego_spaces"] = probe_ego_readonly_spaces()
        _emit(res, args.json)
        return 0
    if args.diag_cmd == "driver-matrix":
        res = probe_driver_capability_matrix()
        _emit(res, args.json)
        return 0
    if args.diag_cmd == "commit-free":
        _emit({"ok": True, **get_commit_free_info()}, args.json)
        return 0
    return 2


def _cmd_mcp(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    return serve_stdio(home_dir=home_dir)


def _cmd_sync_hosts(args: argparse.Namespace) -> int:
    hosts = list(ALL_HOSTS) if args.all else _parse_allow_list(args.hosts) or list(ALL_HOSTS)
    res = sync_hosts(
        hosts=hosts,
        user_home=Path(args.user_home) if args.user_home else None,
        hands_home=Path(args.home) if args.home else None,
        repo_root=Path(args.repo_root) if args.repo_root else None,
        binary_path=args.binary or "",
        backup_dir=Path(args.backup_dir) if args.backup_dir else None,
        include_repo_hooks=bool(args.include_repo_hooks),
        dry_run=bool(args.dry_run),
    )
    _emit(res, args.json)
    return 0 if res.get("ok") else 2


def _cmd_backup(args: argparse.Namespace) -> int:
    res = backup_v1_state(
        Path(args.backup_dir),
        user_home=Path(args.user_home) if args.user_home else None,
        hands_home=Path(args.home) if args.home else None,
    )
    _emit(res, args.json)
    return 0 if res.get("ok") else 2


def _cmd_restore(args: argparse.Namespace) -> int:
    res = restore_v1_backup(Path(args.backup_dir), dry_run=bool(args.dry_run))
    _emit(res, args.json)
    return 0 if res.get("ok") else 2


def _cmd_cooldown(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    store = HandsStateStore(home_dir=home_dir)
    if args.cooldown_cmd == "check":
        res = store.check_cooldown(args.account)
    elif args.cooldown_cmd == "set":
        res = store.record_cooldown(args.account, cooldown_seconds=int(args.seconds), last_action_id=args.action_id or "")
    else:
        res = {"ok": False, "error": f"Unknown cooldown command: {args.cooldown_cmd}"}
    _emit(res, args.json)
    return 0 if res.get("ok") else 2


def _cmd_account(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    store = HandsStateStore(home_dir=home_dir)
    if args.account_cmd == "list":
        res = {"ok": True, "accounts": store.list_account_bindings()}
    elif args.account_cmd == "bind":
        domains = _parse_allow_list(getattr(args, "allowed_domain", []))
        binding = store.upsert_account_binding(
            args.account,
            provider=args.provider,
            container_ref=args.container_ref,
            driver=args.driver,
            surface_key=getattr(args, "surface_key", "") or "",
            expected_identity_hint=args.identity_hint or "",
            verified_identity=args.verified_identity or "",
            identity_confidence="verified" if args.verified_identity else "unverified",
            allowed_domains=domains,
            allow_unattended_write=bool(getattr(args, "allow_unattended_write", False)),
        )
        res = {"ok": True, **binding}
    elif args.account_cmd == "begin-cutover":
        res = store.begin_account_cutover(args.account)
    else:
        res = {"ok": False, "error": f"Unknown account command: {args.account_cmd}"}
    _emit(res, args.json)
    return 0 if res.get("ok") else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-hands",
        description="Zero-dependency cross-agent browser, desktop, state-lease, commit-gate, and notification kernel.",
    )
    parser.add_argument("--version", action="version", version=f"agent-hands {pkg.__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Detect local browsers/profiles and write config.json")
    p_init.add_argument("--allow-profile", action="append", default=[])
    p_init.add_argument("--account-im-provider", choices=("ego-lite", "chrome-profile"), default="")
    p_init.add_argument("--im-chrome-profile", default="")
    p_init.add_argument("--ego-space-id", type=int, default=1)
    p_init.add_argument("--max-tabs", type=int, default=5)
    p_init.add_argument("--home", default="")
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=_cmd_init)

    for name, help_txt, fn in (
        ("doctor", "Read-only L0/L1/L2 health check and CommitFree status", _cmd_doctor),
        ("probe", "Fast probe of installed browsers, CLI tools, and profiles", _cmd_probe),
        ("profiles", "List Chrome profiles with allowlist policy labels (read-only)", _cmd_profiles),
    ):
        p = sub.add_parser(name, help=help_txt)
        p.add_argument("--home", default="")
        p.add_argument("--json", action="store_true")
        p.set_defaults(func=fn)

    p_route = sub.add_parser("route", help="Resolve v1 capability route OR v2 identity+effect+mode route")
    p_route.add_argument("--cap", default="", choices=("",) + pkg.CAPABILITIES)
    p_route.add_argument("--identity", default="")
    p_route.add_argument("--effect", default="read", choices=pkg.EFFECTS)
    p_route.add_argument("--mode", default="interactive")
    p_route.add_argument("--home", default="")
    p_route.add_argument("--json", action="store_true")
    p_route.set_defaults(func=_cmd_route)

    p_open = sub.add_parser("open-warm", help="Open URLs in a detached new window of an allowlisted warm Chrome profile")
    p_open.add_argument("--profile", default="")
    p_open.add_argument("--urls", nargs="+", required=True)
    p_open.add_argument("--background", action="store_true")
    p_open.add_argument("--dry-run", action="store_true")
    p_open.add_argument("--home", default="")
    p_open.add_argument("--json", action="store_true")
    p_open.set_defaults(func=_cmd_open_warm)

    p_close = sub.add_parser("close-window", help="Close ONLY one exact managed Chromium window_id (blocks unmanaged windows by default)")
    p_close.add_argument("--window-id", type=int, required=True)
    p_close.add_argument("--require-managed", action="store_true", help="Compatibility flag (managed ledger check is enabled by default)")
    p_close.add_argument("--allow-unmanaged", action="store_true", help="Explicitly bypass managed_resources check (opt-in only)")
    p_close.add_argument("--dry-run", action="store_true")
    p_close.add_argument("--home", default="")
    p_close.add_argument("--json", action="store_true")
    p_close.set_defaults(func=_cmd_close_window)

    p_pol = sub.add_parser("set-warm-policy", help="Toggle opt-in Tier-3 read-only warm Chrome fallback policy")
    p_pol.add_argument("--allow-headless-readonly", dest="allow_headless_readonly", action="store_true", default=None)
    p_pol.add_argument("--no-headless-readonly", dest="allow_headless_readonly", action="store_false")
    p_pol.add_argument("--auto-close", dest="auto_close", action="store_true", default=None)
    p_pol.add_argument("--no-auto-close", dest="auto_close", action="store_false")
    p_pol.add_argument("--lock-scope", default="")
    p_pol.add_argument("--home", default="")
    p_pol.add_argument("--json", action="store_true")
    p_pol.set_defaults(func=_cmd_set_warm_policy)

    # v2 lease subcommands
    p_lease = sub.add_parser("lease", help="Manage fenced surface leases and delegated tickets")
    lsub = p_lease.add_subparsers(dest="lease_cmd", required=True)
    p_la = lsub.add_parser("acquire")
    p_la.add_argument("--surface", required=True)
    p_la.add_argument("--project-id", required=True)
    p_la.add_argument("--host", default="cli")
    p_la.add_argument("--effect", default="read", choices=pkg.EFFECTS)
    p_la.add_argument("--ttl", type=int, default=180)
    p_la.add_argument("--requires-new-chromium", action="store_true")
    p_la.add_argument("--home", default="")
    p_la.add_argument("--json", action="store_true")
    p_la.set_defaults(func=_cmd_lease)

    p_ld = lsub.add_parser("delegate")
    p_ld.add_argument("--parent-ticket", required=True)
    p_ld.add_argument("--effect", default="read", choices=pkg.EFFECTS)
    p_ld.add_argument("--home", default="")
    p_ld.add_argument("--json", action="store_true")
    p_ld.set_defaults(func=_cmd_lease)

    p_lp = lsub.add_parser("pulse")
    p_lp.add_argument("--ticket-id", required=True)
    p_lp.add_argument("--ttl", type=int, default=180)
    p_lp.add_argument("--home", default="")
    p_lp.add_argument("--json", action="store_true")
    p_lp.set_defaults(func=_cmd_lease)

    p_lr = lsub.add_parser("release")
    p_lr.add_argument("--ticket-id", required=True)
    p_lr.add_argument("--home", default="")
    p_lr.add_argument("--json", action="store_true")
    p_lr.set_defaults(func=_cmd_lease)

    p_ls = lsub.add_parser("status")
    p_ls.add_argument("--home", default="")
    p_ls.add_argument("--json", action="store_true")
    p_ls.set_defaults(func=_cmd_lease)

    # v2 events bus subcommands
    p_ev = sub.add_parser("events", help="Lock-free Persist-Then-ACK notification bus")
    esub = p_ev.add_subparsers(dest="events_cmd", required=True)
    p_ep = esub.add_parser("poll")
    p_ep.add_argument("--consumer", required=True)
    p_ep.add_argument("--limit", type=int, default=50)
    p_ep.add_argument("--db-path", default="")
    p_ep.add_argument("--include-recent-minutes", type=int, default=None)
    p_ep.add_argument("--home", default="")
    p_ep.add_argument("--json", action="store_true")
    p_ep.set_defaults(func=_cmd_events)

    p_ea = esub.add_parser("ack")
    p_ea.add_argument("--consumer", required=True)
    p_ea.add_argument("event_ids", nargs="+")
    p_ea.add_argument("--home", default="")
    p_ea.add_argument("--json", action="store_true")
    p_ea.set_defaults(func=_cmd_events)

    # v2 commit status/resolve subcommands
    p_cm = sub.add_parser("commit", help="Inspect or resolve hands_commit actions")
    csub = p_cm.add_subparsers(dest="commit_cmd", required=True)
    p_cs = csub.add_parser("status")
    p_cs.add_argument("--idempotency-key", required=True)
    p_cs.add_argument("--home", default="")
    p_cs.add_argument("--json", action="store_true")
    p_cs.set_defaults(func=_cmd_commit)

    p_cr = csub.add_parser("resolve")
    p_cr.add_argument("--idempotency-key", required=True)
    p_cr.add_argument("--decision", required=True, choices=("force_mark_not_performed", "human_confirmed_sent"))
    p_cr.add_argument("--operator", default="boss")
    p_cr.add_argument("--note", default="")
    p_cr.add_argument("--home", default="")
    p_cr.add_argument("--json", action="store_true")
    p_cr.set_defaults(func=_cmd_commit)

    # v2 PreToolUse anti-bypass hook
    p_hk = sub.add_parser("hook", help="PreToolUse anti-bypass guard evaluator")
    hsub = p_hk.add_subparsers(dest="hook_cmd", required=True)
    p_hpre = hsub.add_parser("pre-tool-use")
    p_hpre.add_argument("--tool-name", default="")
    p_hpre.add_argument("--ticket-id", default="")
    p_hpre.add_argument("--protected-surface", action="store_true")
    p_hpre.add_argument("--payload-json", default="")
    p_hpre.add_argument("--home", default="")
    p_hpre.set_defaults(func=_cmd_hook)

    # v2 diagnostics (Ego memory & driver capability matrix)
    p_dg = sub.add_parser("diag", help="Read-only diagnostics (Ego memory attribution, driver matrix, CommitFree)")
    dsub = p_dg.add_subparsers(dest="diag_cmd", required=True)
    p_de = dsub.add_parser("ego-memory")
    p_de.add_argument("--probe-spaces", action="store_true")
    p_de.add_argument("--json", action="store_true")
    p_de.set_defaults(func=_cmd_diag)

    p_dm = dsub.add_parser("driver-matrix")
    p_dm.add_argument("--json", action="store_true")
    p_dm.set_defaults(func=_cmd_diag)

    p_dc = dsub.add_parser("commit-free")
    p_dc.add_argument("--json", action="store_true")
    p_dc.set_defaults(func=_cmd_diag)

    # v2 stdio Lazy MCP server
    p_mcp = sub.add_parser("mcp", help="Run zero-dependency stdio JSON-RPC 2.0 Lazy MCP server")
    p_mcp.add_argument("--home", default="")
    p_mcp.set_defaults(func=_cmd_mcp)

    # v2.1 four-host sync, v1 backup & rollback
    p_sh = sub.add_parser("sync-hosts", help="Sync agent-hands Lazy MCP across agy/claude/codex/dsh")
    p_sh.add_argument("--all", action="store_true")
    p_sh.add_argument("--hosts", action="append", default=[])
    p_sh.add_argument("--user-home", default="")
    p_sh.add_argument("--home", default="")
    p_sh.add_argument("--repo-root", default="")
    p_sh.add_argument("--binary", default="")
    p_sh.add_argument("--backup-dir", default="")
    p_sh.add_argument("--include-repo-hooks", action="store_true")
    p_sh.add_argument("--dry-run", action="store_true")
    p_sh.add_argument("--json", action="store_true")
    p_sh.set_defaults(func=_cmd_sync_hosts)

    p_bk = sub.add_parser("backup", help="Create read-only SHA-256 snapshot of v1 config and 4-host configs")
    p_bk.add_argument("--backup-dir", required=True)
    p_bk.add_argument("--user-home", default="")
    p_bk.add_argument("--home", default="")
    p_bk.add_argument("--json", action="store_true")
    p_bk.set_defaults(func=_cmd_backup)

    p_rs = sub.add_parser("restore", help="Restore v1 host configs from backup (preserves state.db audit trail)")
    p_rs.add_argument("--backup-dir", required=True)
    p_rs.add_argument("--dry-run", action="store_true")
    p_rs.add_argument("--json", action="store_true")
    p_rs.set_defaults(func=_cmd_restore)

    # v2.1 decoupled channel cooldowns & account bindings
    p_cd = sub.add_parser("cooldown", help="Check or record channel rate-limit cooldowns decoupled from surface lock")
    cdsub = p_cd.add_subparsers(dest="cooldown_cmd", required=True)
    p_cdc = cdsub.add_parser("check")
    p_cdc.add_argument("--account", required=True)
    p_cdc.add_argument("--home", default="")
    p_cdc.add_argument("--json", action="store_true")
    p_cdc.set_defaults(func=_cmd_cooldown)

    p_cds = cdsub.add_parser("set")
    p_cds.add_argument("--account", required=True)
    p_cds.add_argument("--seconds", type=int, required=True)
    p_cds.add_argument("--action-id", default="")
    p_cds.add_argument("--home", default="")
    p_cds.add_argument("--json", action="store_true")
    p_cds.set_defaults(func=_cmd_cooldown)

    p_ac = sub.add_parser("account", help="Inspect or manage account container bindings and cutover state")
    acsub = p_ac.add_subparsers(dest="account_cmd", required=True)
    p_acl = acsub.add_parser("list")
    p_acl.add_argument("--home", default="")
    p_acl.add_argument("--json", action="store_true")
    p_acl.set_defaults(func=_cmd_account)

    p_acb = acsub.add_parser("bind")
    p_acb.add_argument("--account", required=True)
    p_acb.add_argument("--provider", required=True)
    p_acb.add_argument("--container-ref", required=True)
    p_acb.add_argument("--driver", required=True)
    p_acb.add_argument("--surface-key", default="")
    p_acb.add_argument("--identity-hint", default="")
    p_acb.add_argument("--verified-identity", default="")
    p_acb.add_argument("--allowed-domain", action="append", default=[])
    p_acb.add_argument("--allow-unattended-write", action="store_true")
    p_acb.add_argument("--home", default="")
    p_acb.add_argument("--json", action="store_true")
    p_acb.set_defaults(func=_cmd_account)

    p_acc = acsub.add_parser("begin-cutover")
    p_acc.add_argument("--account", required=True)
    p_acc.add_argument("--home", default="")
    p_acc.add_argument("--json", action="store_true")
    p_acc.set_defaults(func=_cmd_account)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

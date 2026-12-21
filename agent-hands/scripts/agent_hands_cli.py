"""CLI entry point for agent-hands (alias: ahands)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import agent_hands_pkg as pkg  # noqa: E402
from agent_hands_pkg.config import config_path, default_config, detect_os_name, load_config, save_config  # noqa: E402
from agent_hands_pkg.detect import build_doctor_report, build_probe_report, detect_cli_tools, detect_system_browsers  # noqa: E402
from agent_hands_pkg.launcher import close_warm_window, open_warm_window  # noqa: E402
from agent_hands_pkg.profiles import list_chrome_profiles  # noqa: E402
from agent_hands_pkg.router import resolve_route  # noqa: E402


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
    _emit(report, args.json)
    return 0 if report.get("ok") else 1


def _cmd_probe(args: argparse.Namespace) -> int:
    home_dir = Path(args.home) if args.home else None
    cfg = load_config(home_dir=home_dir)
    report = build_probe_report(cfg)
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
    try:
        res = close_warm_window(
            int(args.window_id),
            dry_run=bool(args.dry_run),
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
    _emit(
        {
            "ok": True,
            "config_path": str(out_path),
            "warm_profiles": wp,
        },
        args.json,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-hands",
        description="Zero-dependency cross-agent browser & desktop capability router.",
    )
    parser.add_argument("--version", action="version", version=f"agent-hands {pkg.__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Detect local browsers/profiles and write ~/.agent-hands/config.json")
    p_init.add_argument("--allow-profile", action="append", default=[], help="Allowlisted Chrome profile dir (repeatable or comma-separated)")
    p_init.add_argument("--account-im-provider", choices=("ego-lite", "chrome-profile"), default="", help="Override persistent account/IM provider")
    p_init.add_argument("--im-chrome-profile", default="", help="Dedicated Chrome profile dir for account_im fallback")
    p_init.add_argument("--ego-space-id", type=int, default=1, help="Workspace ID when using ego-lite (default: 1)")
    p_init.add_argument("--max-tabs", type=int, default=5, help="Max tabs per on-demand human-gate window")
    p_init.add_argument("--home", default="", help="Override config home dir")
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=_cmd_init)

    for name, help_txt, fn in (
        ("doctor", "Read-only L0/L1/L2 health check and OS-specific install hints", _cmd_doctor),
        ("probe", "Fast probe of installed browsers, CLI tools, and profiles", _cmd_probe),
        ("profiles", "List Chrome profiles with allowlist policy labels (read-only)", _cmd_profiles),
    ):
        p = sub.add_parser(name, help=help_txt)
        p.add_argument("--home", default="", help="Override config home dir")
        p.add_argument("--json", action="store_true")
        p.set_defaults(func=fn)

    p_route = sub.add_parser("route", help="Resolve primary provider and fallback chain for a capability + mode")
    p_route.add_argument("--cap", required=True, choices=pkg.CAPABILITIES)
    p_route.add_argument("--mode", default="interactive", choices=pkg.MODES)
    p_route.add_argument("--home", default="", help="Override config home dir")
    p_route.add_argument("--json", action="store_true")
    p_route.set_defaults(func=_cmd_route)

    p_open = sub.add_parser("open-warm", help="Open URLs in a detached new window of an allowlisted warm Chrome profile")
    p_open.add_argument("--profile", default="", help="Allowlisted Chrome profile directory name")
    p_open.add_argument("--urls", nargs="+", required=True, help="One or more http/https URLs")
    p_open.add_argument("--background", action="store_true", help="Push newly created window to HWND_BOTTOM (non-minimized) and restore previous foreground window")
    p_open.add_argument("--dry-run", action="store_true")
    p_open.add_argument("--home", default="", help="Override config home dir")
    p_open.add_argument("--json", action="store_true")
    p_open.set_defaults(func=_cmd_open_warm)

    p_close = sub.add_parser("close-window", help="Close ONLY one exact Chromium window_id (never touches sibling windows)")
    p_close.add_argument("--window-id", type=int, required=True, help="Exact native window_id (HWND) from open-warm new_window_ids or the host Computer-Use MCP")
    p_close.add_argument("--dry-run", action="store_true")
    p_close.add_argument("--json", action="store_true")
    p_close.set_defaults(func=_cmd_close_window)

    p_pol = sub.add_parser("set-warm-policy", help="Toggle opt-in Tier-3 read-only warm Chrome fallback policy in ~/.agent-hands/config.json")
    p_pol.add_argument("--allow-headless-readonly", dest="allow_headless_readonly", action="store_true", default=None)
    p_pol.add_argument("--no-headless-readonly", dest="allow_headless_readonly", action="store_false")
    p_pol.add_argument("--auto-close", dest="auto_close", action="store_true", default=None)
    p_pol.add_argument("--no-auto-close", dest="auto_close", action="store_false")
    p_pol.add_argument("--lock-scope", default="", help="Serialized lease scope for headless warm Chrome (default: resource:warm-chrome)")
    p_pol.add_argument("--home", default="", help="Override config home dir")
    p_pol.add_argument("--json", action="store_true")
    p_pol.set_defaults(func=_cmd_set_warm_policy)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

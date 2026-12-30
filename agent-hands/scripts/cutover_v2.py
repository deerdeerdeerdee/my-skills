"""Controlled v1-backup, pause-drain preflight, 5-minute tick-gap cutover, and 1-minute rollback script for Agent Hands v2.1."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from agent_hands_pkg.host_sync import backup_v1_state, restore_v1_backup, sync_hosts  # noqa: E402
from agent_hands_pkg.state_store import HandsStateStore  # noqa: E402

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 120) -> dict[str, Any]:
    kw: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if cwd is not None:
        kw["cwd"] = str(cwd)
    if sys.platform == "win32":
        kw["creationflags"] = _CREATE_NO_WINDOW
    proc = subprocess.run(cmd, **kw)
    return {
        "cmd": cmd,
        "rc": int(proc.returncode),
        "ok": proc.returncode == 0,
        "stdout": (proc.stdout or "").strip()[-1500:],
        "stderr": (proc.stderr or "").strip()[-800:],
    }


def _check_tick_window(now_utc: dt.datetime | None = None) -> dict[str, Any]:
    now = now_utc or dt.datetime.now(dt.timezone.utc)
    bj = now + dt.timedelta(hours=8)
    mod5 = bj.minute % 5
    in_safe_gap = mod5 in (1, 2, 3)
    return {
        "beijing_time": bj.strftime("%Y-%m-%d %H:%M:%S"),
        "minute_mod_5": mod5,
        "in_safe_gap": in_safe_gap,
        "recommendation": "SAFE: inside 5-minute tick gap (:01-:03 / :06-:08 ...)" if in_safe_gap else "WAIT: near :00/:05 tick boundary; wait 60-90s for gap",
    }


def _inspect_foreign_trade_drain_state(ft_repo: Path) -> dict[str, Any]:
    sdir = ft_repo / ".soho-state"
    db_p = sdir / "outreach.db"
    q_p = sdir / "multichannel-queue.json"
    active_leases: list[dict[str, Any]] = []
    if db_p.is_file():
        conn = sqlite3.connect(str(db_p), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            now_iso = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "work_leases" in tables:
                rows = conn.execute(
                    "SELECT scope_key, owner, purpose, expires_at_utc FROM work_leases WHERE expires_at_utc > ?",
                    (now_iso,),
                ).fetchall()
                active_leases = [dict(r) for r in rows]
        finally:
            conn.close()

    claimed_items: list[dict[str, Any]] = []
    pending_reconcile_items: list[dict[str, Any]] = []
    if q_p.is_file():
        try:
            raw = json.loads(q_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw, list):
                now_iso = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                for it in raw:
                    if not isinstance(it, dict):
                        continue
                    if it.get("claimed_by") and str(it.get("claim_expires_utc") or "") > now_iso:
                        claimed_items.append({"lead_id": it.get("lead_id"), "channel": it.get("channel"), "claimed_by": it.get("claimed_by")})
                    if str(it.get("status") or "").strip().lower() == "pending_reconcile":
                        pending_reconcile_items.append({"lead_id": it.get("lead_id"), "channel": it.get("channel"), "v2_action_id": it.get("v2_action_id")})
        except (OSError, json.JSONDecodeError):
            pass

    return {
        "active_work_leases": active_leases,
        "active_claimed_queue_items": claimed_items,
        "pending_reconcile_items": pending_reconcile_items,
        "drained": (len(active_leases) == 0 and len(claimed_items) == 0),
    }


def _sync_global_skill_copies(skill_src_dir: Path, *, user_home: Path, dry_run: bool) -> list[dict[str, Any]]:
    targets = [
        user_home / ".gemini" / "config" / "skills" / "agent-hands",
        user_home / ".agents" / "skills" / "agent-hands",
        user_home / ".claude" / "skills" / "agent-hands",
    ]
    out: list[dict[str, Any]] = []
    for dst in targets:
        if not dry_run:
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(
                skill_src_dir,
                dst,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".venv", "*.egg-info"),
            )
        out.append({"target": str(dst), "dry_run": dry_run, "ok": True})
    return out


def cmd_backup(args: argparse.Namespace) -> int:
    uhome = Path(args.user_home).expanduser().resolve() if args.user_home else Path.home()
    bdir = Path(args.backup_dir).expanduser().resolve()
    res = backup_v1_state(bdir, user_home=uhome)
    # Record currently installed v1 agent-hands version and my-skills master commit
    ver_res = _run(["agent-hands", "--version"])
    ms_rev = _run(["git", "-C", str(Path(args.my_skills_repo).resolve()), "rev-parse", "HEAD"])
    ft_rev = _run(["git", "-C", str(Path(args.foreign_trade_repo).resolve()), "rev-parse", "HEAD"])
    meta = {
        "v1_installed_version": ver_res.get("stdout") or ver_res.get("stderr") or "unknown",
        "my_skills_v1_commit": ms_rev.get("stdout", ""),
        "foreign_trade_pre_cutover_commit": ft_rev.get("stdout", ""),
        "created_at_utc": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    }
    (bdir / "cutover_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    out = {**res, "cutover_meta": meta}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out.get("ok") else 1


def cmd_preflight(args: argparse.Namespace) -> int:
    bdir = Path(args.backup_dir).expanduser().resolve()
    ft_repo = Path(args.foreign_trade_repo).expanduser().resolve()
    ms_repo = Path(args.my_skills_repo).expanduser().resolve()

    backup_ok = (bdir / "manifest.json").is_file() and (bdir / "cutover_meta.json").is_file()
    tick = _check_tick_window()
    drain = _inspect_foreign_trade_drain_state(ft_repo)

    # Check if v2 state.db already has active leases or dispatching actions
    hands_state: dict[str, Any] = {"active_surfaces": [], "inflight_dispatching": []}
    prod_db = Path.home() / ".agent-hands" / "state.db"
    if prod_db.is_file():
        st = HandsStateStore(db_path=prod_db)
        hands_state["active_surfaces"] = [s for s in st.list_surface_leases() if s.get("surface_state") == "active"]

    ms_status = _run(["git", "-C", str(ms_repo), "status", "--short"])
    ft_status = _run(["git", "-C", str(ft_repo), "status", "--short"])

    ready = bool(backup_ok and drain["drained"] and len(hands_state["active_surfaces"]) == 0)
    report = {
        "ok": ready,
        "backup_verified": backup_ok,
        "backup_dir": str(bdir),
        "tick_window": tick,
        "foreign_trade_drain": drain,
        "hands_state": hands_state,
        "my_skills_main_status": ms_status["stdout"],
        "foreign_trade_main_status": ft_status["stdout"],
        "ready_for_cutover": ready,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if ready else 1


def cmd_cutover(args: argparse.Namespace) -> int:
    dry_run = not bool(args.execute)
    uhome = Path(args.user_home).expanduser().resolve() if args.user_home else Path.home()
    bdir = Path(args.backup_dir).expanduser().resolve()
    ms_repo = Path(args.my_skills_repo).expanduser().resolve()
    ft_repo = Path(args.foreign_trade_repo).expanduser().resolve()

    tick = _check_tick_window()
    drain = _inspect_foreign_trade_drain_state(ft_repo)
    backup_ok = (bdir / "manifest.json").is_file()

    steps: list[dict[str, Any]] = []
    if not backup_ok:
        print(json.dumps({"ok": False, "error": f"v1 backup missing at {bdir}; run --mode backup first"}, ensure_ascii=False, indent=2))
        return 2
    if not drain["drained"] and not args.force_busy:
        print(json.dumps({"ok": False, "error": "Active leases or claimed queue items not drained", "drain": drain}, ensure_ascii=False, indent=2))
        return 2
    if not tick["in_safe_gap"] and not dry_run and not args.ignore_tick_gap:
        print(json.dumps({"ok": False, "error": "Outside 5-minute safe tick gap; pass --ignore-tick-gap or wait 60s", "tick_window": tick}, ensure_ascii=False, indent=2))
        return 2

    plan_cmds = [
        ("merge_my_skills_ff", ["git", "-C", str(ms_repo), "merge", "--ff-only", args.my_skills_branch]),
        ("uv_tool_install_v2", ["uv", "tool", "install", "--reinstall", "--no-cache", str(ms_repo / "agent-hands")]),
        ("merge_foreign_trade_ff", ["git", "-C", str(ft_repo), "merge", "--ff-only", args.foreign_trade_branch]),
    ]

    if dry_run:
        sync_preview = sync_hosts(
            user_home=uhome,
            repo_root=ft_repo,
            include_repo_hooks=False,
            dry_run=True,
        )
        skill_preview = _sync_global_skill_copies(ms_repo / "agent-hands", user_home=uhome, dry_run=True)
        print(
            json.dumps(
                {
                    "ok": True,
                    "mode": "cutover_dry_run",
                    "backup_verified": backup_ok,
                    "tick_window": tick,
                    "foreign_trade_drain": drain,
                    "planned_commands": [{"step": n, "cmd": c} for n, c in plan_cmds],
                    "sync_hosts_preview": sync_preview,
                    "skill_sync_preview": skill_preview,
                    "git_push": "FORBIDDEN (local main/master fast-forward only)",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    # Live execution path (ONLY when --execute is explicitly passed after boss confirmation)
    for name, cmd in plan_cmds:
        r = _run(cmd)
        steps.append({"step": name, **r})
        if not r["ok"]:
            print(json.dumps({"ok": False, "failed_step": name, "steps": steps}, ensure_ascii=False, indent=2))
            return 1

    sync_res = sync_hosts(user_home=uhome, repo_root=ft_repo, include_repo_hooks=False, dry_run=False)
    skill_res = _sync_global_skill_copies(ms_repo / "agent-hands", user_home=uhome, dry_run=False)
    verify_ver = _run(["agent-hands", "--version"])
    verify_doc = _run(["agent-hands", "doctor", "--json"])
    verify_cfg = _run(["uv", "run", "scripts/config_center.py", "audit"], cwd=ft_repo)
    print(
        json.dumps(
            {
                "ok": bool(sync_res.get("ok") and verify_ver["ok"] and verify_cfg["ok"]),
                "mode": "cutover_executed",
                "steps": steps,
                "sync_hosts": sync_res,
                "skill_sync": skill_res,
                "post_verify": {
                    "version": verify_ver["stdout"],
                    "doctor_ok": verify_doc["ok"],
                    "config_audit_ok": verify_cfg["ok"],
                },
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    dry_run = not bool(args.execute)
    bdir = Path(args.backup_dir).expanduser().resolve()
    rest = restore_v1_backup(bdir, dry_run=dry_run)
    meta = {}
    if (bdir / "cutover_meta.json").is_file():
        meta = json.loads((bdir / "cutover_meta.json").read_text(encoding="utf-8-sig"))
    print(
        json.dumps(
            {
                "ok": rest.get("ok", False),
                "mode": "rollback_dry_run" if dry_run else "rollback_executed",
                "restore": rest,
                "cutover_meta": meta,
                "v1_reinstall_cmd": f"uv tool install --reinstall --no-cache {Path(args.my_skills_repo).resolve() / 'agent-hands'}",
                "double_send_guard": "v2 state.db and multichannel-queue.json pending_reconcile locks are preserved intact",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if rest.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Agent Hands v2.1 backup, drain-preflight, cutover, and rollback orchestrator.")
    p.add_argument("--mode", required=True, choices=("backup", "preflight", "cutover", "rollback"))
    p.add_argument("--backup-dir", default=str(Path.home() / ".agent-hands-v1-backup-20261230"))
    p.add_argument("--my-skills-repo", default=str(Path(__file__).resolve().parents[2]))
    p.add_argument("--foreign-trade-repo", default=str(Path.cwd()))
    p.add_argument("--my-skills-branch", default="feat/agent-hands-v2-h1-h2")
    p.add_argument("--foreign-trade-branch", default="feat/v3.3-h4-h5-hands-integration")
    p.add_argument("--user-home", default="")
    p.add_argument("--execute", action="store_true", help="Actually apply cutover/rollback (omit for dry-run)")
    p.add_argument("--force-busy", action="store_true")
    p.add_argument("--ignore-tick-gap", action="store_true")
    args = p.parse_args(argv)
    if args.mode == "backup":
        return cmd_backup(args)
    if args.mode == "preflight":
        return cmd_preflight(args)
    if args.mode == "cutover":
        return cmd_cutover(args)
    return cmd_rollback(args)


if __name__ == "__main__":
    raise SystemExit(main())

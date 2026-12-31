"""Deterministic UTC / IANA DST 5-field cron matcher, relative delay parser, and tick runner."""
from __future__ import annotations

import datetime as dt
import re
import sqlite3
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .adapters import AgentAdapter
from .executor import exec_tier
from .pipeline import _run_shell_cmd, run_task, run_workflow_spec
from .process import spawn_detached_cli
from .schema import load_machine_config, load_repo_config
from .store import SchedulerStore, to_utc_iso, utc_now

_REL_RE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$", re.IGNORECASE)


def _expand_field(expr: str, lo: int, hi: int) -> set[int]:
    vals: set[int] = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = max(1, int(step_s))
        else:
            base = part
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            start, end = int(a), int(b)
        else:
            n = int(base)
            vals.add(n)
            continue
        for v in range(max(lo, start), min(hi, end) + 1, step):
            vals.add(v)
    return vals


def cron_matches(expr: str, local_dt: dt.datetime) -> bool:
    """Evaluate standard 5-field cron (min hour dom mon dow, where Sun=0 or 7)."""
    fields = expr.strip().split()
    if len(fields) != 5:
        raise ValueError(f"Invalid 5-field cron expression: {expr!r}")
    mins = _expand_field(fields[0], 0, 59)
    hours = _expand_field(fields[1], 0, 23)
    doms = _expand_field(fields[2], 1, 31)
    mons = _expand_field(fields[3], 1, 12)
    dows = _expand_field(fields[4], 0, 7)
    if 7 in dows:
        dows.add(0)
    cron_dow = (local_dt.weekday() + 1) % 7  # Python Mon=0..Sun=6 -> Cron Sun=0..Sat=6
    return (
        local_dt.minute in mins
        and local_dt.hour in hours
        and local_dt.day in doms
        and local_dt.month in mons
        and cron_dow in dows
    )


def next_run_utc(
    expr: str,
    tz_name: str = "UTC",
    *,
    after_utc: dt.datetime | None = None,
    max_days: int = 14,
) -> str:
    """Compute the next matching UTC ISO timestamp strictly after `after_utc`."""
    fields = (expr or "").strip().split()
    if len(fields) != 5:
        return ""
    try:
        mins = sorted(_expand_field(fields[0], 0, 59))
        hours = sorted(_expand_field(fields[1], 0, 23))
        doms, mons = _expand_field(fields[2], 1, 31), _expand_field(fields[3], 1, 12)
        dows = _expand_field(fields[4], 0, 7)
        if 7 in dows:
            dows.add(0)
        tz = ZoneInfo(tz_name or "UTC")
    except Exception:
        return ""
    if not mins or not hours:
        return ""
    cur = ((after_utc or utc_now()) + dt.timedelta(minutes=1)).replace(second=0, microsecond=0).astimezone(tz)
    end = cur + dt.timedelta(days=max(1, max_days))
    day = cur.replace(hour=0, minute=0, second=0, microsecond=0)
    while day <= end:
        if day.month in mons and day.day in doms and ((day.weekday() + 1) % 7) in dows:
            for h in hours:
                for m in mins:
                    cand = day.replace(hour=h, minute=m)
                    if cand >= cur:
                        return to_utc_iso(cand.astimezone(dt.timezone.utc))
        day += dt.timedelta(days=1)
    return ""


def parse_schedule_time(
    *,
    run_at: str = "",
    delay: str = "",
    run_now: bool = False,
    timezone_name: str = "UTC",
    now_utc: dt.datetime | None = None,
) -> str:
    now = now_utc or utc_now()
    if run_now or (not run_at and not delay):
        return to_utc_iso(now)
    if delay:
        m = _REL_RE.match(delay)
        if not m:
            raise ValueError(f"Invalid relative delay {delay!r}; expected e.g. 30m, 2h, 1d")
        qty, unit = int(m.group(1)), m.group(2).lower()
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
        return to_utc_iso(now + dt.timedelta(seconds=qty * mult))
    raw = run_at.strip()
    if raw.endswith("Z"):
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return to_utc_iso(parsed)
    parsed = dt.datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(timezone_name))
    return to_utc_iso(parsed)


def run_tick(
    *,
    home_dir: str | Path | None = None,
    window_minutes: int = 5,
    async_dispatch: bool = False,
    adapters: dict[str, AgentAdapter] | None = None,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Reap dead owners, then dispatch due cron slots and due oneshot jobs."""
    now = (now_utc or utc_now()).replace(second=0, microsecond=0)
    m_cfg = load_machine_config(home_dir).data
    store = SchedulerStore(home_dir)
    reaped = store.reconcile_dead_owners(now_utc=now)
    # Daily silent auto-GC (runs at most once per UTC calendar day)
    today_key = now.strftime("%Y-%m-%d")
    if store.get_meta("last_auto_gc_date") != today_key:
        try:
            from .workspace import prune_run_dirs
            rt = m_cfg.get("runtime") or {}
            store.prune(db_retention_days=int(rt.get("db_retention_days", 90)), now_utc=now)
            for _meta in (m_cfg.get("repos") or {}).values():
                if isinstance(_meta, dict) and _meta.get("path"):
                    rp = Path(str(_meta["path"])).expanduser()
                    if rp.is_dir():
                        prune_run_dirs(rp, retention_days=int(rt.get("run_retention_days", 14)), now_utc=now)
            store.set_meta("last_auto_gc_date", today_key, now_utc=now)
        except Exception:
            pass
    triggered: list[dict[str, Any]] = []
    home_args = ["--home", str(home_dir)] if home_dir else []

    # 1. Cron tasks across enabled registered repos
    for repo_id, meta in (m_cfg.get("repos") or {}).items():
        if not isinstance(meta, dict) or meta.get("enabled", True) is False:
            continue
        rpath = Path(str(meta.get("path") or "")).expanduser()
        if not (rpath / ".agent-scheduler" / "scheduler.yaml").is_file():
            continue
        r_cfg = load_repo_config(rpath).data
        default_tz = str((r_cfg.get("project") or {}).get("timezone") or "UTC")
        for task in r_cfg.get("tasks") or []:
            if not isinstance(task, dict) or task.get("enabled", True) is False:
                continue
            sched = str(task.get("schedule") or "").strip()
            if not sched:
                continue
            tz = ZoneInfo(str(task.get("timezone") or default_tz))
            tid = str(task["id"])
            grace = max(1, int(task.get("misfire_grace_minutes") or window_minutes))
            matched_slot = ""
            for offset in range(grace):
                cand_utc = now - dt.timedelta(minutes=offset)
                if cron_matches(sched, cand_utc.astimezone(tz)):
                    matched_slot = cand_utc.strftime("%Y-%m-%dT%H:%MZ")
                    break
            if not matched_slot or store.has_slot_run(repo_id, tid, matched_slot):
                continue
            if async_dispatch:
                pid = spawn_detached_cli([*home_args, "run", "--repo", str(rpath), "--task", tid, "--slot", matched_slot, "--trigger", "cron"])
                triggered.append({"kind": "cron", "repo_id": repo_id, "task_id": tid, "slot_key": matched_slot, "status": "dispatched_async", "worker_pid": pid})
            else:
                try:
                    res = run_task(
                        repo_root=rpath, task_id=tid, home_dir=home_dir,
                        trigger_kind="cron", slot_key=matched_slot,
                        adapters=adapters, now_utc=now,
                    )
                    triggered.append({"kind": "cron", "repo_id": repo_id, "task_id": tid, "slot_key": matched_slot, "status": res.get("status"), "run_id": res.get("run_id")})
                except sqlite3.IntegrityError:
                    continue

    # 2. Due oneshot jobs
    for job in store.claim_due_oneshots(now_utc=now):
        jid = job["job_id"]
        rid_repo = job["repo_id"]
        repo_meta = (m_cfg.get("repos") or {}).get(rid_repo) or {}
        rpath = Path(str(repo_meta.get("path") or "")).expanduser()
        payload = job.get("payload") or {}
        if not rpath.is_dir():
            store.update_oneshot_status(jid, "failed", now_utc=now)
            triggered.append({"kind": "once", "job_id": jid, "status": "failed", "error": "repo path missing"})
            continue

        if payload.get("cmd"):
            run_id = store.create_run(repo_id=rid_repo, task_id=f"once:{jid}", trigger_kind="once", now_utc=now)
            rc, out, err, el = _run_shell_cmd(str(payload["cmd"]), cwd=rpath, env_extra={"SCHED_RUN_ID": run_id}, timeout_seconds=int(payload.get("timeout_seconds") or 900))
            ok = rc == 0
            st = "succeeded" if ok else "failed"
            store.finish_run(run_id, status=st, summary=(out if ok else (err or out))[:500], elapsed_seconds=el, now_utc=now)
            store.update_oneshot_status(jid, st, run_id=run_id, now_utc=now)
            triggered.append({"kind": "once", "job_id": jid, "status": st, "run_id": run_id})
        elif payload.get("workflow_spec"):
            res = run_workflow_spec(
                repo_root=rpath, spec=dict(payload["workflow_spec"]), home_dir=home_dir,
                trigger_kind="once", resume_from=str(payload.get("resume_from") or ""),
                budget_scope_id=str(payload.get("budget_scope_id") or ""),
                allow_elite=payload.get("allow_elite"),
                adapters=adapters, now_utc=now,
            )
            st = str(res.get("status") or ("succeeded" if res.get("ok") else "failed"))
            store.update_oneshot_status(jid, st, run_id=str(res.get("run_id") or ""), now_utc=now)
            triggered.append({"kind": "once", "job_id": jid, "status": st, "run_id": res.get("run_id")})
        elif payload.get("task_id"):
            res = run_task(
                repo_root=rpath, task_id=str(payload["task_id"]), home_dir=home_dir,
                trigger_kind="once", resume_from=str(payload.get("resume_from") or ""),
                budget_scope_id=str(payload.get("budget_scope_id") or ""),
                allow_elite=payload.get("allow_elite"),
                adapters=adapters, now_utc=now,
            )
            st = str(res.get("status") or ("succeeded" if res.get("ok") else "failed"))
            store.update_oneshot_status(jid, st, run_id=str(res.get("run_id") or ""), now_utc=now)
            triggered.append({"kind": "once", "job_id": jid, "status": st, "run_id": res.get("run_id")})
        elif payload.get("tier") and (payload.get("prompt") or payload.get("prompt_file")):
            ptxt = str(payload.get("prompt") or "")
            if not ptxt and payload.get("prompt_file"):
                pf = Path(str(payload["prompt_file"]))
                ptxt = (pf if pf.is_absolute() else (rpath / pf)).read_text(encoding="utf-8-sig")
            res = exec_tier(
                repo_root=rpath, tier_name=str(payload["tier"]), prompt_text=ptxt,
                home_dir=home_dir, task_id=str(payload.get("task_id") or f"once:{jid}"),
                workspace_mode=payload.get("workspace"),
                input_data=payload.get("input_data"),
                explicit_output_path=payload.get("explicit_output_path"),
                forbid_agents=payload.get("forbid_agents"),
                preload_skills=payload.get("preload_skills"),
                required_mcps=payload.get("required_mcps"),
                output_contract=payload.get("output_contract"),
                locks=payload.get("locks"),
                timeout_seconds=payload.get("timeout_seconds"),
                idle_timeout_seconds=payload.get("idle_timeout_seconds"),
                allow_timeout_recovery=bool(payload.get("allow_timeout_recovery", False)),
                budget_scope_id=str(payload.get("budget_scope_id") or ""),
                allow_elite=payload.get("allow_elite"),
                adapters=adapters, now_utc=now,
            )
            st = str(res.get("status") or ("succeeded" if res.get("ok") else "failed"))
            store.update_oneshot_status(jid, st, run_id=str(res.get("run_id") or ""), now_utc=now)
            triggered.append({"kind": "once", "job_id": jid, "status": st, "run_id": res.get("run_id")})
        else:
            store.update_oneshot_status(jid, "failed", now_utc=now)
            triggered.append({"kind": "once", "job_id": jid, "status": "failed", "error": "empty oneshot payload"})

    return {"ok": True, "checked_at_utc": to_utc_iso(now), "reaped": reaped, "triggered_count": len(triggered), "triggered": triggered}

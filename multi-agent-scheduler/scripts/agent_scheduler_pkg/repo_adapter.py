"""Repository adapter supporting standard (.agent-scheduler) and pengbridge (scripts/automations) layouts."""
from __future__ import annotations

import copy
import ctypes
import datetime as dt
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any, Callable

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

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


CRON_TZ_PREFIX_RE = re.compile(r"^\s*(?:CRON_TZ|TZ)=([A-Za-z0-9_/+.-]+)\s+(.+?)\s*$")


def _parse_utc_iso_dt(raw: str | None) -> dt.datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _to_utc_iso_str(ts: dt.datetime) -> str:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt.timezone.utc)
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_tz_dt(utc_dt: dt.datetime, tz_name: str = "Asia/Shanghai") -> dt.datetime:
    base = utc_dt.replace(tzinfo=dt.timezone.utc) if utc_dt.tzinfo is None else utc_dt.astimezone(dt.timezone.utc)
    if ZoneInfo is not None:
        try:
            return base.astimezone(ZoneInfo(tz_name))
        except Exception:
            pass
    if tz_name in {"Asia/Shanghai", "Asia/Chongqing", "PRC"}:
        return base.astimezone(dt.timezone(dt.timedelta(hours=8)))
    return base


def _format_beijing_dt(utc_dt: dt.datetime | None, *, include_seconds: bool = False) -> str:
    if utc_dt is None:
        return ""
    bj = _to_tz_dt(utc_dt, "Asia/Shanghai")
    fmt = "%Y-%m-%d %H:%M:%S" if include_seconds else "%Y-%m-%d %H:%M"
    return f"{bj.strftime(fmt)} 北京时间"


def _format_duration_zh(seconds: float | int | None) -> str:
    if seconds is None:
        return "—"
    sec = max(0, int(round(float(seconds))))
    if sec < 60:
        return f"{sec}秒"
    mins, rem_s = divmod(sec, 60)
    if mins < 60:
        return f"{mins}分{rem_s}秒" if rem_s else f"{mins}分"
    hours, rem_m = divmod(mins, 60)
    if hours < 24:
        return f"{hours}小时{rem_m}分" if rem_m else f"{hours}小时"
    days, rem_h = divmod(hours, 24)
    return f"{days}天{rem_h}小时" if rem_h else f"{days}天"


def _get_host_boot_utc() -> dt.datetime | None:
    try:
        if sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetTickCount64.restype = ctypes.c_uint64
            ticks_ms = int(kernel32.GetTickCount64())
            if ticks_ms >= 0:
                boot_epoch = time.time() - (ticks_ms / 1000.0)
                return dt.datetime.fromtimestamp(boot_epoch, tz=dt.timezone.utc).replace(microsecond=0)
        else:
            pstat = Path("/proc/stat")
            if pstat.is_file():
                for line in pstat.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("btime "):
                        parts = line.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            return dt.datetime.fromtimestamp(int(parts[1]), tz=dt.timezone.utc)
    except Exception:
        return None
    return None


def _is_pid_alive(pid: int) -> bool:
    pid_int = int(pid or 0)
    if pid_int <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid_int)
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return int(exit_code.value) == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _parse_cron_field_vals(token: str, min_val: int, max_val: int, *, is_dow: bool = False) -> set[int]:
    values: set[int] = set()
    for part in token.split(","):
        item = part.strip()
        if not item:
            raise ValueError(f"Empty cron part in {token!r}")
        step = 1
        if "/" in item:
            base, step_raw = item.split("/", 1)
            step = int(step_raw)
            if step <= 0:
                raise ValueError(f"Invalid cron step {step_raw!r}")
        else:
            base = item
        if base == "*":
            lo, hi = min_val, max_val
        elif "-" in base:
            lo_s, hi_s = base.split("-", 1)
            lo, hi = int(lo_s), int(hi_s)
        else:
            val = int(base)
            lo, hi = val, val
        for num in range(lo, hi + 1, step):
            if is_dow and num == 7:
                values.add(0)
            elif min_val <= num <= max_val:
                values.add(num)
            else:
                raise ValueError(f"Cron value {num} out of bounds")
    return values


def _next_cron_run_utc(
    cron_expr: str,
    now_utc: dt.datetime,
    *,
    default_tz: str = "Asia/Shanghai",
    max_horizon_hours: int = 168,
) -> dict[str, Any] | None:
    raw = (cron_expr or "").strip()
    if not raw:
        return None
    tz_name = default_tz
    expr = raw
    m = CRON_TZ_PREFIX_RE.match(raw)
    if m:
        tz_name = m.group(1).strip()
        expr = m.group(2).strip()
    parts = expr.split()
    if len(parts) != 5:
        return None
    try:
        minutes = _parse_cron_field_vals(parts[0], 0, 59)
        hours = _parse_cron_field_vals(parts[1], 0, 23)
        doms = _parse_cron_field_vals(parts[2], 1, 31)
        months = _parse_cron_field_vals(parts[3], 1, 12)
        dows = _parse_cron_field_vals(parts[4], 0, 7, is_dow=True)
    except ValueError:
        return None
    dom_wild = parts[2].strip() == "*"
    dow_wild = parts[4].strip() == "*"

    ref_utc = now_utc.replace(tzinfo=dt.timezone.utc) if now_utc.tzinfo is None else now_utc.astimezone(dt.timezone.utc)
    cand_utc = ref_utc.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    end_utc = ref_utc + dt.timedelta(hours=max(1, int(max_horizon_hours)))

    while cand_utc <= end_utc:
        local_dt = _to_tz_dt(cand_utc, tz_name)
        cron_dow = (local_dt.weekday() + 1) % 7
        dom_ok = local_dt.day in doms
        dow_ok = cron_dow in dows
        day_ok = (dom_ok or dow_ok) if (not dom_wild and not dow_wild) else (dom_ok and dow_ok)
        if local_dt.month not in months or not day_ok or local_dt.hour not in hours:
            cand_utc += dt.timedelta(minutes=max(1, 60 - local_dt.minute))
            continue
        if local_dt.minute in minutes:
            in_sec = max(0, int(round((cand_utc - ref_utc).total_seconds())))
            return {
                "next_run_utc": _to_utc_iso_str(cand_utc),
                "next_run_beijing": _format_beijing_dt(cand_utc),
                "in_sec": in_sec,
                "in_label": _format_duration_zh(in_sec),
            }
        cand_utc += dt.timedelta(minutes=1)
    return None


def _load_duration_stats(
    global_dir: str | Path | None,
    repo_slug: str,
    db_path: Path,
    adapter: str,
) -> dict[str, dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {}
    if global_dir:
        hdb = Path(global_dir) / "provider-health.db"
        if hdb.is_file():
            try:
                conn = sqlite3.connect(str(hdb), timeout=3.0)
                conn.row_factory = sqlite3.Row
                try:
                    has_tbl = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_runs'"
                    ).fetchone()
                    if has_tbl:
                        rows = conn.execute(
                            """
                            SELECT task_id,
                                   COUNT(*) AS n,
                                   AVG(elapsed_sec) AS avg_sec,
                                   MAX(elapsed_sec) AS max_sec
                            FROM (
                                SELECT task_id, elapsed_sec,
                                       ROW_NUMBER() OVER (PARTITION BY task_id ORDER BY created_at_utc DESC) AS rn
                                FROM audit_runs
                                WHERE elapsed_sec > 0 AND (repo_slug = ? OR ? = '')
                            )
                            WHERE rn <= 30
                            GROUP BY task_id
                            """,
                            (repo_slug, repo_slug),
                        ).fetchall()
                        for r in rows:
                            tid = str(r["task_id"] or "").strip()
                            if tid and r["avg_sec"]:
                                stats[tid] = {
                                    "samples": int(r["n"] or 0),
                                    "avg_sec": round(float(r["avg_sec"]), 1),
                                    "max_sec": round(float(r["max_sec"] or r["avg_sec"]), 1),
                                }
                finally:
                    conn.close()
            except sqlite3.Error:
                pass
    if db_path.is_file():
        try:
            conn = sqlite3.connect(str(db_path), timeout=3.0)
            conn.row_factory = sqlite3.Row
            try:
                table = "automation_runs" if adapter == "pengbridge" else "slot_leases"
                has_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()
                if has_tbl:
                    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                    if "started_at_utc" in cols and "finished_at_utc" in cols:
                        zt_filter = "AND zero_token = 0" if "zero_token" in cols else ""
                        rows = conn.execute(
                            f"""
                            SELECT task_id,
                                   COUNT(*) AS n,
                                   AVG((julianday(finished_at_utc) - julianday(started_at_utc)) * 86400.0) AS avg_sec,
                                   MAX((julianday(finished_at_utc) - julianday(started_at_utc)) * 86400.0) AS max_sec
                            FROM {table}
                            WHERE status = 'succeeded' {zt_filter}
                              AND started_at_utc != '' AND finished_at_utc != ''
                              AND (julianday(finished_at_utc) - julianday(started_at_utc)) * 86400.0 >= 2.0
                            GROUP BY task_id
                            """
                        ).fetchall()
                        for r in rows:
                            tid = str(r["task_id"] or "").strip()
                            if tid and r["avg_sec"] and tid not in stats:
                                stats[tid] = {
                                    "samples": int(r["n"] or 0),
                                    "avg_sec": round(float(r["avg_sec"]), 1),
                                    "max_sec": round(float(r["max_sec"] or r["avg_sec"]), 1),
                                }
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    return stats


def _estimate_live_eta(
    *,
    elapsed_sec: int,
    avg_sec: float | None,
    cap_remaining_sec: int | None,
    ref_utc: dt.datetime,
) -> dict[str, Any]:
    if avg_sec is not None and avg_sec >= 5.0:
        if elapsed_sec < avg_sec:
            rem = max(5, int(round(avg_sec - elapsed_sec)))
            eta_dt = ref_utc + dt.timedelta(seconds=rem)
            pct = min(95, max(5, int(round((elapsed_sec / avg_sec) * 100))))
            return {
                "eta_remaining_sec": rem,
                "eta_utc": _to_utc_iso_str(eta_dt),
                "eta_beijing": _format_beijing_dt(eta_dt),
                "eta_label": f"约剩 {_format_duration_zh(rem)}（预计 {_to_tz_dt(eta_dt).strftime('%H:%M')}）",
                "overtime": False,
                "progress_pct": pct,
                "eta_source": "history_avg",
            }
        over_s = int(round(elapsed_sec - avg_sec))
        cap_note = ""
        eta_utc = ""
        eta_bj = ""
        if cap_remaining_sec is not None and cap_remaining_sec > 0:
            cap_dt = ref_utc + dt.timedelta(seconds=cap_remaining_sec)
            eta_utc = _to_utc_iso_str(cap_dt)
            eta_bj = _format_beijing_dt(cap_dt)
            cap_note = f" · 上限 {_to_tz_dt(cap_dt).strftime('%H:%M')}"
        return {
            "eta_remaining_sec": cap_remaining_sec,
            "eta_utc": eta_utc,
            "eta_beijing": eta_bj,
            "eta_label": f"已超均值 +{_format_duration_zh(over_s)}{cap_note}",
            "overtime": True,
            "progress_pct": 95,
            "eta_source": "overtime_cap",
        }
    if cap_remaining_sec is not None and cap_remaining_sec > 0:
        cap_dt = ref_utc + dt.timedelta(seconds=cap_remaining_sec)
        total_cap = max(1, elapsed_sec + cap_remaining_sec)
        pct = min(95, max(5, int(round((elapsed_sec / total_cap) * 100))))
        return {
            "eta_remaining_sec": cap_remaining_sec,
            "eta_utc": _to_utc_iso_str(cap_dt),
            "eta_beijing": _format_beijing_dt(cap_dt),
            "eta_label": f"暂无均值 · 最晚约 {_to_tz_dt(cap_dt).strftime('%H:%M')}",
            "overtime": False,
            "progress_pct": pct,
            "eta_source": "lease_cap",
        }
    return {
        "eta_remaining_sec": None,
        "eta_utc": "",
        "eta_beijing": "",
        "eta_label": "执行中（暂无历史均值）",
        "overtime": False,
        "progress_pct": None,
        "eta_source": "unknown",
    }


def _row_running_is_stale(
    rd: dict[str, Any],
    *,
    ref_utc: dt.datetime,
    cur_boot: dt.datetime | None,
    pid_checker: Callable[[int], bool],
) -> bool:
    owner_pid = int(rd.get("owner_pid") or 0)
    if cur_boot is not None:
        stored_boot = _parse_utc_iso_dt(rd.get("host_boot_utc"))
        if stored_boot is not None:
            if (cur_boot - stored_boot).total_seconds() > 30:
                return True
        else:
            started = _parse_utc_iso_dt(rd.get("started_at_utc"))
            if owner_pid <= 0 and started is not None and ref_utc >= cur_boot and (cur_boot - started).total_seconds() > 10:
                return True
    if owner_pid > 0 and not pid_checker(owner_pid):
        return True
    exp = _parse_utc_iso_dt(rd.get("lease_expires_utc"))
    if exp is not None and exp <= ref_utc:
        return True
    return False


def inspect_repo_live(
    repo_meta: dict[str, Any],
    global_cfg: dict[str, Any],
    global_dir: str | Path | None = None,
    *,
    now_utc: dt.datetime | None = None,
    upcoming_hours: float = 2.0,
    recent_limit: int = 8,
    boot_utc: dt.datetime | None = None,
    pid_checker: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Read-only 0-Token live monitor: running tasks with ETA, upcoming countdown queue, recent runs, and locks."""
    slug = str(repo_meta.get("slug") or "")
    adapter, repo_root, paths = _repo_paths(repo_meta)
    ref_utc = now_utc or utc_now()
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=dt.timezone.utc)
    else:
        ref_utc = ref_utc.astimezone(dt.timezone.utc)
    cur_boot = boot_utc if boot_utc is not None else _get_host_boot_utc()
    checker = pid_checker or _is_pid_alive
    horizon_h = max(0.5, min(168.0, float(upcoming_hours or 2.0)))

    reg = read_json(paths["registry"], {"automations": []})
    cfg = read_json(paths["config"], {"paused_all": False, "disabled_tasks": []})
    paused_all = bool(cfg.get("paused_all", False))
    disabled = set(str(x) for x in (cfg.get("disabled_tasks") or []))
    op_tz = str((reg.get("governance") or {}).get("operator_timezone") or "Asia/Shanghai")

    task_meta: dict[str, dict[str, Any]] = {}
    for entry in reg.get("automations") or []:
        if isinstance(entry, dict) and entry.get("id"):
            task_meta[str(entry["id"]).strip()] = entry

    duration_stats = _load_duration_stats(global_dir, slug, paths["db"], adapter)

    active_slots_all: list[dict[str, Any]] = []
    active_slot_by_task: dict[str, dict[str, Any]] = {}
    try:
        active_slots_all = list_active_provider_slots(global_dir)
        for sl in active_slots_all:
            owner = str(sl.get("owner") or "")
            if owner.startswith(f"{slug}:"):
                active_slot_by_task[owner.split(":", 1)[1]] = sl
    except Exception:
        pass

    active_leases: list[dict[str, Any]] = []
    lease_by_owner: dict[str, list[str]] = {}
    running_items: list[dict[str, Any]] = []
    recent_items: list[dict[str, Any]] = []

    db_path = paths["db"]
    if db_path.is_file():
        conn = sqlite3.connect(str(db_path), timeout=4.0)
        conn.row_factory = sqlite3.Row
        try:
            # Shared work_leases (pengbridge)
            has_wl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_leases'"
            ).fetchone()
            if has_wl:
                for lrow in conn.execute("SELECT * FROM work_leases ORDER BY claimed_at_utc DESC").fetchall():
                    ld = dict(lrow)
                    lexp = _parse_utc_iso_dt(ld.get("expires_at_utc"))
                    lpid = int(ld.get("pid") or 0)
                    if lexp is None or lexp <= ref_utc:
                        continue
                    if lpid > 0 and not checker(lpid):
                        continue
                    owner = str(ld.get("owner") or "")
                    scope = str(ld.get("scope_key") or "")
                    active_leases.append(
                        {
                            "scope_key": scope,
                            "owner": owner,
                            "purpose": str(ld.get("purpose") or ""),
                            "pid": lpid,
                            "expires_at_utc": str(ld.get("expires_at_utc") or ""),
                            "expires_at_beijing": _format_beijing_dt(lexp),
                        }
                    )
                    if owner:
                        lease_by_owner.setdefault(owner, []).append(scope)

            table = "automation_runs" if adapter == "pengbridge" else "slot_leases"
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if has_tbl:
                for rrow in conn.execute(
                    f"SELECT * FROM {table} WHERE status = 'running' ORDER BY started_at_utc ASC"
                ).fetchall():
                    rd = dict(rrow)
                    if _row_running_is_stale(rd, ref_utc=ref_utc, cur_boot=cur_boot, pid_checker=checker):
                        continue
                    tid = str(rd.get("task_id") or "")
                    if tid.startswith("outreach-slot:"):
                        continue
                    started_dt = _parse_utc_iso_dt(rd.get("started_at_utc"))
                    exp_dt = _parse_utc_iso_dt(rd.get("lease_expires_utc"))
                    elapsed_s = max(0, int(round((ref_utc - started_dt).total_seconds()))) if started_dt else 0
                    cap_rem_s = max(0, int(round((exp_dt - ref_utc).total_seconds()))) if exp_dt else None
                    dstat = duration_stats.get(tid) or {}
                    avg_s = dstat.get("avg_sec")
                    eta = _estimate_live_eta(
                        elapsed_sec=elapsed_s,
                        avg_sec=avg_s,
                        cap_remaining_sec=cap_rem_s,
                        ref_utc=ref_utc,
                    )
                    rid = str(rd.get("run_id") or "")
                    slot_info = active_slot_by_task.get(tid)
                    meta = task_meta.get(tid) or {}
                    running_items.append(
                        {
                            "id": rid,
                            "task_id": tid,
                            "display_name": str(meta.get("display_name") or tid),
                            "kind": "cron",
                            "slot_key": str(rd.get("slot_key") or ""),
                            "started_at_utc": str(rd.get("started_at_utc") or ""),
                            "started_at_beijing": _format_beijing_dt(started_dt, include_seconds=True) if started_dt else "",
                            "elapsed_sec": elapsed_s,
                            "elapsed_label": _format_duration_zh(elapsed_s),
                            "avg_duration_sec": avg_s,
                            "avg_duration_label": _format_duration_zh(avg_s) if avg_s else "—",
                            "avg_samples": int(dstat.get("samples") or 0),
                            "owner_pid": int(rd.get("owner_pid") or 0),
                            "runner": str(rd.get("runner") or ""),
                            "provider_key": str((slot_info or {}).get("provider_key") or ""),
                            "held_leases": list(lease_by_owner.get(f"cron:{rid}", [])),
                            **eta,
                        }
                    )

                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                order_col = "COALESCE(NULLIF(finished_at_utc, ''), started_at_utc)" if "finished_at_utc" in cols else "started_at_utc"
                for frow in conn.execute(
                    f"SELECT * FROM {table} WHERE status != 'running' AND task_id NOT LIKE 'outreach-slot:%' ORDER BY {order_col} DESC LIMIT ?",
                    (max(1, int(recent_limit)) * 2,),
                ).fetchall():
                    fd = dict(frow)
                    tid = str(fd.get("task_id") or "")
                    meta = task_meta.get(tid) or {}
                    s_dt = _parse_utc_iso_dt(fd.get("started_at_utc"))
                    f_dt = _parse_utc_iso_dt(fd.get("finished_at_utc"))
                    dur_s = None
                    if s_dt and f_dt and f_dt >= s_dt:
                        diff = round((f_dt - s_dt).total_seconds(), 1)
                        if diff > 0 or bool(fd.get("zero_token")):
                            dur_s = diff
                    recent_items.append(
                        {
                            "id": str(fd.get("run_id") or ""),
                            "task_id": tid,
                            "display_name": str(meta.get("display_name") or tid),
                            "kind": "cron",
                            "status": str(fd.get("status") or ""),
                            "runner": str(fd.get("runner") or ("0-token" if fd.get("zero_token") else "")),
                            "finished_at_utc": str(fd.get("finished_at_utc") or fd.get("started_at_utc") or ""),
                            "beijing_time": _format_beijing_dt(f_dt or s_dt) if (f_dt or s_dt) else str(fd.get("beijing_time") or ""),
                            "duration_sec": dur_s,
                            "duration_label": _format_duration_zh(dur_s) if dur_s is not None else "—",
                            "summary": str(fd.get("summary") or "")[:180],
                        }
                    )
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    # Oneshot jobs (running, pending, recent)
    upcoming_items: list[dict[str, Any]] = []
    oneshot_jobs = list_repo_oneshot_jobs(repo_meta, include_finished=True, reap_dead=False)
    window_sec = int(horizon_h * 3600)
    for oj in oneshot_jobs:
        jst = str(oj.get("status") or "")
        jid = str(oj.get("id") or "")
        jtitle = str(oj.get("title") or jid)
        payload = oj.get("payload") if isinstance(oj.get("payload"), dict) else {}
        if jst == "running":
            jpid = int(oj.get("pid") or 0)
            if jpid > 0 and not checker(jpid):
                continue
            s_dt = _parse_utc_iso_dt(oj.get("started_at_utc"))
            elapsed_s = max(0, int(round((ref_utc - s_dt).total_seconds()))) if s_dt else 0
            timeout_s = int(payload.get("timeout_sec") or 0) or None
            cap_rem_s = max(0, timeout_s - elapsed_s) if timeout_s else None
            eta = _estimate_live_eta(
                elapsed_sec=elapsed_s,
                avg_sec=None,
                cap_remaining_sec=cap_rem_s,
                ref_utc=ref_utc,
            )
            running_items.append(
                {
                    "id": jid,
                    "task_id": jid,
                    "display_name": jtitle,
                    "kind": "oneshot",
                    "slot_key": str(oj.get("kind") or "oneshot"),
                    "started_at_utc": str(oj.get("started_at_utc") or ""),
                    "started_at_beijing": _format_beijing_dt(s_dt, include_seconds=True) if s_dt else "",
                    "elapsed_sec": elapsed_s,
                    "elapsed_label": _format_duration_zh(elapsed_s),
                    "avg_duration_sec": None,
                    "avg_duration_label": f"超时上限 {_format_duration_zh(timeout_s)}" if timeout_s else "—",
                    "avg_samples": 0,
                    "owner_pid": jpid,
                    "runner": str(payload.get("runner") or oj.get("kind") or "oneshot"),
                    "provider_key": "",
                    "held_leases": list(lease_by_owner.get(f"oneshot:{jid}", [])),
                    **eta,
                }
            )
        elif jst == "pending":
            due_dt = _parse_utc_iso_dt(oj.get("run_at_utc"))
            if due_dt is not None:
                in_sec = max(0, int(round((due_dt - ref_utc).total_seconds())))
                upcoming_items.append(
                    {
                        "task_id": jid,
                        "display_name": jtitle,
                        "kind": "oneshot",
                        "next_run_utc": _to_utc_iso_str(due_dt),
                        "next_run_beijing": _format_beijing_dt(due_dt),
                        "in_sec": in_sec,
                        "in_label": "即将触发" if in_sec == 0 else _format_duration_zh(in_sec),
                        "within_window": in_sec <= window_sec,
                        "avg_duration_sec": None,
                        "avg_duration_label": "一次性",
                    }
                )
        elif jst in {"succeeded", "failed", "cancelled"}:
            s_dt = _parse_utc_iso_dt(oj.get("started_at_utc"))
            f_dt = _parse_utc_iso_dt(oj.get("finished_at_utc"))
            dur_s = round((f_dt - s_dt).total_seconds(), 1) if (s_dt and f_dt and f_dt >= s_dt) else None
            recent_items.append(
                {
                    "id": jid,
                    "task_id": jid,
                    "display_name": jtitle,
                    "kind": "oneshot",
                    "status": jst,
                    "runner": str(oj.get("kind") or "oneshot"),
                    "finished_at_utc": str(oj.get("finished_at_utc") or oj.get("started_at_utc") or ""),
                    "beijing_time": _format_beijing_dt(f_dt or s_dt) if (f_dt or s_dt) else "",
                    "duration_sec": dur_s,
                    "duration_label": _format_duration_zh(dur_s) if dur_s is not None else "—",
                    "summary": str(oj.get("result_summary") or "")[:180],
                }
            )

    # Upcoming cron runs
    next_by_task: dict[str, dict[str, Any]] = {}
    if not paused_all:
        for tid, entry in task_meta.items():
            if tid in disabled:
                continue
            cron_expr = str(entry.get("cron") or "").strip()
            if not cron_expr:
                continue
            nxt = _next_cron_run_utc(cron_expr, ref_utc, default_tz=op_tz, max_horizon_hours=168)
            if not nxt:
                continue
            dstat = duration_stats.get(tid) or {}
            avg_s = dstat.get("avg_sec")
            item = {
                "task_id": tid,
                "display_name": str(entry.get("display_name") or tid),
                "kind": "cron",
                "next_run_utc": nxt["next_run_utc"],
                "next_run_beijing": nxt["next_run_beijing"],
                "in_sec": int(nxt["in_sec"]),
                "in_label": nxt["in_label"],
                "within_window": int(nxt["in_sec"]) <= window_sec,
                "avg_duration_sec": avg_s,
                "avg_duration_label": _format_duration_zh(avg_s) if avg_s else "—",
            }
            next_by_task[tid] = item
            if item["within_window"]:
                upcoming_items.append(item)

    upcoming_items.sort(key=lambda x: (int(x.get("in_sec", 999999999)), str(x.get("task_id") or "")))
    recent_items.sort(key=lambda x: str(x.get("finished_at_utc") or ""), reverse=True)
    recent_items = recent_items[: max(1, int(recent_limit))]

    return {
        "ok": True,
        "repo_slug": slug,
        "generated_at_utc": _to_utc_iso_str(ref_utc),
        "generated_at_beijing": _format_beijing_dt(ref_utc, include_seconds=True),
        "paused_all": paused_all,
        "upcoming_hours": horizon_h,
        "running": running_items,
        "upcoming": upcoming_items,
        "next_by_task": next_by_task,
        "recent": recent_items,
        "active_leases": active_leases,
        "active_slots": active_slots_all,
    }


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

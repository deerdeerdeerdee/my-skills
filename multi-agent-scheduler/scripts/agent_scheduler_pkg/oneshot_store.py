"""Adapter-aware silent one-shot scheduled jobs for multi-agent-scheduler (v2.3)."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable

from .config_store import file_lock, read_json, utc_now, write_json_atomic

ONESHOT_FILE = "oneshot-jobs.json"
VALID_KINDS = ("disable_task", "python_script", "agent_task")
VALID_TRIGGER_MODES = ("now", "at", "in")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,79}$")
DURATION_TOKEN_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)


def _to_utc_iso(ts: dt.datetime | None = None) -> str:
    val = ts or utc_now()
    if val.tzinfo is None:
        val = val.replace(tzinfo=dt.timezone.utc)
    return val.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_iso(raw: str | None) -> dt.datetime | None:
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
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _format_beijing(ts: dt.datetime | None = None) -> str:
    val = ts or utc_now()
    if val.tzinfo is None:
        val = val.replace(tzinfo=dt.timezone.utc)
    bj = val.astimezone(dt.timezone(dt.timedelta(hours=8)))
    return bj.strftime("%Y-%m-%d %H:%M 北京时间")


def parse_relative_delay(raw: str) -> dt.timedelta:
    """Parse relative delay strings like '30m', '2h', '1d2h30m', '45s'."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("相对延时不能为空（例如 30m、2h、1d2h）")
    tokens = DURATION_TOKEN_RE.findall(text)
    cleaned = DURATION_TOKEN_RE.sub("", text).strip()
    if not tokens or cleaned:
        raise ValueError(f"无法解析相对延时：{raw!r}（支持 d/h/m/s 组合，如 30m、2h、1d2h）")
    unit_sec = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    total_sec = sum(int(num_s) * unit_sec[u.lower()] for num_s, u in tokens)
    if total_sec <= 0:
        raise ValueError("相对延时必须大于 0")
    return dt.timedelta(seconds=total_sec)


def parse_beijing_or_iso_to_utc(raw: str) -> dt.datetime:
    """Parse 'YYYY-MM-DD HH:MM[:SS]' (Beijing Asia/Shanghai) or ISO-8601 into UTC."""
    text = (raw or "").strip()
    if not text:
        return utc_now()
    if text.endswith("Z") or "+" in text[10:] or (len(text) > 19 and "-" in text[19:]):
        parsed = _parse_utc_iso(text)
        if parsed is not None:
            return parsed
    norm = text.replace("/", "-").replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            naive = dt.datetime.strptime(norm, fmt)
            bj_tz = dt.timezone(dt.timedelta(hours=8))
            return naive.replace(tzinfo=bj_tz).astimezone(dt.timezone.utc)
        except ValueError:
            continue
    raise ValueError(f"无法解析触发时间：{raw!r}（请用 YYYY-MM-DD HH:MM 北京时间或 ISO UTC）")


def _windows_no_window_kwargs(new_process_group: bool = False) -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    if new_process_group:
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    kwargs: dict[str, Any] = {"creationflags": flags}
    si_cls = getattr(subprocess, "STARTUPINFO", None)
    if si_cls is not None:
        si = si_cls()
        si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
        si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = si
    return kwargs


def _resolve_repo_oneshot_paths(repo_meta: dict[str, Any]) -> tuple[str, Path, Path, Path]:
    """Return (adapter, repo_root, store_path, log_dir) for either pengbridge or standard repo."""
    adapter = str(repo_meta.get("adapter") or "standard").strip().lower()
    repo_root = Path(str(repo_meta.get("path") or "")).expanduser().resolve()
    state_rel = str(repo_meta.get("state_rel") or (".soho-state" if adapter == "pengbridge" else ".agent-scheduler"))
    sdir = (repo_root / state_rel).resolve()
    if adapter == "pengbridge":
        store_path = sdir / "automations" / ONESHOT_FILE
        log_dir = sdir / "automations" / "oneshot-logs"
    else:
        store_path = sdir / ONESHOT_FILE
        log_dir = sdir / "oneshot-logs"
    return adapter, repo_root, store_path, log_dir


def _pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                **_windows_no_window_kwargs(False),
            )
            return str(pid) in (proc.stdout or "")
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _load_store(store_path: Path) -> dict[str, Any]:
    raw = read_json(store_path, {"schema_version": 1, "jobs": []})
    if not isinstance(raw, dict) or not isinstance(raw.get("jobs"), list):
        return {"schema_version": 1, "jobs": []}
    return raw


def _save_store(store_path: Path, data: dict[str, Any]) -> Path:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "updated_at_utc": _to_utc_iso(),
        "jobs": list(data.get("jobs") or []),
    }
    write_json_atomic(store_path, payload)
    return store_path


def list_repo_oneshot_jobs(
    repo_meta: dict[str, Any],
    *,
    include_finished: bool = True,
    reap_dead: bool = False,
) -> list[dict[str, Any]]:
    _, _, store_path, _ = _resolve_repo_oneshot_paths(repo_meta)
    if not store_path.is_file():
        return []
    data = _load_store(store_path)
    jobs = [dict(j) for j in (data.get("jobs") or []) if isinstance(j, dict)]
    dirty = False
    if reap_dead:
        for j in jobs:
            if j.get("status") == "running":
                pid = int(j.get("pid") or 0)
                if pid and not _pid_alive(pid):
                    j["status"] = "failed"
                    j["pid"] = None
                    j["finished_at_utc"] = _to_utc_iso()
                    j["result_summary"] = f"检测到后台进程 pid={pid} 已退出"
                    dirty = True
        if dirty:
            with file_lock(store_path.with_suffix(".json.lock")):
                data["jobs"] = jobs
                _save_store(store_path, data)
    if not include_finished:
        jobs = [j for j in jobs if j.get("status") in ("pending", "running")]
    # Sort: running -> pending (earliest first) -> finished (newest first)
    order_rank = {"running": 0, "pending": 1, "failed": 2, "succeeded": 3, "cancelled": 4}
    jobs.sort(key=lambda j: (order_rank.get(str(j.get("status") or ""), 9), str(j.get("run_at_utc") or "")))
    return jobs


def _kick_os_tick_for_repo(adapter: str, repo_root: Path) -> str | None:
    """Ask Windows Task Scheduler to trigger the repo's silent tick under svchost."""
    if sys.platform != "win32":
        return None
    candidates: list[str] = []
    if adapter == "pengbridge":
        candidates.append(r"\PengBridge\AutomationTick")
    else:
        safe_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", repo_root.name).strip("_") or "repo"
        candidates.extend([f"\\AgentScheduler\\{safe_slug}", f"\\AgentScheduler\\{repo_root.name}"])
    for tname in candidates:
        try:
            q = subprocess.run(
                ["schtasks", "/Query", "/TN", tname],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                **_windows_no_window_kwargs(False),
            )
            if q.returncode != 0:
                continue
            r = subprocess.run(
                ["schtasks", "/Run", "/TN", tname],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                **_windows_no_window_kwargs(False),
            )
            if r.returncode == 0:
                return tname
        except Exception:
            continue
    return None


def _spawn_direct_oneshot_worker(adapter: str, repo_root: Path, store_path: Path, job_id: str) -> int:
    if adapter == "pengbridge" and (repo_root / "scripts" / "oneshot_jobs.py").is_file():
        cmd = [
            sys.executable,
            str(repo_root / "scripts" / "oneshot_jobs.py"),
            "execute",
            "--id",
            job_id,
            "--state-dir",
            str(store_path.parent.parent),
        ]
    else:
        cmd = [
            sys.executable,
            "-m",
            "agent_scheduler_pkg.oneshot_store",
            "execute",
            "--store",
            str(store_path),
            "--repo-root",
            str(repo_root),
            "--adapter",
            adapter,
            "--id",
            job_id,
        ]
    kwargs: dict[str, Any] = {
        "cwd": str(repo_root),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs.update(_windows_no_window_kwargs(new_process_group=True))
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    return int(proc.pid)


def add_repo_oneshot_job(
    repo_meta: dict[str, Any],
    *,
    job_id: str,
    title: str,
    kind: str,
    payload: dict[str, Any],
    trigger_mode: str = "at",
    run_at: str = "",
    run_in: str = "",
    notify_telegram: bool = True,
    overwrite: bool = False,
    dispatch_now_fn: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    jid = re.sub(r"[^A-Za-z0-9._-]+", "-", (job_id or "").strip()).strip("-")[:78]
    if not jid or not ID_RE.match(jid):
        raise ValueError(f"非法一次性任务 ID：{job_id!r}")
    if kind not in VALID_KINDS:
        raise ValueError(f"不支持的一次性任务类型：{kind!r}")
    mode = (trigger_mode or "at").strip().lower()
    if mode not in VALID_TRIGGER_MODES:
        raise ValueError(f"不支持的触发模式：{mode!r}（仅支持 now / at / in）")

    now_utc = utc_now()
    if mode == "now":
        due_utc = now_utc
    elif mode == "in":
        due_utc = now_utc + parse_relative_delay(run_in)
    else:
        due_utc = parse_beijing_or_iso_to_utc(run_at) if (run_at or "").strip() else now_utc

    adapter, repo_root, store_path, log_dir = _resolve_repo_oneshot_paths(repo_meta)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{jid}.log"

    with file_lock(store_path.with_suffix(".json.lock")):
        data = _load_store(store_path)
        jobs = list(data.get("jobs") or [])
        existing_idx = next((i for i, j in enumerate(jobs) if isinstance(j, dict) and j.get("id") == jid), None)
        if existing_idx is not None and not overwrite:
            raise ValueError(f"一次性任务 `{jid}` 已存在（请换新 ID 或勾选覆盖）")
        job: dict[str, Any] = {
            "id": jid,
            "title": (title or jid).strip(),
            "kind": kind,
            "payload": dict(payload or {}),
            "trigger_mode": mode,
            "run_at_utc": _to_utc_iso(due_utc),
            "run_at_beijing": _format_beijing(due_utc),
            "status": "pending",
            "pid": None,
            "notify_telegram": bool(notify_telegram),
            "log_path": str(log_path),
            "result_summary": "",
            "created_at_utc": _to_utc_iso(now_utc),
            "started_at_utc": "",
            "finished_at_utc": "",
        }
        if existing_idx is not None:
            jobs[existing_idx] = job
        else:
            jobs.append(job)
        data["jobs"] = jobs
        _save_store(store_path, data)

    dispatch_info: dict[str, Any] | None = None
    if mode == "now":
        if dispatch_now_fn is not None:
            dispatch_info = dispatch_now_fn(repo_meta, jid)
        else:
            dispatch_info = dispatch_repo_oneshot_now(repo_meta, jid)
        if dispatch_info:
            job["status"] = str(dispatch_info.get("status") or job["status"])
            job["pid"] = dispatch_info.get("pid")

    return {"ok": True, "job": job, "dispatch": dispatch_info}


def dispatch_repo_oneshot_now(
    repo_meta: dict[str, Any],
    job_id: str,
    *,
    prefer_os_tick: bool = True,
) -> dict[str, Any]:
    adapter, repo_root, store_path, _ = _resolve_repo_oneshot_paths(repo_meta)
    now_utc = utc_now()
    with file_lock(store_path.with_suffix(".json.lock")):
        data = _load_store(store_path)
        job = next((j for j in (data.get("jobs") or []) if isinstance(j, dict) and j.get("id") == job_id), None)
        if not job:
            return {"ok": False, "error": f"未找到一次性任务：{job_id}"}
        job["status"] = "pending"
        job["pid"] = None
        job["run_at_utc"] = _to_utc_iso(now_utc)
        job["run_at_beijing"] = _format_beijing(now_utc)
        _save_store(store_path, data)

    if prefer_os_tick:
        tick_name = _kick_os_tick_for_repo(adapter, repo_root)
        if tick_name:
            return {"ok": True, "id": job_id, "status": "dispatched_via_tick", "via": tick_name, "pid": None, "silent": True}

    pid = _spawn_direct_oneshot_worker(adapter, repo_root, store_path, job_id)
    with file_lock(store_path.with_suffix(".json.lock")):
        data = _load_store(store_path)
        for j in data.get("jobs") or []:
            if isinstance(j, dict) and j.get("id") == job_id:
                j["status"] = "running"
                j["pid"] = int(pid)
                j["started_at_utc"] = _to_utc_iso()
                break
        _save_store(store_path, data)
    return {"ok": True, "id": job_id, "status": "running", "via": "direct_spawn", "pid": pid, "silent": True}


def cancel_repo_oneshot_job(repo_meta: dict[str, Any], job_id: str) -> dict[str, Any]:
    _, _, store_path, _ = _resolve_repo_oneshot_paths(repo_meta)
    with file_lock(store_path.with_suffix(".json.lock")):
        data = _load_store(store_path)
        target = next((j for j in (data.get("jobs") or []) if isinstance(j, dict) and j.get("id") == job_id), None)
        if not target:
            return {"ok": False, "error": f"未找到一次性任务：{job_id}"}
        if target.get("status") in ("succeeded", "cancelled"):
            return {"ok": True, "job": target}
        target["status"] = "cancelled"
        target["finished_at_utc"] = _to_utc_iso()
        target["result_summary"] = "已由用户或控制台取消"
        _save_store(store_path, data)
        return {"ok": True, "job": dict(target)}


def prune_repo_oneshot_jobs(repo_meta: dict[str, Any]) -> dict[str, Any]:
    """Remove succeeded/failed/cancelled one-shot history while preserving pending/running jobs."""
    _, _, store_path, _ = _resolve_repo_oneshot_paths(repo_meta)
    if not store_path.is_file():
        return {"ok": True, "removed": 0, "remaining": 0}
    with file_lock(store_path.with_suffix(".json.lock")):
        data = _load_store(store_path)
        before = list(data.get("jobs") or [])
        kept = [j for j in before if isinstance(j, dict) and j.get("status") in ("pending", "running")]
        removed = len(before) - len(kept)
        data["jobs"] = kept
        _save_store(store_path, data)
    return {"ok": True, "removed": removed, "remaining": len(kept)}


def read_repo_oneshot_log_tail(repo_meta: dict[str, Any], job_id: str, *, lines: int = 80) -> dict[str, Any]:
    _, repo_root, store_path, log_dir = _resolve_repo_oneshot_paths(repo_meta)
    data = _load_store(store_path)
    job = next((j for j in (data.get("jobs") or []) if isinstance(j, dict) and j.get("id") == job_id), None)
    if not job:
        return {"ok": False, "error": f"未找到一次性任务：{job_id}"}
    candidates = [Path(str(job.get("log_path") or (log_dir / f"{job_id}.log")))]
    # Also surface sibling run.log if python_script writes into its own wave directory
    script_rel = str((job.get("payload") or {}).get("script") or "").strip()
    if script_rel:
        sp = Path(script_rel)
        if not sp.is_absolute():
            sp = (repo_root / sp).resolve()
        sib_log = sp.parent / "run.log"
        if sib_log.is_file():
            candidates.insert(0, sib_log)
    for lp in candidates:
        if lp.is_file():
            text = lp.read_text(encoding="utf-8", errors="replace")
            tail_lines = text.splitlines()[-max(1, min(int(lines), 400)) :]
            return {
                "ok": True,
                "id": job_id,
                "status": job.get("status"),
                "log_path": str(lp),
                "lines": tail_lines,
                "text": "\n".join(tail_lines),
            }
    return {
        "ok": True,
        "id": job_id,
        "status": job.get("status"),
        "log_path": str(candidates[-1]),
        "lines": [],
        "text": "（尚无日志输出）",
    }


def execute_standard_oneshot_job(
    *,
    store_path: Path,
    repo_root: Path,
    adapter: str,
    job_id: str,
) -> dict[str, Any]:
    """Execute one pending job synchronously (used by standard repo tick / direct worker)."""
    with file_lock(store_path.with_suffix(".json.lock")):
        data = _load_store(store_path)
        job = next((j for j in (data.get("jobs") or []) if isinstance(j, dict) and j.get("id") == job_id), None)
        if not job:
            return {"ok": False, "id": job_id, "error": "not_found"}
        if job.get("status") in ("succeeded", "cancelled"):
            return {"ok": True, "id": job_id, "status": job.get("status"), "skipped": True}
        job["status"] = "running"
        job["pid"] = int(os.getpid())
        job["started_at_utc"] = _to_utc_iso()
        _save_store(store_path, data)

    kind = str(job.get("kind") or "")
    payload = dict(job.get("payload") or {})
    log_path = Path(str(job.get("log_path") or (store_path.parent / "oneshot-logs" / f"{job_id}.log")))
    log_path.parent.mkdir(parents=True, exist_ok=True)
    ok = False
    summary = ""
    try:
        if kind == "disable_task":
            from .repo_adapter import toggle_repo_task

            tid = str(payload.get("task_id") or "").strip()
            meta = {"path": str(repo_root), "adapter": adapter}
            res = toggle_repo_task(meta, tid, enabled=False)
            ok = bool(res.get("ok"))
            summary = f"已按时自动暂停任务 `{tid}`" if ok else str(res.get("error") or "disable failed")
        elif kind == "python_script":
            script_rel = str(payload.get("script") or "").strip()
            sp = Path(script_rel)
            if not sp.is_absolute():
                sp = (repo_root / sp).resolve()
            if not sp.is_file():
                ok, summary = False, f"脚本不存在：{sp}"
            else:
                args = [str(a) for a in (payload.get("args") or [])]
                timeout_sec = int(payload.get("timeout_sec") or 10800)
                with log_path.open("a", encoding="utf-8") as lf:
                    proc = subprocess.Popen(
                        [sys.executable, str(sp), *args],
                        cwd=str(repo_root),
                        stdin=subprocess.DEVNULL,
                        stdout=lf,
                        stderr=subprocess.STDOUT,
                        **_windows_no_window_kwargs(new_process_group=True),
                    )
                    rc = proc.wait(timeout=timeout_sec)
                ok = rc == 0
                summary = f"脚本执行成功（exit=0）" if ok else f"脚本退出码={rc}"
        else:
            ok, summary = False, f"当前标准执行器暂不支持类型：{kind}"
    except Exception as exc:
        ok, summary = False, f"执行异常：{exc}"

    with file_lock(store_path.with_suffix(".json.lock")):
        data = _load_store(store_path)
        for j in data.get("jobs") or []:
            if isinstance(j, dict) and j.get("id") == job_id:
                j["status"] = "succeeded" if ok else "failed"
                j["pid"] = None
                j["finished_at_utc"] = _to_utc_iso()
                j["result_summary"] = summary
                break
        _save_store(store_path, data)
    return {"ok": ok, "id": job_id, "status": "succeeded" if ok else "failed", "summary": summary}


def process_due_standard_oneshot_jobs(
    repo_meta: dict[str, Any],
    *,
    now_utc: dt.datetime | None = None,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    adapter, repo_root, store_path, _ = _resolve_repo_oneshot_paths(repo_meta)
    if not store_path.is_file():
        return []
    ref = now_utc or utc_now()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=dt.timezone.utc)
    jobs = list_repo_oneshot_jobs(repo_meta, include_finished=False, reap_dead=True)
    results: list[dict[str, Any]] = []
    for job in jobs:
        if job.get("status") != "pending":
            continue
        due = _parse_utc_iso(job.get("run_at_utc"))
        if due is None or due > ref:
            continue
        jid = str(job.get("id") or "")
        if dry_run:
            results.append({"ok": True, "id": jid, "status": "would_run"})
            continue
        results.append(
            execute_standard_oneshot_job(
                store_path=store_path,
                repo_root=repo_root,
                adapter=adapter,
                job_id=jid,
            )
        )
    return results


def main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(description="Execute one silent one-shot job")
    sub = p.add_subparsers(dest="cmd", required=True)
    p_ex = sub.add_parser("execute")
    p_ex.add_argument("--store", required=True)
    p_ex.add_argument("--repo-root", required=True)
    p_ex.add_argument("--adapter", default="standard")
    p_ex.add_argument("--id", required=True)
    args = p.parse_args(argv)
    if args.cmd == "execute":
        res = execute_standard_oneshot_job(
            store_path=Path(args.store),
            repo_root=Path(args.repo_root),
            adapter=args.adapter,
            job_id=args.id,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

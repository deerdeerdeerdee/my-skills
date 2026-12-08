"""Unified headless runner execution, provider pools, cross-process semaphores, and process-tree cleanup."""
from __future__ import annotations

from contextlib import contextmanager
import copy
import datetime as dt
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable, Iterator
import uuid

from .config_store import (
    file_lock,
    open_health_db,
    read_json,
    resolve_global_dir,
    to_utc_iso,
    utc_now,
    write_json_atomic,
)

BALANCE_OR_AUTH_RE = re.compile(
    r"(?:INSUFFICIENT_BALANCE|insufficient(?:\s+account)?\s+balance|余额不足|out of credits?|"
    r"insufficient[ _-]?credits?|credits?(?:\s+balance)?\s+(?:is\s+)?(?:too\s+)?low|"
    r"API error \(40[13]\)|\b403\b|\b401\b|invalid api key|unauthorized)",
    re.IGNORECASE,
)
AGY_ROLLING_CREDITS_RE = re.compile(
    r"(?:credits?(?:\s+balance)?\s+(?:is\s+)?(?:too\s+)?low|out of credits?|insufficient[ _-]?credits?)",
    re.IGNORECASE,
)
AUTH_HARD_RE = re.compile(
    r"(?:API error \(40[13]\)|\b40[13]\b|invalid api key|unauthorized)",
    re.IGNORECASE,
)
RATE_OR_TRANSIENT_RE = re.compile(
    r"(?:API error \((?:429|50[234])\)|\b(?:429|502|503|504)\b|Service temporarily unavailable|"
    r"quota|rate[ _-]?limit|resource_exhausted|overloaded|capacity|usage limit|limit exceeded)",
    re.IGNORECASE,
)
TIMEOUT_RE = re.compile(r"(?:timed?\s*out|timeout)", re.IGNORECASE)


def classify_provider_error(err_text: str, *, provider_key: str = "") -> str:
    txt = str(err_text or "").strip()
    if not txt:
        return "error"
    pkey = (provider_key or "").strip().lower()
    if (pkey == "agy" or pkey.startswith("agy:")) and AGY_ROLLING_CREDITS_RE.search(txt) and not AUTH_HARD_RE.search(txt):
        return "rolling_quota"
    if BALANCE_OR_AUTH_RE.search(txt):
        return "balance_or_auth"
    if RATE_OR_TRANSIENT_RE.search(txt):
        return "rate_or_transient"
    if TIMEOUT_RE.search(txt):
        return "timeout"
    return "error"


def get_provider_health(
    global_dir: str | Path | None = None,
    *,
    now_utc: dt.datetime | None = None,
) -> dict[str, dict[str, Any]]:
    ref_iso = to_utc_iso(now_utc or utc_now())
    out: dict[str, dict[str, Any]] = {}
    with open_health_db(global_dir) as conn:
        for row in conn.execute("SELECT * FROM provider_health ORDER BY provider_key").fetchall():
            d = dict(row)
            status = str(d.get("status") or "healthy")
            cd_until = str(d.get("cooldown_until_utc") or "")
            in_cooldown = status == "cooldown" and bool(cd_until and cd_until > ref_iso)
            effective_status = status
            if status == "cooldown" and not in_cooldown:
                effective_status = "healthy"
            d["in_cooldown"] = in_cooldown
            d["effective_status"] = effective_status
            out[str(d["provider_key"])] = d
    return out


def record_provider_outcome(
    global_dir: str | Path | None,
    provider_key: str,
    *,
    ok: bool,
    error_text: str = "",
    cooldown_minutes: int = 30,
    error_cooldown_minutes: int = 15,
    rolling_quota_cooldown_minutes: int = 60,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    ref = now_utc or utc_now()
    ref_iso = to_utc_iso(ref)
    key = (provider_key or "").strip()
    if not key:
        return {"ok": False, "error": "empty provider_key"}

    with open_health_db(global_dir) as conn:
        row = conn.execute("SELECT * FROM provider_health WHERE provider_key = ?", (key,)).fetchone()
        prev_fail = int(row["consecutive_failures"]) if row else 0
        total_calls = (int(row["total_calls"]) if row else 0) + 1
        total_fails = int(row["total_failures"]) if row else 0

        if ok:
            status = "healthy"
            cd_until = ""
            consec = 0
            err_kind = ""
            err_msg = ""
        else:
            total_fails += 1
            consec = prev_fail + 1
            err_kind = classify_provider_error(error_text, provider_key=key)
            err_msg = (error_text or err_kind)[:400]
            if err_kind == "rolling_quota":
                status = "cooldown"
                cd_until = to_utc_iso(ref + dt.timedelta(minutes=max(1, int(rolling_quota_cooldown_minutes))))
            elif err_kind == "balance_or_auth":
                status = "disabled_balance"
                cd_until = ""
            elif err_kind == "rate_or_transient":
                status = "cooldown"
                cd_until = to_utc_iso(ref + dt.timedelta(minutes=max(1, int(cooldown_minutes))))
            elif consec >= 2:
                status = "cooldown"
                cd_until = to_utc_iso(ref + dt.timedelta(minutes=max(1, int(error_cooldown_minutes))))
            else:
                status = "healthy"
                cd_until = ""

        conn.execute(
            """
            INSERT INTO provider_health (
                provider_key, status, cooldown_until_utc, consecutive_failures,
                last_error_kind, last_error, total_calls, total_failures, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider_key) DO UPDATE SET
                status = excluded.status,
                cooldown_until_utc = excluded.cooldown_until_utc,
                consecutive_failures = excluded.consecutive_failures,
                last_error_kind = excluded.last_error_kind,
                last_error = excluded.last_error,
                total_calls = excluded.total_calls,
                total_failures = excluded.total_failures,
                updated_at_utc = excluded.updated_at_utc
            """,
            (key, status, cd_until, consec, err_kind, err_msg, total_calls, total_fails, ref_iso),
        )
        conn.commit()
    return {
        "provider_key": key,
        "status": status,
        "cooldown_until_utc": cd_until,
        "consecutive_failures": consec,
        "last_error_kind": err_kind,
    }


def set_provider_manual_status(
    global_dir: str | Path | None,
    provider_key: str,
    *,
    enabled: bool,
    reason: str = "",
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    ref_iso = to_utc_iso(now_utc or utc_now())
    key = (provider_key or "").strip()
    status = "healthy" if enabled else "disabled_manual"
    with open_health_db(global_dir) as conn:
        row = conn.execute("SELECT * FROM provider_health WHERE provider_key = ?", (key,)).fetchone()
        total_calls = int(row["total_calls"]) if row else 0
        total_fails = int(row["total_failures"]) if row else 0
        conn.execute(
            """
            INSERT INTO provider_health (
                provider_key, status, cooldown_until_utc, consecutive_failures,
                last_error_kind, last_error, total_calls, total_failures, updated_at_utc
            ) VALUES (?, ?, '', 0, ?, ?, ?, ?, ?)
            ON CONFLICT(provider_key) DO UPDATE SET
                status = excluded.status,
                cooldown_until_utc = '',
                consecutive_failures = 0,
                last_error_kind = excluded.last_error_kind,
                last_error = excluded.last_error,
                updated_at_utc = excluded.updated_at_utc
            """,
            (key, status, "manual" if not enabled else "", reason if not enabled else "", total_calls, total_fails, ref_iso),
        )
        conn.commit()
    return {"ok": True, "provider_key": key, "status": status}


def reset_provider_health(
    global_dir: str | Path | None,
    provider_key: str = "",
    *,
    now_utc: dt.datetime | None = None,
) -> int:
    ref_iso = to_utc_iso(now_utc or utc_now())
    with open_health_db(global_dir) as conn:
        if (provider_key or "").strip():
            cur = conn.execute(
                """
                UPDATE provider_health
                SET status = 'healthy', cooldown_until_utc = '', consecutive_failures = 0,
                    last_error_kind = '', last_error = '', updated_at_utc = ?
                WHERE provider_key = ?
                """,
                (ref_iso, provider_key.strip()),
            )
        else:
            cur = conn.execute(
                """
                UPDATE provider_health
                SET status = 'healthy', cooldown_until_utc = '', consecutive_failures = 0,
                    last_error_kind = '', last_error = '', updated_at_utc = ?
                """,
                (ref_iso,),
            )
        conn.commit()
        return int(cur.rowcount)


def get_task_breaker(
    global_dir: str | Path | None,
    repo_slug: str,
    task_id: str,
) -> dict[str, Any]:
    with open_health_db(global_dir) as conn:
        row = conn.execute(
            "SELECT * FROM task_circuit_breakers WHERE repo_slug = ? AND task_id = ?",
            (repo_slug, task_id),
        ).fetchone()
        if not row:
            return {
                "repo_slug": repo_slug,
                "task_id": task_id,
                "consecutive_failures": 0,
                "circuit_broken": False,
                "tripped_at_utc": "",
                "tripped_from_profile": "",
                "last_reason": "",
            }
        d = dict(row)
        d["circuit_broken"] = bool(d.get("circuit_broken"))
        return d


def record_task_quality_outcome(
    global_dir: str | Path | None,
    repo_slug: str,
    task_id: str,
    *,
    profile_name: str,
    passed: bool,
    reason: str = "",
    break_after: int = 2,
    count_for_breaker: bool = True,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    ref_iso = to_utc_iso(now_utc or utc_now())
    with open_health_db(global_dir) as conn:
        row = conn.execute(
            "SELECT * FROM task_circuit_breakers WHERE repo_slug = ? AND task_id = ?",
            (repo_slug, task_id),
        ).fetchone()
        prev_fail = int(row["consecutive_failures"]) if row else 0
        was_broken = bool(row["circuit_broken"]) if row else False
        tripped_at = str(row["tripped_at_utc"]) if row else ""
        tripped_from = str(row["tripped_from_profile"]) if row else ""

        if passed:
            consec = 0
            broken = was_broken
        elif not count_for_breaker:
            consec = prev_fail
            broken = was_broken
        else:
            consec = prev_fail + 1
            if consec >= max(1, int(break_after)):
                broken = True
                if not was_broken:
                    tripped_at = ref_iso
                    tripped_from = profile_name
            else:
                broken = was_broken

        conn.execute(
            """
            INSERT INTO task_circuit_breakers (
                repo_slug, task_id, consecutive_failures, circuit_broken,
                tripped_at_utc, tripped_from_profile, last_reason, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(repo_slug, task_id) DO UPDATE SET
                consecutive_failures = excluded.consecutive_failures,
                circuit_broken = excluded.circuit_broken,
                tripped_at_utc = excluded.tripped_at_utc,
                tripped_from_profile = excluded.tripped_from_profile,
                last_reason = excluded.last_reason,
                updated_at_utc = excluded.updated_at_utc
            """,
            (repo_slug, task_id, consec, 1 if broken else 0, tripped_at, tripped_from, reason[:300], ref_iso),
        )
        conn.commit()
    return {
        "repo_slug": repo_slug,
        "task_id": task_id,
        "consecutive_failures": consec,
        "circuit_broken": broken,
        "newly_tripped": (not was_broken) and broken,
        "tripped_from_profile": tripped_from,
    }


def reset_task_breaker(
    global_dir: str | Path | None,
    repo_slug: str,
    task_id: str,
    *,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    ref_iso = to_utc_iso(now_utc or utc_now())
    with open_health_db(global_dir) as conn:
        conn.execute(
            """
            INSERT INTO task_circuit_breakers (
                repo_slug, task_id, consecutive_failures, circuit_broken,
                tripped_at_utc, tripped_from_profile, last_reason, updated_at_utc
            ) VALUES (?, ?, 0, 0, '', '', 'manual_reset', ?)
            ON CONFLICT(repo_slug, task_id) DO UPDATE SET
                consecutive_failures = 0,
                circuit_broken = 0,
                tripped_at_utc = '',
                tripped_from_profile = '',
                last_reason = 'manual_reset',
                updated_at_utc = excluded.updated_at_utc
            """,
            (repo_slug, task_id, ref_iso),
        )
        conn.commit()
    return {"ok": True, "repo_slug": repo_slug, "task_id": task_id, "circuit_broken": False}


def _kill_process_tree(pid: int) -> None:
    if pid <= 0:
        return
    if sys.platform == "win32":
        cno = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
                creationflags=cno,
            )
        except OSError:
            pass
    else:
        import signal

        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def run_subprocess_tree(
    cmd: list[str],
    stdin_text: str,
    cwd: Path,
    timeout_s: float,
    *,
    env: dict[str, str] | None = None,
    kill_tree_fn: Callable[[int], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run subprocess in an isolated process group/tree so timeouts cleanly terminate orphaned grandchildren."""
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if env is not None:
        kwargs["env"] = env
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **kwargs)
    try:
        out, err = proc.communicate(input=stdin_text, timeout=max(0.1, float(timeout_s)))
    except subprocess.TimeoutExpired as exc:
        killer = kill_tree_fn or _kill_process_tree
        try:
            killer(proc.pid)
        finally:
            try:
                proc.kill()
            except OSError:
                pass
        out_str = exc.output.decode("utf-8", errors="replace") if isinstance(exc.output, bytes) else (exc.output or "")
        err_str = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        try:
            rem_out, rem_err = proc.communicate(timeout=2)
            out_str = rem_out or out_str
            err_str = rem_err or err_str
        except (subprocess.TimeoutExpired, OSError, ValueError):
            for stream in (proc.stdout, proc.stderr, proc.stdin):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        raise subprocess.TimeoutExpired(cmd, timeout_s, output=out_str, stderr=err_str) from exc
    return subprocess.CompletedProcess(cmd, int(proc.returncode or 0), out or "", err or "")


def _slots_paths(gdir: Path) -> tuple[Path, Path]:
    lock_dir = gdir / "locks"
    return lock_dir / "provider-slots.json", lock_dir / "provider-slots.lock"


def _prune_expired_slots(slots: list[dict[str, Any]], ref_iso: str) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for item in slots:
        if not isinstance(item, dict):
            continue
        exp = str(item.get("expires_at_utc") or "")
        if exp and exp > ref_iso:
            kept.append(item)
    return kept


def list_active_provider_slots(
    global_dir: str | Path | None = None,
    *,
    now_utc: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    gdir = resolve_global_dir(global_dir)
    slots_path, lock_path = _slots_paths(gdir)
    if not slots_path.is_file():
        return []
    ref_iso = to_utc_iso(now_utc or utc_now())
    with file_lock(lock_path):
        data = read_json(slots_path, {"slots": []})
        return _prune_expired_slots(data.get("slots") or [], ref_iso)


def try_acquire_provider_slot(
    global_dir: str | Path | None,
    provider_key: str,
    max_concurrency: int,
    *,
    owner: str = "",
    ttl_seconds: int = 360,
    now_utc: dt.datetime | None = None,
) -> str | None:
    gdir = resolve_global_dir(global_dir)
    slots_path, lock_path = _slots_paths(gdir)
    ref = now_utc or utc_now()
    ref_iso = to_utc_iso(ref)
    exp_iso = to_utc_iso(ref + dt.timedelta(seconds=max(10, int(ttl_seconds))))
    cap = max(1, int(max_concurrency))

    with file_lock(lock_path):
        data = read_json(slots_path, {"slots": []})
        active = _prune_expired_slots(data.get("slots") or [], ref_iso)
        cur_count = sum(1 for s in active if str(s.get("provider_key") or "") == provider_key)
        if cur_count >= cap:
            write_json_atomic(slots_path, {"slots": active})
            return None
        slot_id = f"slot-{uuid.uuid4().hex[:10]}"
        active.append(
            {
                "slot_id": slot_id,
                "provider_key": provider_key,
                "owner": owner,
                "acquired_at_utc": ref_iso,
                "expires_at_utc": exp_iso,
            }
        )
        write_json_atomic(slots_path, {"slots": active})
        return slot_id


def release_provider_slot(global_dir: str | Path | None, slot_id: str | None) -> bool:
    if not slot_id:
        return False
    gdir = resolve_global_dir(global_dir)
    slots_path, lock_path = _slots_paths(gdir)
    if not slots_path.is_file():
        return False
    with file_lock(lock_path):
        data = read_json(slots_path, {"slots": []})
        old_slots = data.get("slots") or []
        new_slots = [s for s in old_slots if isinstance(s, dict) and s.get("slot_id") != slot_id]
        if len(new_slots) != len(old_slots):
            write_json_atomic(slots_path, {"slots": new_slots})
            return True
    return False


@contextmanager
def provider_slot_context(
    global_dir: str | Path | None,
    provider_key: str,
    max_concurrency: int,
    *,
    owner: str = "",
    ttl_seconds: int = 360,
    wait_seconds: float = 0.0,
    now_utc: dt.datetime | None = None,
) -> Iterator[str | None]:
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    slot_id = try_acquire_provider_slot(
        global_dir,
        provider_key,
        max_concurrency,
        owner=owner,
        ttl_seconds=ttl_seconds,
        now_utc=now_utc,
    )
    while slot_id is None and time.monotonic() < deadline:
        time.sleep(0.2)
        slot_id = try_acquire_provider_slot(
            global_dir,
            provider_key,
            max_concurrency,
            owner=owner,
            ttl_seconds=ttl_seconds,
            now_utc=None if now_utc is None else now_utc,
        )
    try:
        yield slot_id
    finally:
        if slot_id is not None:
            release_provider_slot(global_dir, slot_id)


def resolve_effective_dsh_candidates(
    global_cfg: dict[str, Any],
    *,
    pool_name: str = "dsh_default",
    discovered_providers: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    pool = (global_cfg.get("provider_pools") or {}).get(pool_name) or {}
    routes = [copy.deepcopy(r) for r in (pool.get("routes") or []) if isinstance(r, dict) and r.get("provider")]
    routes.sort(key=lambda r: (int(r.get("priority", 99)), str(r.get("provider") or "")))
    seen = {str(r["provider"]) for r in routes}

    if bool(pool.get("auto_discover", True)) and isinstance(discovered_providers, dict):
        for pname, meta in discovered_providers.items():
            if not isinstance(meta, dict) or meta.get("is_builtin") or pname in seen:
                continue
            routes.append(
                {
                    "provider": pname,
                    "enabled": True,
                    "max_concurrency": 2,
                    "priority": 90,
                    "source": "auto-discovered",
                }
            )
            seen.add(pname)
    return routes


def execute_profile_targets(
    *,
    global_dir: str | Path | None,
    global_cfg: dict[str, Any],
    profile_name: str,
    prompt: str,
    repo_root: Path,
    state_dir: Path,
    timeout_s: int = 300,
    owner: str = "task",
    invoke_target_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    discover_providers_fn: Callable[[], dict[str, Any]] | None = None,
    concurrency_wait_seconds: float = 0.0,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    ref = now_utc or utc_now()
    profiles = global_cfg.get("profiles") or {}
    prof_obj = profiles.get(profile_name) or {}
    targets = [copy.deepcopy(t) for t in (prof_obj.get("targets") or []) if isinstance(t, dict) and t.get("enabled", True)]
    if not targets:
        return {"ok": False, "error": f"Profile {profile_name!r} has no enabled targets", "attempts": []}

    health = get_provider_health(gdir, now_utc=ref)
    cd_rate = int(global_cfg.get("cooldown_minutes_rate_limit", 30))
    cd_err = int(global_cfg.get("cooldown_minutes_error", 15))
    attempts: list[dict[str, Any]] = []
    discovered = discover_providers_fn() if discover_providers_fn else None

    for tgt in targets:
        agent = str(tgt.get("agent") or "").strip().lower()
        target_id = str(tgt.get("id") or agent)
        model = str(tgt.get("model") or "").strip()
        effort = str(tgt.get("effort") or "").strip()

        if agent == "dsh" and str(tgt.get("provider_pool") or "").strip():
            pool_name = str(tgt["provider_pool"]).strip()
            candidates = resolve_effective_dsh_candidates(
                global_cfg, pool_name=pool_name, discovered_providers=discovered
            )
            candidate_specs = [
                {
                    "provider": str(c["provider"]),
                    "enabled": bool(c.get("enabled", True)),
                    "max_concurrency": int(c.get("max_concurrency", 2)),
                    "model": str(c.get("model") or model),
                    "effort": str(c.get("effort") or effort),
                    "disabled_reason": str(c.get("disabled_reason") or ""),
                }
                for c in candidates
            ]
        else:
            prov_name = str(tgt.get("provider") or ("native" if agent == "agy" else "cc-switch")).strip()
            candidate_specs = [
                {
                    "provider": prov_name,
                    "enabled": True,
                    "max_concurrency": int(tgt.get("max_concurrency", 4)),
                    "model": model,
                    "effort": effort,
                    "disabled_reason": "",
                }
            ]

        for cand in candidate_specs:
            prov = cand["provider"]
            prov_key = f"{agent}:{prov}"
            if not cand["enabled"]:
                attempts.append({"target_id": target_id, "provider_key": prov_key, "skipped": cand["disabled_reason"] or "disabled"})
                continue

            hinfo = health.get(prov_key) or {}
            hstatus = str(hinfo.get("effective_status") or "healthy")
            if hstatus in {"disabled_balance", "disabled_manual"}:
                attempts.append({"target_id": target_id, "provider_key": prov_key, "skipped": hstatus})
                continue
            if hinfo.get("in_cooldown"):
                attempts.append({"target_id": target_id, "provider_key": prov_key, "skipped": "in_cooldown"})
                continue

            with provider_slot_context(
                gdir,
                prov_key,
                cand["max_concurrency"],
                owner=owner,
                ttl_seconds=max(60, int(timeout_s) + 60),
                wait_seconds=concurrency_wait_seconds,
                now_utc=ref,
            ) as slot_id:
                if slot_id is None:
                    attempts.append({"target_id": target_id, "provider_key": prov_key, "skipped": "at_max_concurrency"})
                    continue

                spec = {
                    "target_id": target_id,
                    "agent": agent,
                    "provider": prov,
                    "provider_key": prov_key,
                    "model": cand["model"],
                    "effort": cand["effort"],
                    "profile_cfg": tgt,
                    "prompt": prompt,
                    "repo_root": repo_root,
                    "state_dir": state_dir,
                    "timeout_s": timeout_s,
                    "slot_id": slot_id,
                }
                t0 = time.monotonic()
                try:
                    if invoke_target_fn is None:
                        raise RuntimeError("invoke_target_fn must be provided")
                    res = invoke_target_fn(spec)
                except Exception as exc:
                    elapsed = round(time.monotonic() - t0, 3)
                    err_txt = str(exc)
                    record_provider_outcome(
                        gdir,
                        prov_key,
                        ok=False,
                        error_text=err_txt,
                        cooldown_minutes=cd_rate,
                        error_cooldown_minutes=cd_err,
                        now_utc=ref,
                    )
                    attempts.append(
                        {"target_id": target_id, "provider_key": prov_key, "ok": False, "elapsed_sec": elapsed, "error": err_txt[:300]}
                    )
                    health = get_provider_health(gdir, now_utc=ref)
                    continue

                elapsed = round(time.monotonic() - t0, 3)
                if res.get("ok"):
                    record_provider_outcome(gdir, prov_key, ok=True, now_utc=ref)
                    return {
                        "ok": True,
                        "profile_used": profile_name,
                        "target_id": target_id,
                        "agent_used": agent,
                        "provider_used": str(res.get("provider_used") or prov),
                        "provider_key": prov_key,
                        "model_used": str(res.get("model_used") or cand["model"]),
                        "effort_used": str(res.get("effort_used") or cand["effort"]),
                        "elapsed_sec": elapsed,
                        "session_id": str(res.get("session_id") or ""),
                        "resume_hint": str(res.get("resume_hint") or ""),
                        "response_text": str(res.get("response_text") or ""),
                        "stdout": str(res.get("stdout") or ""),
                        "stderr": str(res.get("stderr") or ""),
                        "attempts": attempts,
                    }

                err_txt = str(res.get("error") or res.get("stderr") or f"{prov_key} failed")[:400]
                record_provider_outcome(
                    gdir,
                    prov_key,
                    ok=False,
                    error_text=err_txt,
                    cooldown_minutes=cd_rate,
                    error_cooldown_minutes=cd_err,
                    now_utc=ref,
                )
                attempts.append(
                    {"target_id": target_id, "provider_key": prov_key, "ok": False, "elapsed_sec": elapsed, "error": err_txt[:300]}
                )
                health = get_provider_health(gdir, now_utc=ref)

    return {
        "ok": False,
        "profile_used": profile_name,
        "error": f"All targets in profile {profile_name!r} exhausted",
        "attempts": attempts,
    }

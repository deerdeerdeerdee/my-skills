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
    agy_model_supports_effort,
    file_lock,
    open_health_db,
    read_json,
    resolve_effort_for_model,
    resolve_global_dir,
    resolve_model_in_catalog,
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
PROVIDER_WIDE_CONN_RE = re.compile(
    r"(?:ECONNREFUSED|connection refused|failed to connect|actively refused|connect error|winerror 10061)",
    re.IGNORECASE,
)
PROVIDER_SERVER_5XX_RE = re.compile(
    r"(?:API error \(50[234]\)|\b50[234]\b|Service temporarily unavailable)",
    re.IGNORECASE,
)
MODEL_SPECIFIC_RE = re.compile(
    r"(?:UNKNOWN_MODEL|UNSUPPORTED_REASONING_EFFORT|has no configured model|model.*not found)",
    re.IGNORECASE,
)


LOCAL_GATEWAY_PROVIDERS = frozenset({"magpie", "gateway", "local-gateway", "cc-switch"})
POOLED_GROUP_PREFIXES = ("group/", "auto/")


def endpoint_health_key(agent: str, provider: str, model: str = "") -> str:
    base = f"{(agent or '').strip().lower()}:{(provider or '').strip()}"
    mod = (model or "").strip()
    return f"{base}::{mod}" if mod else base


def is_pooled_gateway_endpoint(provider: str, model: str = "") -> bool:
    """Return True when targeting a multi-upstream virtual routing group behind a local gateway (e.g. Magpie)."""
    return (provider or "").strip().lower() in LOCAL_GATEWAY_PROVIDERS and (model or "").strip().startswith(
        POOLED_GROUP_PREFIXES
    )


def is_provider_wide_error(err_text: str, *, err_kind: str = "") -> bool:
    txt = str(err_text or "")
    if MODEL_SPECIFIC_RE.search(txt):
        return False
    if PROVIDER_WIDE_CONN_RE.search(txt) or PROVIDER_SERVER_5XX_RE.search(txt):
        return True
    if err_kind == "balance_or_auth":
        return True
    return False


def classify_provider_error(err_text: str, *, provider_key: str = "") -> str:
    txt = str(err_text or "").strip()
    if not txt:
        return "error"
    pkey = (provider_key or "").strip().lower()
    if (pkey == "agy" or pkey.startswith("agy:")) and AGY_ROLLING_CREDITS_RE.search(txt) and not AUTH_HARD_RE.search(txt):
        return "rolling_quota"
    # Pooled local-gateway routing groups (e.g. dsh:magpie::group/deepseek-v4.1-flash) back multiple
    # relays & daily-resetting quotas: treat upstream 403/402/balance as temporary rolling cooldown, never permanent disable.
    if "::" in pkey:
        base_part, mod_part = pkey.split("::", 1)
        prov_part = base_part.split(":", 1)[1] if ":" in base_part else base_part
        if is_pooled_gateway_endpoint(prov_part, mod_part) and BALANCE_OR_AUTH_RE.search(txt):
            return "rolling_quota"
    if BALANCE_OR_AUTH_RE.search(txt):
        return "balance_or_auth"
    if MODEL_SPECIFIC_RE.search(txt):
        return "model_error"
    if PROVIDER_WIDE_CONN_RE.search(txt) or RATE_OR_TRANSIENT_RE.search(txt):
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
            elif err_kind == "model_error":
                status = "cooldown"
                cd_until = to_utc_iso(ref + dt.timedelta(minutes=max(1, int(error_cooldown_minutes))))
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
    key = (provider_key or "").strip()
    with open_health_db(global_dir) as conn:
        if key:
            if "::" in key:
                cur = conn.execute(
                    """
                    UPDATE provider_health
                    SET status = 'healthy', cooldown_until_utc = '', consecutive_failures = 0,
                        last_error_kind = '', last_error = '', updated_at_utc = ?
                    WHERE provider_key = ?
                    """,
                    (ref_iso, key),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE provider_health
                    SET status = 'healthy', cooldown_until_utc = '', consecutive_failures = 0,
                        last_error_kind = '', last_error = '', updated_at_utc = ?
                    WHERE provider_key = ? OR provider_key LIKE ?
                    """,
                    (ref_iso, key, f"{key}::%"),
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


def record_endpoint_outcome(
    global_dir: str | Path | None,
    agent: str,
    provider: str,
    model: str = "",
    *,
    ok: bool,
    error_text: str = "",
    cooldown_minutes: int = 30,
    error_cooldown_minutes: int = 15,
    rolling_quota_cooldown_minutes: int = 60,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Record health outcome at either provider level (gateway/auth/5xx) or model endpoint level."""
    ref = now_utc or utc_now()
    ag = (agent or "").strip().lower()
    prov = (provider or "").strip()
    mod = (model or "").strip()
    prov_key = f"{ag}:{prov}"
    ep_key = endpoint_health_key(ag, prov, mod)

    if ok:
        res = record_provider_outcome(global_dir, prov_key, ok=True, now_utc=ref)
        if ep_key != prov_key:
            with open_health_db(global_dir) as conn:
                has_ep = conn.execute("SELECT 1 FROM provider_health WHERE provider_key = ?", (ep_key,)).fetchone()
            if has_ep:
                record_provider_outcome(global_dir, ep_key, ok=True, now_utc=ref)
        return res

    if is_pooled_gateway_endpoint(prov, mod):
        # Local gateway (Magpie): only ECONNREFUSED (local daemon down) marks the whole gateway unhealthy.
        # Upstream 403/502/503/504 stays strictly isolated to the specific group endpoint with a short cooldown.
        if PROVIDER_WIDE_CONN_RE.search(error_text or ""):
            return record_provider_outcome(
                global_dir,
                prov_key,
                ok=False,
                error_text=error_text,
                cooldown_minutes=min(10, cooldown_minutes),
                error_cooldown_minutes=min(10, error_cooldown_minutes),
                rolling_quota_cooldown_minutes=min(10, rolling_quota_cooldown_minutes),
                now_utc=ref,
            )
        return record_provider_outcome(
            global_dir,
            ep_key,
            ok=False,
            error_text=error_text,
            cooldown_minutes=min(15, cooldown_minutes),
            error_cooldown_minutes=min(10, error_cooldown_minutes),
            rolling_quota_cooldown_minutes=min(10, error_cooldown_minutes),
            now_utc=ref,
        )

    err_kind = classify_provider_error(error_text, provider_key=prov_key)
    target_key = prov_key if (ep_key == prov_key or is_provider_wide_error(error_text, err_kind=err_kind)) else ep_key
    return record_provider_outcome(
        global_dir,
        target_key,
        ok=False,
        error_text=error_text,
        cooldown_minutes=cooldown_minutes,
        error_cooldown_minutes=error_cooldown_minutes,
        rolling_quota_cooldown_minutes=rolling_quota_cooldown_minutes,
        now_utc=ref,
    )


def check_endpoint_availability(
    health_map: dict[str, dict[str, Any]],
    agent: str,
    provider: str,
    model: str = "",
) -> tuple[bool, str]:
    prov_key = endpoint_health_key(agent, provider, "")
    pinfo = health_map.get(prov_key) or {}
    pstatus = str(pinfo.get("effective_status") or "healthy")
    if pstatus in {"disabled_balance", "disabled_manual"}:
        return False, pstatus
    if pinfo.get("in_cooldown"):
        return False, "in_cooldown"

    mod = (model or "").strip()
    if mod:
        ep_key = endpoint_health_key(agent, provider, mod)
        einfo = health_map.get(ep_key) or {}
        estatus = str(einfo.get("effective_status") or "healthy")
        if estatus in {"disabled_balance", "disabled_manual"}:
            return False, f"model:{estatus}"
        if einfo.get("in_cooldown"):
            return False, "model:in_cooldown"
    return True, ""


def summarize_provider_health(health_map: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Aggregate provider-level and model-endpoint health rows for summaries and UI cards."""
    grouped: dict[str, dict[str, Any]] = {}
    for raw_key, item in (health_map or {}).items():
        if "::" in raw_key:
            base_key, mod = raw_key.split("::", 1)
            bucket = grouped.setdefault(
                base_key,
                {
                    "provider_key": base_key,
                    "status": "healthy",
                    "effective_status": "healthy",
                    "in_cooldown": False,
                    "cooldown_until_utc": "",
                    "last_error": "",
                    "total_calls": 0,
                    "total_failures": 0,
                    "endpoints": [],
                },
            )
            bucket["endpoints"].append({"model": mod, **copy.deepcopy(item)})
            bucket["total_calls"] = int(bucket.get("total_calls") or 0) + int(item.get("total_calls") or 0)
            bucket["total_failures"] = int(bucket.get("total_failures") or 0) + int(item.get("total_failures") or 0)
        else:
            existing_eps = grouped.get(raw_key, {}).get("endpoints", [])
            extra_calls = int(grouped.get(raw_key, {}).get("total_calls") or 0)
            extra_fails = int(grouped.get(raw_key, {}).get("total_failures") or 0)
            merged = copy.deepcopy(item)
            merged["endpoints"] = existing_eps
            merged["total_calls"] = int(item.get("total_calls") or 0) + extra_calls
            merged["total_failures"] = int(item.get("total_failures") or 0) + extra_fails
            grouped[raw_key] = merged

    for base_key, bucket in grouped.items():
        eps = sorted(bucket.get("endpoints") or [], key=lambda x: str(x.get("model") or ""))
        bucket["endpoints"] = eps
        base_st = str(bucket.get("effective_status") or bucket.get("status") or "healthy")
        bad_eps = [
            e for e in eps
            if e.get("in_cooldown") or str(e.get("effective_status") or "healthy") in {"disabled_balance", "disabled_manual", "cooldown"}
        ]
        if base_st in {"disabled_balance", "disabled_manual", "cooldown"} or bucket.get("in_cooldown"):
            bucket["rollup_status"] = "cooldown" if bucket.get("in_cooldown") else base_st
            bucket["rollup_error"] = str(bucket.get("last_error") or "")
        elif bad_eps:
            bucket["rollup_status"] = "partial_cooldown"
            notes = []
            for e in bad_eps[:4]:
                m = str(e.get("model") or "")
                cd = str(e.get("cooldown_until_utc") or "")
                msg = str(e.get("last_error") or e.get("effective_status") or "")[:90]
                notes.append(f"{m}{' (' + cd + ')' if cd else ''}: {msg}")
            bucket["rollup_error"] = "\n".join(notes)
        else:
            bucket["rollup_status"] = "healthy"
            bucket["rollup_error"] = ""
    return dict(sorted(grouped.items()))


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


def _lookup_provider_models(
    agent: str,
    provider: str,
    *,
    catalog: dict[str, Any] | None = None,
    discovered_providers: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if isinstance(catalog, dict):
        p_meta = ((catalog.get(agent) or {}).get(provider) or {})
        if isinstance(p_meta, dict) and isinstance(p_meta.get("models"), list):
            return p_meta["models"]
    if agent == "dsh" and isinstance(discovered_providers, dict):
        p_meta = discovered_providers.get(provider) or {}
        if isinstance(p_meta, dict) and isinstance(p_meta.get("models"), list):
            return p_meta["models"]
    return []


def resolve_pool_candidates(
    global_cfg: dict[str, Any],
    pool_name: str = "dsh_default",
    *,
    target_model: str = "",
    target_effort: str = "",
    discovered_providers: dict[str, Any] | None = None,
    catalog: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build ordered route candidates for any agent pool, enforcing provider_settings and catalog models/efforts."""
    pool = (global_cfg.get("provider_pools") or {}).get(pool_name) or {}
    agent = str(pool.get("agent") or "dsh").strip().lower()
    prov_settings = global_cfg.get("provider_settings") or {}
    raw_routes = [copy.deepcopy(r) for r in (pool.get("routes") or []) if isinstance(r, dict) and r.get("provider")]
    raw_routes.sort(key=lambda r: (int(r.get("priority", 99)), str(r.get("id") or r.get("provider") or "")))

    out: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    seen_providers: set[str] = set()

    for rt in raw_routes:
        prov = str(rt["provider"]).strip()
        seen_providers.add(prov)
        pkey = f"{agent}:{prov}"
        ps = prov_settings.get(pkey) if isinstance(prov_settings.get(pkey), dict) else {}
        prov_enabled = bool(ps.get("enabled", True))
        route_enabled = bool(rt.get("enabled", True))
        max_conc = max(1, int(ps.get("max_concurrency") or rt.get("max_concurrency") or 2))

        models_meta = _lookup_provider_models(agent, prov, catalog=catalog, discovered_providers=discovered_providers)
        explicit_model = str(rt.get("model") or "").strip()
        resolved_model = (
            explicit_model
            or resolve_model_in_catalog(target_model, models_meta, provider_name=prov, prefer_direct=True)
        )
        m_meta = next((m for m in models_meta if isinstance(m, dict) and m.get("id") == resolved_model), None)
        eff_req = (target_effort or "").strip() or str(rt.get("effort") or "max").strip()
        resolved_effort = resolve_effort_for_model(
            eff_req,
            str(rt.get("effort") or "high").strip() or "high",
            m_meta.get("efforts") if m_meta else None,
        )

        disabled_reason = ""
        if not prov_enabled:
            disabled_reason = str(ps.get("disabled_reason") or "provider_disabled")
        elif not route_enabled:
            disabled_reason = str(rt.get("disabled_reason") or "route_disabled")

        pair = (prov, resolved_model)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        out.append(
            {
                "id": str(rt.get("id") or ""),
                "provider": prov,
                "model": resolved_model,
                "effort": resolved_effort,
                "enabled": prov_enabled and route_enabled,
                "max_concurrency": max_conc,
                "priority": int(rt.get("priority", 99)),
                "disabled_reason": disabled_reason,
                "source": "configured",
            }
        )

    if bool(pool.get("auto_discover", False)) and agent == "dsh" and isinstance(discovered_providers, dict):
        for pname, meta in discovered_providers.items():
            if not isinstance(meta, dict) or meta.get("is_builtin") or pname in seen_providers:
                continue
            pkey = f"{agent}:{pname}"
            ps = prov_settings.get(pkey) if isinstance(prov_settings.get(pkey), dict) else {}
            if not bool(ps.get("enabled", True)):
                continue
            models_meta = meta.get("models") or []
            resolved_model = resolve_model_in_catalog(
                target_model or "deepseek-v4.1-flash",
                models_meta,
                provider_name=pname,
                prefer_direct=True,
            )
            m_meta = next((m for m in models_meta if isinstance(m, dict) and m.get("id") == resolved_model), None)
            resolved_effort = resolve_effort_for_model(
                target_effort or "max",
                "high",
                m_meta.get("efforts") if m_meta else None,
            )
            out.append(
                {
                    "id": "",
                    "provider": pname,
                    "model": resolved_model,
                    "effort": resolved_effort,
                    "enabled": True,
                    "max_concurrency": max(1, int(ps.get("max_concurrency", 2))),
                    "priority": 90,
                    "disabled_reason": "",
                    "source": "auto-discovered",
                }
            )
    return out


def resolve_effective_dsh_candidates(
    global_cfg: dict[str, Any],
    *,
    pool_name: str = "dsh_default",
    discovered_providers: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    return resolve_pool_candidates(
        global_cfg,
        pool_name=pool_name,
        discovered_providers=discovered_providers,
    )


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
    catalog: dict[str, Any] | None = None,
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
    prov_settings = global_cfg.get("provider_settings") or {}
    attempts: list[dict[str, Any]] = []
    discovered = discover_providers_fn() if discover_providers_fn else None

    for tgt in targets:
        agent = str(tgt.get("agent") or "").strip().lower()
        target_id = str(tgt.get("id") or agent)
        model = str(tgt.get("model") or "").strip()
        effort = str(tgt.get("effort") or "").strip()
        pool_name = str(tgt.get("provider_pool") or "").strip()
        rmode = str(tgt.get("route_mode") or ("pool" if pool_name else "direct")).strip().lower()

        if rmode == "pool" and pool_name:
            candidate_specs = resolve_pool_candidates(
                global_cfg,
                pool_name=pool_name,
                target_model=model,
                target_effort=effort,
                discovered_providers=discovered,
                catalog=catalog,
            )
        else:
            raw_prov = str(tgt.get("provider") or ("native" if agent == "agy" else "gateway")).strip()
            prov_name = "gateway" if (agent in {"claude", "codex"} and raw_prov.lower() in {"", "cc-switch", "default", "local-gateway"}) else raw_prov
            pkey = f"{agent}:{prov_name}"
            ps = prov_settings.get(pkey) if isinstance(prov_settings.get(pkey), dict) else (
                prov_settings.get(f"{agent}:cc-switch") if (prov_name == "gateway" and isinstance(prov_settings.get(f"{agent}:cc-switch"), dict)) else {}
            )
            models_meta = _lookup_provider_models(agent, prov_name, catalog=catalog, discovered_providers=discovered)
            resolved_model = (
                resolve_model_in_catalog(model, models_meta, provider_name=prov_name, prefer_direct=True)
                if models_meta and model
                else model
            )
            m_meta = next((m for m in models_meta if isinstance(m, dict) and m.get("id") == resolved_model), None)
            if agent == "agy" and not agy_model_supports_effort(resolved_model):
                resolved_effort = ""
            else:
                resolved_effort = resolve_effort_for_model(
                    effort or "high",
                    "high",
                    m_meta.get("efforts") if m_meta else None,
                )
            candidate_specs = [
                {
                    "provider": prov_name,
                    "enabled": bool(ps.get("enabled", True)),
                    "max_concurrency": max(1, int(ps.get("max_concurrency") or tgt.get("max_concurrency", 4))),
                    "model": resolved_model,
                    "effort": resolved_effort,
                    "disabled_reason": str(ps.get("disabled_reason") or "provider_disabled") if not bool(ps.get("enabled", True)) else "",
                }
            ]

        for cand in candidate_specs:
            prov = cand["provider"]
            prov_key = f"{agent}:{prov}"
            c_model = str(cand.get("model") or "").strip()
            c_effort = str(cand.get("effort") or "").strip()
            if not cand["enabled"]:
                attempts.append({"target_id": target_id, "provider_key": prov_key, "model": c_model, "skipped": cand["disabled_reason"] or "disabled"})
                continue

            avail, skip_reason = check_endpoint_availability(health, agent, prov, c_model)
            if not avail:
                attempts.append({"target_id": target_id, "provider_key": prov_key, "model": c_model, "skipped": skip_reason})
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
                    attempts.append({"target_id": target_id, "provider_key": prov_key, "model": c_model, "skipped": "at_max_concurrency"})
                    continue

                gw_tier = str(tgt.get("gateway_key_tier") or ("pro" if profile_name == "escalation-pro" else "bulk")).strip().lower()
                spec = {
                    "target_id": target_id,
                    "agent": agent,
                    "provider": prov,
                    "provider_key": prov_key,
                    "model": c_model,
                    "effort": c_effort,
                    "gateway_key_tier": gw_tier,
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
                    record_endpoint_outcome(
                        gdir,
                        agent,
                        prov,
                        c_model,
                        ok=False,
                        error_text=err_txt,
                        cooldown_minutes=cd_rate,
                        error_cooldown_minutes=cd_err,
                        now_utc=ref,
                    )
                    attempts.append(
                        {"target_id": target_id, "provider_key": prov_key, "model": c_model, "effort": c_effort, "ok": False, "elapsed_sec": elapsed, "error": err_txt[:300]}
                    )
                    health = get_provider_health(gdir, now_utc=ref)
                    continue

                elapsed = round(time.monotonic() - t0, 3)
                if res.get("ok"):
                    record_endpoint_outcome(gdir, agent, prov, c_model, ok=True, now_utc=ref)
                    return {
                        "ok": True,
                        "profile_used": profile_name,
                        "target_id": target_id,
                        "agent_used": agent,
                        "provider_used": str(res.get("provider_used") or prov),
                        "provider_key": prov_key,
                        "model_used": str(res.get("model_used") or c_model),
                        "effort_used": str(res.get("effort_used") or c_effort),
                        "elapsed_sec": elapsed,
                        "session_id": str(res.get("session_id") or ""),
                        "resume_hint": str(res.get("resume_hint") or ""),
                        "response_text": str(res.get("response_text") or ""),
                        "stdout": str(res.get("stdout") or ""),
                        "stderr": str(res.get("stderr") or ""),
                        "attempts": attempts,
                    }

                err_txt = str(res.get("error") or res.get("stderr") or f"{prov_key} failed")[:400]
                record_endpoint_outcome(
                    gdir,
                    agent,
                    prov,
                    c_model,
                    ok=False,
                    error_text=err_txt,
                    cooldown_minutes=cd_rate,
                    error_cooldown_minutes=cd_err,
                    now_utc=ref,
                )
                attempts.append(
                    {"target_id": target_id, "provider_key": prov_key, "model": c_model, "effort": c_effort, "ok": False, "elapsed_sec": elapsed, "error": err_txt[:300]}
                )
                health = get_provider_health(gdir, now_utc=ref)

    return {
        "ok": False,
        "profile_used": profile_name,
        "error": f"All targets in profile {profile_name!r} exhausted",
        "attempts": attempts,
    }

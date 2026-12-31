"""Dual-pool admission budget reservation, model family normalization, and budget_scope_id propagation (FC-1 / FC-2)."""
from __future__ import annotations

from contextlib import contextmanager
import contextvars
import datetime as dt
import fnmatch
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable, Iterator
import uuid
from zoneinfo import ZoneInfo

from .process import host_boot_id, is_pid_alive
from .schema import resolve_home_dir

_ACTIVE_BUDGET_SCOPE_ID: contextvars.ContextVar[str] = contextvars.ContextVar("active_budget_scope_id", default="")

DEFAULT_COST_POLICY: dict[str, Any] = {
    "default_allow_elite": False,
    "timezone": "Asia/Shanghai",
    "pools": {
        "abundant": ["dsh/*deepseek*", "dsh/*glm*", "codex/*sol*"],
        "subscription": ["agy/*"],
        "elite": ["codex/*astra*", "claude/*"],
    },
    "subscription": {
        "daily_max_calls": 120,
    },
    "elite": {
        "per_attempt_max_usd": 1.50,
        "strategic_per_attempt_max_usd": 3.00,
        "per_scope_max_usd": 3.50,
        "daily_max_usd": 12.00,
        "daily_max_unobserved_attempts": 3,
        "unobserved_min_floor_usd": 0.25,
    },
}

_REJECTED_ERROR_KINDS = ("elite_not_authorized", "budget_fuse", "elite_cost_unobservable_fuse", "subscription_daily_cap")


def get_active_budget_scope_id() -> str:
    val = (_ACTIVE_BUDGET_SCOPE_ID.get() or "").strip()
    if val:
        return val
    return (os.environ.get("SCHED_BUDGET_SCOPE_ID") or "").strip()


@contextmanager
def budget_scope_context(scope_id: str) -> Iterator[str]:
    clean = str(scope_id or "").strip()
    tok = _ACTIVE_BUDGET_SCOPE_ID.set(clean)
    try:
        yield clean
    finally:
        _ACTIVE_BUDGET_SCOPE_ID.reset(tok)


def mint_budget_scope_id(repo_id: str, task_id: str, slot_key: str = "") -> str:
    r = str(repo_id or "repo").strip()
    t = str(task_id or "task").strip()
    s = str(slot_key or "").strip() or uuid.uuid4().hex[:12]
    return f"bscope:{r}:{t}:{s}"


def resolve_budget_scope_id(
    explicit: str = "",
    *,
    repo_id: str = "repo",
    task_id: str = "task",
    slot_key: str = "",
) -> str:
    exp = str(explicit or "").strip()
    if exp:
        return exp
    active = get_active_budget_scope_id()
    if active:
        return active
    return mint_budget_scope_id(repo_id, task_id, slot_key)


def get_engine_fingerprint(
    *,
    home_dir: str | Path | None = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Return runtime identity proving which agent_scheduler source tree and DB are loaded."""
    from . import __version__

    pkg_dir = Path(__file__).resolve().parent
    hdir = resolve_home_dir(home_dir)
    out: dict[str, Any] = {
        "package": "agent_scheduler",
        "version": __version__,
        "module_path": str(pkg_dir),
        "scheduler_home": str(hdir),
        "scheduler_db_path": str(hdir / "scheduler.db"),
    }
    if state_dir is not None and str(state_dir).strip():
        out["state_dir"] = str(Path(state_dir).expanduser().resolve())
    return out


def normalize_model_family(model: str, agent: str = "") -> str:
    """Normalize a model ID or agent name into a canonical provider family."""
    m = str(model or "").strip().lower()
    ag = str(agent or "").strip().lower()
    if any(k in m for k in ("deepseek",)):
        return "deepseek"
    if any(k in m for k in ("glm", "zhipu")):
        return "zhipu"
    if any(k in m for k in ("claude", "sonnet", "opus", "haiku", "anthropic")):
        return "anthropic"
    if any(k in m for k in ("gpt", "codex", "astra", "sol", "openai", "o1-", "o3-", "o4-")):
        return "openai"
    if any(k in m for k in ("gemini", "neon", "carbon", "hydrogen", "google")):
        return "google"
    if ag == "claude":
        return "anthropic"
    if ag == "codex":
        return "openai"
    if ag == "agy":
        return "google"
    if ag == "dsh":
        return "deepseek"
    return ""


def merge_cost_policy(repo_cfg: dict[str, Any] | None) -> dict[str, Any]:
    raw = (repo_cfg or {}).get("cost_policy") if isinstance(repo_cfg, dict) else None
    if not isinstance(raw, dict):
        return {
            "configured": False,
            **{k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_COST_POLICY.items()},
        }
    pools = dict(DEFAULT_COST_POLICY["pools"])
    if isinstance(raw.get("pools"), dict):
        for k in ("abundant", "subscription", "elite"):
            if isinstance(raw["pools"].get(k), list):
                pools[k] = [str(x).strip().lower() for x in raw["pools"][k] if str(x).strip()]
    sub_cfg = {**DEFAULT_COST_POLICY["subscription"], **(raw.get("subscription") if isinstance(raw.get("subscription"), dict) else {})}
    el_cfg = {**DEFAULT_COST_POLICY["elite"], **(raw.get("elite") if isinstance(raw.get("elite"), dict) else {})}
    tz = str(raw.get("timezone") or ((repo_cfg or {}).get("project") or {}).get("timezone") or "Asia/Shanghai").strip() or "Asia/Shanghai"
    return {
        "configured": True,
        "default_allow_elite": bool(raw.get("default_allow_elite", False)),
        "timezone": tz,
        "pools": pools,
        "subscription": sub_cfg,
        "elite": el_cfg,
    }


def resolve_cost_pool(agent: str, resolved_model: str, cost_policy: dict[str, Any] | None = None) -> str:
    """Classify (agent, resolved_model) into 'abundant' | 'subscription' | 'elite' (Fail-Closed -> 'elite')."""
    ag = str(agent or "").strip().lower()
    mod = str(resolved_model or "").strip().lower()
    if not ag or not mod:
        return "elite"
    full = f"{ag}/{mod}"
    pol = cost_policy if isinstance(cost_policy, dict) and isinstance(cost_policy.get("pools"), dict) else DEFAULT_COST_POLICY
    pools = pol["pools"]

    def _matches(patterns: list[str]) -> bool:
        for pat in patterns:
            p = str(pat or "").strip().lower()
            if not p:
                continue
            if "/" in p:
                if fnmatch.fnmatchcase(full, p):
                    return True
            elif fnmatch.fnmatchcase(mod, p) or fnmatch.fnmatchcase(full, f"*/{p}"):
                return True
        return False

    # Elite patterns checked FIRST so an elite alias (e.g. claude-sonnet) can never slip into abundant/subscription
    if _matches(list(pools.get("elite") or [])):
        return "elite"
    # Also fail-closed any claude/anthropic/astra/opus model regardless of agent wrapper
    if any(tok in mod for tok in ("claude", "sonnet", "opus", "haiku", "astra")):
        return "elite"
    if _matches(list(pools.get("abundant") or [])):
        return "abundant"
    if _matches(list(pools.get("subscription") or [])):
        return "subscription"
    # Unknown model or unmapped alias -> Fail-Closed to elite
    return "elite"


def day_window_utc(now_utc: dt.datetime, timezone_name: str = "Asia/Shanghai") -> tuple[str, str]:
    """Return [start_iso, end_iso) UTC bounds for the local calendar day (e.g. Beijing natural day)."""
    ref = now_utc if now_utc.tzinfo else now_utc.replace(tzinfo=dt.timezone.utc)
    try:
        tz = ZoneInfo(timezone_name or "Asia/Shanghai")
    except Exception:
        tz = ZoneInfo("UTC")
    local_dt = ref.astimezone(tz)
    day_start_local = local_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end_local = day_start_local + dt.timedelta(days=1)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return (
        day_start_local.astimezone(dt.timezone.utc).strftime(fmt),
        day_end_local.astimezone(dt.timezone.utc).strftime(fmt),
    )


def estimate_unobserved_upper_bound_usd(
    prompt_chars: int = 0,
    output_chars: int = 0,
    elapsed_seconds: float = 0.0,
) -> float:
    """Conservative upper bound for started elite calls that returned zero token/cost telemetry."""
    est_in_tok = max(0, int(prompt_chars)) / 3.0
    est_out_tok = max(max(0, int(output_chars)) / 3.0, max(0.0, float(elapsed_seconds)) * 35.0)
    usd = (est_in_tok * 3.0 + est_out_tok * 15.0) / 1_000_000.0
    return round(max(0.25, usd), 6)


def reconcile_dead_attempts_on_conn(
    conn: sqlite3.Connection,
    *,
    now_iso: str,
    cur_boot: str,
    pid_alive_fn: Callable[[int], bool] = is_pid_alive,
) -> int:
    """Finalize crashed `status='running'` attempts on an ALREADY OPEN BEGIN IMMEDIATE connection."""
    reaped = 0
    rows = conn.execute(
        "SELECT attempt_id, cost_pool, reserved_cost_usd, est_cost_usd, owner_pid, host_boot_id FROM attempts WHERE status='running'"
    ).fetchall()
    for r in rows:
        rec_boot = str(r["host_boot_id"] or "")
        rec_pid = int(r["owner_pid"] or 0)
        dead = (bool(rec_boot) and rec_boot != cur_boot) or (rec_pid > 0 and not pid_alive_fn(rec_pid))
        if not dead:
            continue
        pool = str(r["cost_pool"] or "abundant")
        res_usd = float(r["reserved_cost_usd"] or 0.0)
        cur_usd = float(r["est_cost_usd"] or 0.0)
        if pool == "elite":
            final_usd = round(max(res_usd, cur_usd, 0.25), 6)
            obs = 0
        else:
            final_usd = round(cur_usd, 6)
            obs = 1
        cur = conn.execute(
            """
            UPDATE attempts
            SET status='finished', exit_code=CASE WHEN exit_code=0 THEN -9 ELSE exit_code END,
                error_kind=CASE WHEN error_kind='' THEN 'owner_died' ELSE error_kind END,
                raw_error=CASE WHEN raw_error='' THEN 'owner process died before settlement' ELSE raw_error END,
                est_cost_usd=?, is_cost_observed=?, is_adopted=0
            WHERE attempt_id=? AND status='running'
            """,
            (final_usd, obs, r["attempt_id"]),
        )
        if cur.rowcount > 0:
            reaped += 1
    return reaped


def reserve_attempt_on_conn(
    conn: sqlite3.Connection,
    *,
    step_run_id: str,
    seq: int,
    agent: str,
    model: str,
    effort: str,
    cost_pool: str,
    budget_scope_id: str,
    allow_elite: bool,
    reserve_usd: float,
    per_scope_max_usd: float,
    daily_max_usd: float,
    daily_max_unobserved: int,
    subscription_daily_max_calls: int,
    timezone_name: str,
    now_utc: dt.datetime,
    owner_pid: int | None = None,
    boot_id: str | None = None,
    pid_alive_fn: Callable[[int], bool] = is_pid_alive,
) -> dict[str, Any]:
    """Atomic single-connection pre-dispatch admission check + reservation (FC-2)."""
    now_iso = now_utc.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    pid = os.getpid() if owner_pid is None else int(owner_pid)
    bid = host_boot_id() if boot_id is None else boot_id
    reconcile_dead_attempts_on_conn(conn, now_iso=now_iso, cur_boot=bid, pid_alive_fn=pid_alive_fn)

    aid = f"att-{uuid.uuid4().hex[:10]}"
    pool = str(cost_pool or "elite").strip().lower()
    bscope = str(budget_scope_id or "").strip()
    day_start, day_end = day_window_utc(now_utc, timezone_name)

    def _reject(rc: int, ek: str, msg: str) -> dict[str, Any]:
        conn.execute(
            """
            INSERT INTO attempts (
                attempt_id, step_run_id, seq, agent, model, effort, exit_code, error_kind, raw_error,
                session_id, elapsed_seconds, input_tokens, output_tokens, cache_read_tokens, est_cost_usd,
                started_at_utc, status, cost_pool, reserved_cost_usd, is_cost_observed, is_adopted,
                output_sha256, budget_scope_id, owner_pid, host_boot_id
            ) VALUES (?,?,?,?,?,?,?,?,?,'',0.0,0,0,0,0.0,?,'finished',?,0.0,1,0,'',?,?,?)
            """,
            (aid, step_run_id, seq, agent, model, effort, rc, ek, msg[:1000], now_iso, pool, bscope, pid, bid),
        )
        return {"ok": False, "attempt_id": aid, "exit_code": rc, "error_kind": ek, "raw_error": msg, "cost_pool": pool}

    if pool == "abundant":
        r_usd = 0.0
    elif pool == "subscription":
        r_usd = 0.0
        if subscription_daily_max_calls > 0:
            used_calls = int(
                conn.execute(
                    "SELECT COUNT(*) FROM attempts WHERE cost_pool='subscription' AND started_at_utc >= ? AND started_at_utc < ? AND error_kind NOT IN ('subscription_daily_cap','disabled','breaker_open')",
                    (day_start, day_end),
                ).fetchone()[0]
            )
            if used_calls >= subscription_daily_max_calls:
                return _reject(-7, "subscription_daily_cap", f"subscription daily call cap reached ({used_calls}/{subscription_daily_max_calls})")
    else:
        # Elite pool strict admission control
        if not allow_elite:
            return _reject(-6, "elite_not_authorized", f"elite model '{agent}/{model}' blocked (allow_elite=False)")
        r_usd = round(max(0.0, float(reserve_usd)), 6)
        if daily_max_unobserved > 0:
            unobs = int(
                conn.execute(
                    "SELECT COUNT(*) FROM attempts WHERE cost_pool='elite' AND status='finished' AND is_cost_observed=0 AND started_at_utc >= ? AND started_at_utc < ?",
                    (day_start, day_end),
                ).fetchone()[0]
            )
            if unobs >= daily_max_unobserved:
                return _reject(
                    -7,
                    "elite_cost_unobservable_fuse",
                    f"elite unobserved cost fuse tripped ({unobs}/{daily_max_unobserved} unobserved calls today)",
                )
        rej_ph = ",".join("?" for _ in _REJECTED_ERROR_KINDS)
        if per_scope_max_usd > 0.0 and bscope:
            scope_used = float(
                conn.execute(
                    f"SELECT COALESCE(SUM(CASE WHEN status='running' THEN reserved_cost_usd ELSE est_cost_usd END), 0.0) FROM attempts WHERE cost_pool='elite' AND budget_scope_id=? AND error_kind NOT IN ({rej_ph})",
                    (bscope, *_REJECTED_ERROR_KINDS),
                ).fetchone()[0]
                or 0.0
            )
            if (scope_used + r_usd) > (per_scope_max_usd + 1e-9):
                return _reject(
                    -7,
                    "budget_fuse",
                    f"budget_scope '{bscope}' ceiling exceeded: used+inflight=${scope_used:.2f} + reserve=${r_usd:.2f} > limit=${per_scope_max_usd:.2f}",
                )
        if daily_max_usd > 0.0:
            daily_used = float(
                conn.execute(
                    f"SELECT COALESCE(SUM(CASE WHEN status='running' THEN reserved_cost_usd ELSE est_cost_usd END), 0.0) FROM attempts WHERE cost_pool='elite' AND started_at_utc >= ? AND started_at_utc < ? AND error_kind NOT IN ({rej_ph})",
                    (day_start, day_end, *_REJECTED_ERROR_KINDS),
                ).fetchone()[0]
                or 0.0
            )
            if (daily_used + r_usd) > (daily_max_usd + 1e-9):
                return _reject(
                    -7,
                    "budget_fuse",
                    f"daily elite admission ceiling exceeded: used+inflight=${daily_used:.2f} + reserve=${r_usd:.2f} > daily_limit=${daily_max_usd:.2f}",
                )

    conn.execute(
        """
        INSERT INTO attempts (
            attempt_id, step_run_id, seq, agent, model, effort, exit_code, error_kind, raw_error,
            session_id, elapsed_seconds, input_tokens, output_tokens, cache_read_tokens, est_cost_usd,
            started_at_utc, status, cost_pool, reserved_cost_usd, is_cost_observed, is_adopted,
            output_sha256, budget_scope_id, owner_pid, host_boot_id
        ) VALUES (?,?,?,?,?,?,0,'','','',0.0,0,0,0,0.0,?,'running',?,?,1,0,'',?,?,?)
        """,
        (aid, step_run_id, seq, agent, model, effort, now_iso, pool, r_usd, bscope, pid, bid),
    )
    return {"ok": True, "attempt_id": aid, "cost_pool": pool, "reserved_cost_usd": r_usd, "budget_scope_id": bscope}


def settle_attempt_on_conn(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    exit_code: int,
    error_kind: str = "",
    raw_error: str = "",
    session_id: str = "",
    elapsed_seconds: float = 0.0,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    est_cost_usd: float = 0.0,
    reported_cost_usd: float = 0.0,
    is_adopted: bool = False,
    output_sha256: str = "",
    prompt_chars: int = 0,
    output_chars: int = 0,
    unobserved_floor_usd: float = 0.25,
) -> dict[str, Any]:
    """Idempotent single-transition running -> finished settlement on an open BEGIN IMMEDIATE connection."""
    row = conn.execute(
        "SELECT cost_pool, reserved_cost_usd, status FROM attempts WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    if row is None or str(row["status"]) != "running":
        return {"ok": False, "already_settled": True, "est_cost_usd": 0.0, "is_cost_observed": 1}

    pool = str(row["cost_pool"] or "abundant")
    reserved = float(row["reserved_cost_usd"] or 0.0)
    in_t, out_t, ca_t = max(0, int(input_tokens or 0)), max(0, int(output_tokens or 0)), max(0, int(cache_read_tokens or 0))
    rep_usd = max(0.0, float(reported_cost_usd or 0.0))
    calc_usd = max(0.0, float(est_cost_usd or 0.0))
    has_telemetry = (in_t > 0) or (out_t > 0) or (rep_usd > 0.0) or (calc_usd > 0.0)

    if pool == "subscription":
        settled_usd = 0.0
        is_obs = 1
    elif pool == "elite":
        if has_telemetry:
            settled_usd = round(max(calc_usd, rep_usd), 6)
            is_obs = 1
        else:
            upper_usd = estimate_unobserved_upper_bound_usd(prompt_chars, output_chars, elapsed_seconds)
            settled_usd = round(max(reserved, upper_usd, float(unobserved_floor_usd)), 6)
            is_obs = 0
    else:
        settled_usd = round(max(calc_usd, rep_usd), 6)
        is_obs = 1 if has_telemetry else 0

    cur = conn.execute(
        """
        UPDATE attempts
        SET status='finished', exit_code=?, error_kind=?, raw_error=?, session_id=?, elapsed_seconds=?,
            input_tokens=?, output_tokens=?, cache_read_tokens=?, est_cost_usd=?,
            is_cost_observed=?, is_adopted=?, output_sha256=?
        WHERE attempt_id=? AND status='running'
        """,
        (
            int(exit_code), str(error_kind or ""), str(raw_error or "")[:1000], str(session_id or ""),
            round(float(elapsed_seconds or 0.0), 3), in_t, out_t, ca_t, settled_usd,
            is_obs, 1 if is_adopted else 0, str(output_sha256 or ""), attempt_id,
        ),
    )
    return {
        "ok": cur.rowcount > 0,
        "already_settled": cur.rowcount == 0,
        "est_cost_usd": settled_usd,
        "is_cost_observed": is_obs,
        "cost_pool": pool,
    }

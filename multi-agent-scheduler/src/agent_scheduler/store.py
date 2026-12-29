"""Single SQLite WAL ledger with power-loss durability, atomic slot dedup, and boot-ID dead-owner reaping."""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from .process import host_boot_id, is_pid_alive
from .schema import resolve_home_dir


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def to_utc_iso(ts: dt.datetime | None = None) -> str:
    val = ts or utc_now()
    if val.tzinfo is None:
        val = val.replace(tzinfo=dt.timezone.utc)
    return val.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def db_path(home_dir: str | Path | None = None) -> Path:
    return resolve_home_dir(home_dir) / "scheduler.db"


_DDL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=10000;
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, repo_id TEXT NOT NULL, task_id TEXT NOT NULL, trigger_kind TEXT NOT NULL,
    slot_key TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, run_dir TEXT NOT NULL DEFAULT '',
    output_path TEXT NOT NULL DEFAULT '', artifacts_dir TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
    owner_pid INTEGER NOT NULL DEFAULT 0, host_boot_id TEXT NOT NULL DEFAULT '', on_interrupt TEXT NOT NULL DEFAULT 'abort',
    started_at_utc TEXT NOT NULL, finished_at_utc TEXT NOT NULL DEFAULT '', elapsed_seconds REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_runs_repo_started ON runs(repo_id, started_at_utc DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_slot_unique ON runs(repo_id, task_id, slot_key) WHERE slot_key != '';
CREATE TABLE IF NOT EXISTS step_runs (
    step_run_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    step_id TEXT NOT NULL, kind TEXT NOT NULL, tier_used TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
    retry_index INTEGER NOT NULL DEFAULT 0, output_path TEXT NOT NULL DEFAULT '', error_summary TEXT NOT NULL DEFAULT '',
    started_at_utc TEXT NOT NULL, finished_at_utc TEXT NOT NULL DEFAULT '', elapsed_seconds REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_step_runs_run ON step_runs(run_id, started_at_utc ASC);
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY, step_run_id TEXT NOT NULL REFERENCES step_runs(step_run_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL, agent TEXT NOT NULL, model TEXT NOT NULL, effort TEXT NOT NULL DEFAULT '',
    exit_code INTEGER NOT NULL DEFAULT 0, error_kind TEXT NOT NULL DEFAULT '', raw_error TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '', elapsed_seconds REAL NOT NULL DEFAULT 0.0,
    input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0, est_cost_usd REAL NOT NULL DEFAULT 0.0, started_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attempts_step ON attempts(step_run_id, seq ASC);
CREATE TABLE IF NOT EXISTS oneshot_jobs (
    job_id TEXT PRIMARY KEY, repo_id TEXT NOT NULL, title TEXT NOT NULL, run_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    run_id TEXT NOT NULL DEFAULT '', owner_pid INTEGER NOT NULL DEFAULT 0, host_boot_id TEXT NOT NULL DEFAULT '',
    on_interrupt TEXT NOT NULL DEFAULT 'abort', retry_count INTEGER NOT NULL DEFAULT 0,
    created_at_utc TEXT NOT NULL, updated_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oneshot_due ON oneshot_jobs(status, run_at_utc ASC);
CREATE TABLE IF NOT EXISTS resource_locks (
    lock_name TEXT PRIMARY KEY, owner_run_id TEXT NOT NULL, owner_pid INTEGER NOT NULL,
    host_boot_id TEXT NOT NULL DEFAULT '', acquired_at_utc TEXT NOT NULL, expires_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS circuit_breakers (
    target_key TEXT PRIMARY KEY, agent TEXT NOT NULL, model TEXT NOT NULL,
    error_kind TEXT NOT NULL DEFAULT '', consecutive_failures INTEGER NOT NULL DEFAULT 0,
    open_until_utc TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT '', updated_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_versions (
    agent TEXT PRIMARY KEY, version TEXT NOT NULL DEFAULT '', binary TEXT NOT NULL DEFAULT '',
    contract_ok INTEGER NOT NULL DEFAULT 1, contract_error TEXT NOT NULL DEFAULT '', checked_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta_kv (
    k TEXT PRIMARY KEY, v TEXT NOT NULL, updated_at_utc TEXT NOT NULL
);
"""

_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("runs", "owner_pid", "INTEGER NOT NULL DEFAULT 0"),
    ("runs", "host_boot_id", "TEXT NOT NULL DEFAULT ''"),
    ("runs", "on_interrupt", "TEXT NOT NULL DEFAULT 'abort'"),
    ("runs", "progress_text", "TEXT NOT NULL DEFAULT ''"),
    ("oneshot_jobs", "expires_at_utc", "TEXT NOT NULL DEFAULT ''"),
    ("oneshot_jobs", "owner_pid", "INTEGER NOT NULL DEFAULT 0"),
    ("oneshot_jobs", "host_boot_id", "TEXT NOT NULL DEFAULT ''"),
    ("oneshot_jobs", "on_interrupt", "TEXT NOT NULL DEFAULT 'abort'"),
    ("oneshot_jobs", "retry_count", "INTEGER NOT NULL DEFAULT 0"),
    ("resource_locks", "host_boot_id", "TEXT NOT NULL DEFAULT ''"),
    ("attempts", "input_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("attempts", "output_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("attempts", "cache_read_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("attempts", "est_cost_usd", "REAL NOT NULL DEFAULT 0.0"),
)


class SchedulerStore:
    def __init__(self, home_dir: str | Path | None = None) -> None:
        self.home_dir = resolve_home_dir(home_dir)
        self.path = self.home_dir / "scheduler.db"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_DDL)
            for table, col, ddl_type in _MIGRATIONS:
                cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                if col not in cols:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl_type}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=FULL;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def reconcile_dead_owners(
        self,
        *,
        now_utc: dt.datetime | None = None,
        boot_id: str | None = None,
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> dict[str, int]:
        """Reap locks & running records whose owning process died or predates current OS boot."""
        now_iso = to_utc_iso(now_utc)
        cur_boot = boot_id or host_boot_id()
        alive = pid_alive_fn or is_pid_alive
        counts = {"locks_reaped": 0, "runs_aborted": 0, "oneshots_aborted": 0, "oneshots_requeued": 0, "oneshots_expired": 0}

        def _is_dead(rec_boot: str, rec_pid: int) -> tuple[bool, str]:
            if rec_boot and rec_boot != cur_boot:
                return True, f"aborted: host rebooted ({rec_boot} -> {cur_boot})"
            if rec_pid > 0 and not alive(rec_pid):
                return True, f"aborted: owner process {rec_pid} exited unexpectedly"
            return False, ""

        with self._connect() as conn:
            for row in conn.execute("SELECT lock_name, owner_pid, host_boot_id, expires_at_utc FROM resource_locks").fetchall():
                dead, _ = _is_dead(str(row["host_boot_id"] or ""), int(row["owner_pid"] or 0))
                if str(row["expires_at_utc"] or "") <= now_iso or dead:
                    conn.execute("DELETE FROM resource_locks WHERE lock_name=?", (row["lock_name"],))
                    counts["locks_reaped"] += 1

            for row in conn.execute("SELECT run_id, owner_pid, host_boot_id FROM runs WHERE status='running'").fetchall():
                dead, reason = _is_dead(str(row["host_boot_id"] or ""), int(row["owner_pid"] or 0))
                if dead:
                    conn.execute("UPDATE runs SET status='aborted', summary=?, finished_at_utc=? WHERE run_id=?", (reason, now_iso, row["run_id"]))
                    conn.execute("UPDATE step_runs SET status='aborted', error_summary=?, finished_at_utc=? WHERE run_id=? AND status='running'", (reason, now_iso, row["run_id"]))
                    counts["runs_aborted"] += 1

            counts["oneshots_expired"] = conn.execute(
                "UPDATE oneshot_jobs SET status='expired', updated_at_utc=? WHERE status='pending' AND expires_at_utc != '' AND expires_at_utc <= ?",
                (now_iso, now_iso),
            ).rowcount

            for row in conn.execute("SELECT job_id, owner_pid, host_boot_id, on_interrupt, retry_count, expires_at_utc FROM oneshot_jobs WHERE status='running'").fetchall():
                dead, _ = _is_dead(str(row["host_boot_id"] or ""), int(row["owner_pid"] or 0))
                if not dead:
                    continue
                exp = str(row["expires_at_utc"] or "")
                if str(row["on_interrupt"] or "abort") == "retry" and int(row["retry_count"] or 0) < 1 and (not exp or exp > now_iso):
                    conn.execute("UPDATE oneshot_jobs SET status='pending', retry_count=retry_count+1, owner_pid=0, host_boot_id='', updated_at_utc=? WHERE job_id=?", (now_iso, row["job_id"]))
                    counts["oneshots_requeued"] += 1
                else:
                    conn.execute("UPDATE oneshot_jobs SET status='aborted', updated_at_utc=? WHERE job_id=?", (now_iso, row["job_id"]))
                    counts["oneshots_aborted"] += 1
        return counts

    def create_run(
        self, *, repo_id: str, task_id: str, trigger_kind: str, slot_key: str = "",
        run_dir: str = "", output_path: str = "", artifacts_dir: str = "", status: str = "running",
        on_interrupt: str = "abort", run_id: str | None = None, owner_pid: int | None = None,
        boot_id: str | None = None, now_utc: dt.datetime | None = None,
    ) -> str:
        rid = run_id or f"run-{to_utc_iso(now_utc).replace('-', '').replace(':', '')}-{uuid.uuid4().hex[:6]}"
        pid = os.getpid() if owner_pid is None else int(owner_pid)
        bid = host_boot_id() if boot_id is None else boot_id
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO runs (run_id, repo_id, task_id, trigger_kind, slot_key, status, run_dir, output_path, artifacts_dir, summary, owner_pid, host_boot_id, on_interrupt, started_at_utc) VALUES (?,?,?,?,?,?,?,?,?,'',?,?,?,?)",
                (rid, repo_id, task_id, trigger_kind, slot_key, status, run_dir, output_path, artifacts_dir, pid, bid, on_interrupt, to_utc_iso(now_utc)),
            )
        return rid

    def finish_run(self, run_id: str, *, status: str, summary: str = "", elapsed_seconds: float = 0.0, output_path: str | None = None, now_utc: dt.datetime | None = None) -> None:
        with self._connect() as conn:
            if output_path is not None:
                conn.execute("UPDATE runs SET status=?, summary=?, elapsed_seconds=?, output_path=?, finished_at_utc=? WHERE run_id=?", (status, summary[:1200], round(elapsed_seconds, 3), output_path, to_utc_iso(now_utc), run_id))
            else:
                conn.execute("UPDATE runs SET status=?, summary=?, elapsed_seconds=?, finished_at_utc=? WHERE run_id=?", (status, summary[:1200], round(elapsed_seconds, 3), to_utc_iso(now_utc), run_id))

    def has_slot_run(self, repo_id: str, task_id: str, slot_key: str) -> bool:
        if not slot_key:
            return False
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM runs WHERE repo_id=? AND task_id=? AND slot_key=? LIMIT 1", (repo_id, task_id, slot_key)).fetchone() is not None

    def create_step_run(self, *, run_id: str, step_id: str, kind: str, tier_used: str = "", retry_index: int = 0, now_utc: dt.datetime | None = None) -> str:
        srid = f"step-{uuid.uuid4().hex[:10]}"
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO step_runs (step_run_id, run_id, step_id, kind, tier_used, status, retry_index, started_at_utc) VALUES (?,?,?,?,?,'running',?,?)",
                (srid, run_id, step_id, kind, tier_used, retry_index, to_utc_iso(now_utc)),
            )
        return srid

    def finish_step_run(self, step_run_id: str, *, status: str, output_path: str = "", error_summary: str = "", elapsed_seconds: float = 0.0, now_utc: dt.datetime | None = None) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE step_runs SET status=?, output_path=?, error_summary=?, elapsed_seconds=?, finished_at_utc=? WHERE step_run_id=?", (status, output_path, error_summary[:1200], round(elapsed_seconds, 3), to_utc_iso(now_utc), step_run_id))

    def record_attempt(self, *, step_run_id: str, seq: int, agent: str, model: str, effort: str, exit_code: int, error_kind: str, raw_error: str, session_id: str, elapsed_seconds: float, input_tokens: int = 0, output_tokens: int = 0, cache_read_tokens: int = 0, est_cost_usd: float = 0.0, now_utc: dt.datetime | None = None) -> str:
        aid = f"att-{uuid.uuid4().hex[:10]}"
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO attempts (attempt_id, step_run_id, seq, agent, model, effort, exit_code, error_kind, raw_error, session_id, elapsed_seconds, input_tokens, output_tokens, cache_read_tokens, est_cost_usd, started_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (aid, step_run_id, seq, agent, model, effort, int(exit_code), error_kind, raw_error[:1000], session_id, round(elapsed_seconds, 3), int(input_tokens or 0), int(output_tokens or 0), int(cache_read_tokens or 0), round(float(est_cost_usd or 0.0), 6), to_utc_iso(now_utc)),
            )
        return aid

    def inspect_run(self, run_id: str) -> dict[str, Any] | None:
        self.reconcile_dead_owners()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if not row:
                return None
            run = dict(row)
            steps = [dict(r) for r in conn.execute("SELECT * FROM step_runs WHERE run_id=? ORDER BY started_at_utc ASC", (run_id,)).fetchall()]
            in_t = out_t = ca_t = 0
            cost = 0.0
            for st in steps:
                st["attempts"] = [dict(a) for a in conn.execute("SELECT * FROM attempts WHERE step_run_id=? ORDER BY seq ASC", (st["step_run_id"],)).fetchall()]
                for a in st["attempts"]:
                    in_t, out_t, ca_t = in_t + int(a.get("input_tokens") or 0), out_t + int(a.get("output_tokens") or 0), ca_t + int(a.get("cache_read_tokens") or 0)
                    cost += float(a.get("est_cost_usd") or 0.0)
            run["steps"] = steps
            run["usage"] = {"input_tokens": in_t, "output_tokens": out_t, "cache_read_tokens": ca_t, "est_cost_usd": round(cost, 6)}
            return run

    def list_runs(self, *, repo_id: str = "", task_id: str = "", status: str = "", limit: int = 40) -> list[dict[str, Any]]:
        self.reconcile_dead_owners()
        clauses = [f"{c}=?" for c, v in (("repo_id", repo_id), ("task_id", task_id), ("status", status)) if v]
        params: list[Any] = [v for v in (repo_id, task_id, status) if v] + [max(1, min(200, int(limit)))]
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM runs {where} ORDER BY started_at_utc DESC LIMIT ?", params).fetchall()]
            if rows:
                rids = [r["run_id"] for r in rows]
                q = f"SELECT sr.run_id, sr.tier_used, a.agent, a.model, a.effort, a.error_kind FROM step_runs sr LEFT JOIN attempts a ON a.step_run_id=sr.step_run_id WHERE sr.run_id IN ({','.join('?'*len(rids))}) ORDER BY sr.started_at_utc ASC, a.seq ASC"
                by_run: dict[str, list[dict[str, Any]]] = {}
                for a in conn.execute(q, rids).fetchall():
                    by_run.setdefault(a["run_id"], []).append(dict(a))
                for r in rows:
                    items = by_run.get(r["run_id"], [])
                    atts = [x for x in items if x.get("agent")]
                    last = atts[-1] if atts else {}
                    r.update(attempts_count=len(atts), tier_used=next((x["tier_used"] for x in items if x.get("tier_used")), ""), last_agent=last.get("agent", ""), last_model=last.get("model", ""), last_effort=last.get("effort", ""), last_error_kind=last.get("error_kind", ""))
            return rows

    def list_locks(self, now_utc: dt.datetime | None = None) -> list[dict[str, Any]]:
        self.reconcile_dead_owners(now_utc=now_utc)
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM resource_locks ORDER BY acquired_at_utc ASC").fetchall()]

    def latest_run_by_task(self, repo_id: str) -> dict[str, dict[str, Any]]:
        self.reconcile_dead_owners()
        with self._connect() as conn:
            rows = conn.execute("SELECT r.* FROM runs r INNER JOIN (SELECT task_id, MAX(started_at_utc) AS mt FROM runs WHERE repo_id=? GROUP BY task_id) m ON r.task_id=m.task_id AND r.started_at_utc=m.mt WHERE r.repo_id=?", (repo_id, repo_id)).fetchall()
            return {str(r["task_id"]): dict(r) for r in rows}

    def update_run_progress(self, run_id: str, progress_text: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE runs SET progress_text=? WHERE run_id=? AND status='running'", (progress_text[:200], run_id))

    def list_runs_paginated(
        self, *, repo_id: str = "", task_id: str = "", status: str = "", trigger_kind: str = "", query: str = "", page: int = 1, page_size: int = 25,
    ) -> dict[str, Any]:
        self.reconcile_dead_owners()
        ps = max(5, min(100, int(page_size)))
        pg = max(1, int(page))
        clauses = [f"{c}=?" for c, v in (("repo_id", repo_id), ("task_id", task_id), ("status", status)) if v]
        params: list[Any] = [v for v in (repo_id, task_id, status) if v]
        tk = (trigger_kind or "").strip().lower()
        if tk == "scheduled":
            clauses.append("trigger_kind != 'workflow'")
        elif tk == "adhoc":
            clauses.append("trigger_kind IN ('workflow','exec','oneshot')")
        elif tk:
            clauses.append("trigger_kind=?")
            params.append(tk)
        if query.strip():
            like = f"%{query.strip()}%"
            clauses.append("(task_id LIKE ? OR run_id LIKE ? OR summary LIKE ?)")
            params.extend([like, like, like])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM runs {where}", params).fetchone()[0])
            total_pages = max(1, (total + ps - 1) // ps)
            pg = min(pg, total_pages)
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM runs {where} ORDER BY started_at_utc DESC LIMIT ? OFFSET ?", [*params, ps, (pg - 1) * ps]).fetchall()]
            if rows:
                rids = [r["run_id"] for r in rows]
                q = f"SELECT sr.run_id, sr.tier_used, a.agent, a.model, a.effort, a.error_kind FROM step_runs sr LEFT JOIN attempts a ON a.step_run_id=sr.step_run_id WHERE sr.run_id IN ({','.join('?'*len(rids))}) ORDER BY sr.started_at_utc ASC, a.seq ASC"
                by_run: dict[str, list[dict[str, Any]]] = {}
                for a in conn.execute(q, rids).fetchall():
                    by_run.setdefault(a["run_id"], []).append(dict(a))
                for r in rows:
                    items = by_run.get(r["run_id"], [])
                    atts = [x for x in items if x.get("agent")]
                    last = atts[-1] if atts else {}
                    r.update(attempts_count=len(atts), tier_used=next((x["tier_used"] for x in items if x.get("tier_used")), ""), last_agent=last.get("agent", ""), last_model=last.get("model", ""), last_effort=last.get("effort", ""), last_error_kind=last.get("error_kind", ""))
        return {"items": rows, "total": total, "page": pg, "page_size": ps, "total_pages": total_pages}

    def is_breaker_open(self, agent: str, model: str, now_utc: dt.datetime | None = None) -> dict[str, Any] | None:
        key = f"{agent}:{model}"
        now_iso = to_utc_iso(now_utc)
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM circuit_breakers WHERE target_key=?", (key,)).fetchone()
            if row and str(row["open_until_utc"] or "") > now_iso:
                return dict(row)
        return None

    def record_breaker_failure(self, agent: str, model: str, error_kind: str, detail: str, now_utc: dt.datetime | None = None) -> dict[str, Any] | None:
        policy = {"auth_or_quota": (2, 900), "protocol_broken": (1, 1800), "model_invalid": (1, 3600)}
        if error_kind not in policy:
            return None
        threshold, cooldown_s = policy[error_kind]
        key, now = f"{agent}:{model}", now_utc or utc_now()
        now_iso = to_utc_iso(now)
        with self._connect() as conn:
            cur = conn.execute("SELECT consecutive_failures FROM circuit_breakers WHERE target_key=?", (key,)).fetchone()
            fails = (int(cur["consecutive_failures"]) if cur else 0) + 1
            open_until = to_utc_iso(now + dt.timedelta(seconds=cooldown_s)) if fails >= threshold else ""
            conn.execute(
                "INSERT INTO circuit_breakers (target_key, agent, model, error_kind, consecutive_failures, open_until_utc, last_error, updated_at_utc) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(target_key) DO UPDATE SET error_kind=excluded.error_kind, consecutive_failures=excluded.consecutive_failures, open_until_utc=excluded.open_until_utc, last_error=excluded.last_error, updated_at_utc=excluded.updated_at_utc",
                (key, agent, model, error_kind, fails, open_until, detail[:400], now_iso),
            )
            return {"target_key": key, "consecutive_failures": fails, "open_until_utc": open_until}

    def record_breaker_success(self, agent: str, model: str, now_utc: dt.datetime | None = None) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM circuit_breakers WHERE target_key=?", (f"{agent}:{model}",))

    def list_breakers(self, now_utc: dt.datetime | None = None) -> list[dict[str, Any]]:
        now_iso = to_utc_iso(now_utc)
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM circuit_breakers ORDER BY updated_at_utc DESC").fetchall()]
        for r in rows:
            r["is_open"] = bool(r.get("open_until_utc") and str(r["open_until_utc"]) > now_iso)
        return rows

    def reset_breaker(self, target_key: str = "") -> int:
        with self._connect() as conn:
            if target_key:
                return conn.execute("DELETE FROM circuit_breakers WHERE target_key=?", (target_key,)).rowcount
            return conn.execute("DELETE FROM circuit_breakers").rowcount

    def record_agent_version(self, agent: str, version: str, binary: str, *, contract_ok: bool = True, contract_error: str = "", now_utc: dt.datetime | None = None) -> bool:
        now_iso = to_utc_iso(now_utc)
        with self._connect() as conn:
            prev = conn.execute("SELECT version FROM agent_versions WHERE agent=?", (agent,)).fetchone()
            changed = bool(prev and prev["version"] and version and str(prev["version"]) != version)
            conn.execute(
                "INSERT INTO agent_versions (agent, version, binary, contract_ok, contract_error, checked_at_utc) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(agent) DO UPDATE SET version=excluded.version, binary=excluded.binary, contract_ok=excluded.contract_ok, contract_error=excluded.contract_error, checked_at_utc=excluded.checked_at_utc",
                (agent, version[:120], binary[:260], 1 if contract_ok else 0, contract_error[:400], now_iso),
            )
        return changed

    def list_agent_versions(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            return {str(r["agent"]): {**dict(r), "contract_ok": bool(r["contract_ok"])} for r in conn.execute("SELECT * FROM agent_versions ORDER BY agent ASC").fetchall()}

    def get_meta(self, key: str) -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT v FROM meta_kv WHERE k=?", (key,)).fetchone()
            return str(row["v"]) if row else ""

    def set_meta(self, key: str, value: str, now_utc: dt.datetime | None = None) -> None:
        with self._connect() as conn:
            conn.execute("INSERT INTO meta_kv (k, v, updated_at_utc) VALUES (?,?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_at_utc=excluded.updated_at_utc", (key, value, to_utc_iso(now_utc)))

    def recent_consecutive_failures(self, repo_id: str, task_id: str, limit: int = 10, *, include_deferred_quota: bool = False) -> int:
        bad = ("failed", "deferred_quota") if include_deferred_quota else ("failed",)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status FROM runs WHERE repo_id=? AND task_id=? AND status IN ('succeeded', 'failed', 'deferred_quota') ORDER BY started_at_utc DESC LIMIT ?",
                (repo_id, task_id, limit),
            ).fetchall()
        streak = 0
        for r in rows:
            if r["status"] in bad:
                streak += 1
            else:
                break
        return streak

    def acquire_lock(self, lock_name: str, owner_run_id: str, ttl_seconds: int = 1800, now_utc: dt.datetime | None = None, owner_pid: int | None = None, boot_id: str | None = None) -> bool:
        self.reconcile_dead_owners(now_utc=now_utc, boot_id=boot_id)
        now = now_utc or utc_now()
        pid = os.getpid() if owner_pid is None else int(owner_pid)
        bid = host_boot_id() if boot_id is None else boot_id
        with self._connect() as conn:
            try:
                conn.execute(
                    "INSERT INTO resource_locks (lock_name, owner_run_id, owner_pid, host_boot_id, acquired_at_utc, expires_at_utc) VALUES (?,?,?,?,?,?)",
                    (lock_name, owner_run_id, pid, bid, to_utc_iso(now), to_utc_iso(now + dt.timedelta(seconds=max(30, ttl_seconds)))),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def release_lock(self, lock_name: str, owner_run_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM resource_locks WHERE lock_name=? AND owner_run_id=?", (lock_name, owner_run_id))

    def renew_lock(self, lock_name: str, owner_run_id: str, ttl_seconds: int = 300, now_utc: dt.datetime | None = None) -> bool:
        exp = to_utc_iso((now_utc or utc_now()) + dt.timedelta(seconds=max(30, ttl_seconds)))
        with self._connect() as conn:
            return conn.execute(
                "UPDATE resource_locks SET expires_at_utc=? WHERE lock_name=? AND owner_run_id=?",
                (exp, lock_name, owner_run_id),
            ).rowcount > 0

    def add_oneshot(self, *, job_id: str, repo_id: str, title: str, run_at_utc: str, payload: dict[str, Any], expires_at_utc: str = "", on_interrupt: str = "abort", now_utc: dt.datetime | None = None) -> dict[str, Any]:
        ts = to_utc_iso(now_utc)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO oneshot_jobs (job_id, repo_id, title, run_at_utc, expires_at_utc, payload_json, status, on_interrupt, created_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,'pending',?,?,?)",
                (job_id, repo_id, title, run_at_utc, expires_at_utc, json.dumps(payload, ensure_ascii=False), on_interrupt, ts, ts),
            )
        return {"job_id": job_id, "repo_id": repo_id, "title": title, "run_at_utc": run_at_utc, "expires_at_utc": expires_at_utc, "on_interrupt": on_interrupt, "status": "pending"}

    def list_oneshots(self, *, repo_id: str = "", include_finished: bool = False) -> list[dict[str, Any]]:
        self.reconcile_dead_owners()
        clauses, params = [], []
        if repo_id:
            clauses.append("repo_id=?")
            params.append(repo_id)
        if not include_finished:
            clauses.append("status IN ('pending', 'running')")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM oneshot_jobs {where} ORDER BY run_at_utc ASC", params).fetchall()]
        for r in rows:
            r["payload"] = json.loads(r.pop("payload_json"))
        return rows

    def claim_due_oneshots(self, now_utc: dt.datetime | None = None, *, owner_pid: int | None = None, boot_id: str | None = None) -> list[dict[str, Any]]:
        self.reconcile_dead_owners(now_utc=now_utc, boot_id=boot_id)
        now_iso = to_utc_iso(now_utc)
        pid = os.getpid() if owner_pid is None else int(owner_pid)
        bid = host_boot_id() if boot_id is None else boot_id
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM oneshot_jobs WHERE status='pending' AND run_at_utc <= ? ORDER BY run_at_utc ASC", (now_iso,)).fetchall()]
            for r in rows:
                conn.execute("UPDATE oneshot_jobs SET status='running', owner_pid=?, host_boot_id=?, updated_at_utc=? WHERE job_id=?", (pid, bid, now_iso, r["job_id"]))
                r["payload"] = json.loads(r.pop("payload_json"))
        return rows

    def update_oneshot_status(self, job_id: str, status: str, *, run_id: str = "", now_utc: dt.datetime | None = None) -> bool:
        with self._connect() as conn:
            return conn.execute(
                "UPDATE oneshot_jobs SET status=?, run_id=CASE WHEN ?!='' THEN ? ELSE run_id END, updated_at_utc=? WHERE job_id=?",
                (status, run_id, run_id, to_utc_iso(now_utc), job_id),
            ).rowcount > 0

    def prune(self, *, db_retention_days: int = 90, now_utc: dt.datetime | None = None) -> dict[str, int]:
        self.reconcile_dead_owners(now_utc=now_utc)
        cutoff = to_utc_iso((now_utc or utc_now()) - dt.timedelta(days=max(1, db_retention_days)))
        with self._connect() as conn:
            r_del = conn.execute("DELETE FROM runs WHERE started_at_utc < ? AND status != 'running'", (cutoff,)).rowcount
            o_del = conn.execute("DELETE FROM oneshot_jobs WHERE updated_at_utc < ? AND status NOT IN ('pending', 'running')", (cutoff,)).rowcount
        return {"runs_deleted": r_del, "oneshots_deleted": o_del}

"""Single SQLite WAL ledger for runs, steps, raw attempts, oneshots, and locks."""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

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
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=10000;

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    trigger_kind TEXT NOT NULL,
    slot_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    run_dir TEXT NOT NULL DEFAULT '',
    output_path TEXT NOT NULL DEFAULT '',
    artifacts_dir TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    started_at_utc TEXT NOT NULL,
    finished_at_utc TEXT NOT NULL DEFAULT '',
    elapsed_seconds REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_runs_repo_started ON runs(repo_id, started_at_utc DESC);
CREATE INDEX IF NOT EXISTS idx_runs_slot ON runs(repo_id, task_id, slot_key);

CREATE TABLE IF NOT EXISTS step_runs (
    step_run_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    step_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    tier_used TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    retry_index INTEGER NOT NULL DEFAULT 0,
    output_path TEXT NOT NULL DEFAULT '',
    error_summary TEXT NOT NULL DEFAULT '',
    started_at_utc TEXT NOT NULL,
    finished_at_utc TEXT NOT NULL DEFAULT '',
    elapsed_seconds REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_step_runs_run ON step_runs(run_id, started_at_utc ASC);

CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    step_run_id TEXT NOT NULL REFERENCES step_runs(step_run_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    agent TEXT NOT NULL,
    model TEXT NOT NULL,
    effort TEXT NOT NULL DEFAULT '',
    exit_code INTEGER NOT NULL DEFAULT 0,
    error_kind TEXT NOT NULL DEFAULT '',
    raw_error TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    elapsed_seconds REAL NOT NULL DEFAULT 0.0,
    started_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attempts_step ON attempts(step_run_id, seq ASC);

CREATE TABLE IF NOT EXISTS oneshot_jobs (
    job_id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL,
    title TEXT NOT NULL,
    run_at_utc TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    run_id TEXT NOT NULL DEFAULT '',
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oneshot_due ON oneshot_jobs(status, run_at_utc ASC);

CREATE TABLE IF NOT EXISTS resource_locks (
    lock_name TEXT PRIMARY KEY,
    owner_run_id TEXT NOT NULL,
    owner_pid INTEGER NOT NULL,
    acquired_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL
);
"""


class SchedulerStore:
    def __init__(self, home_dir: str | Path | None = None) -> None:
        self.home_dir = resolve_home_dir(home_dir)
        self.path = self.home_dir / "scheduler.db"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_DDL)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def create_run(
        self,
        *,
        repo_id: str,
        task_id: str,
        trigger_kind: str,
        slot_key: str = "",
        run_dir: str = "",
        output_path: str = "",
        artifacts_dir: str = "",
        status: str = "running",
        run_id: str | None = None,
        now_utc: dt.datetime | None = None,
    ) -> str:
        rid = run_id or f"run-{to_utc_iso(now_utc).replace('-', '').replace(':', '')}-{uuid.uuid4().hex[:6]}"
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO runs
                   (run_id, repo_id, task_id, trigger_kind, slot_key, status,
                    run_dir, output_path, artifacts_dir, summary, started_at_utc)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)""",
                (rid, repo_id, task_id, trigger_kind, slot_key, status, run_dir, output_path, artifacts_dir, to_utc_iso(now_utc)),
            )
        return rid

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        summary: str = "",
        elapsed_seconds: float = 0.0,
        output_path: str | None = None,
        now_utc: dt.datetime | None = None,
    ) -> None:
        with self._connect() as conn:
            if output_path is not None:
                conn.execute(
                    "UPDATE runs SET status=?, summary=?, elapsed_seconds=?, output_path=?, finished_at_utc=? WHERE run_id=?",
                    (status, summary[:1200], round(elapsed_seconds, 3), output_path, to_utc_iso(now_utc), run_id),
                )
            else:
                conn.execute(
                    "UPDATE runs SET status=?, summary=?, elapsed_seconds=?, finished_at_utc=? WHERE run_id=?",
                    (status, summary[:1200], round(elapsed_seconds, 3), to_utc_iso(now_utc), run_id),
                )

    def has_slot_run(self, repo_id: str, task_id: str, slot_key: str) -> bool:
        if not slot_key:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM runs WHERE repo_id=? AND task_id=? AND slot_key=? LIMIT 1",
                (repo_id, task_id, slot_key),
            ).fetchone()
            return row is not None

    def create_step_run(
        self,
        *,
        run_id: str,
        step_id: str,
        kind: str,
        tier_used: str = "",
        retry_index: int = 0,
        now_utc: dt.datetime | None = None,
    ) -> str:
        srid = f"step-{uuid.uuid4().hex[:10]}"
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO step_runs
                   (step_run_id, run_id, step_id, kind, tier_used, status, retry_index, started_at_utc)
                   VALUES (?, ?, ?, ?, ?, 'running', ?, ?)""",
                (srid, run_id, step_id, kind, tier_used, retry_index, to_utc_iso(now_utc)),
            )
        return srid

    def finish_step_run(
        self,
        step_run_id: str,
        *,
        status: str,
        output_path: str = "",
        error_summary: str = "",
        elapsed_seconds: float = 0.0,
        now_utc: dt.datetime | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """UPDATE step_runs SET status=?, output_path=?, error_summary=?, elapsed_seconds=?, finished_at_utc=?
                   WHERE step_run_id=?""",
                (status, output_path, error_summary[:1200], round(elapsed_seconds, 3), to_utc_iso(now_utc), step_run_id),
            )

    def record_attempt(
        self,
        *,
        step_run_id: str,
        seq: int,
        agent: str,
        model: str,
        effort: str,
        exit_code: int,
        error_kind: str,
        raw_error: str,
        session_id: str,
        elapsed_seconds: float,
        now_utc: dt.datetime | None = None,
    ) -> str:
        aid = f"att-{uuid.uuid4().hex[:10]}"
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO attempts
                   (attempt_id, step_run_id, seq, agent, model, effort, exit_code,
                    error_kind, raw_error, session_id, elapsed_seconds, started_at_utc)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (aid, step_run_id, seq, agent, model, effort, int(exit_code), error_kind, raw_error[:1000], session_id, round(elapsed_seconds, 3), to_utc_iso(now_utc)),
            )
        return aid

    def inspect_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if not row:
                return None
            run = dict(row)
            steps = [dict(r) for r in conn.execute("SELECT * FROM step_runs WHERE run_id=? ORDER BY started_at_utc ASC", (run_id,)).fetchall()]
            for st in steps:
                atts = [dict(a) for a in conn.execute("SELECT * FROM attempts WHERE step_run_id=? ORDER BY seq ASC", (st["step_run_id"],)).fetchall()]
                st["attempts"] = atts
            run["steps"] = steps
            return run

    def list_runs(self, *, repo_id: str = "", task_id: str = "", status: str = "", limit: int = 40) -> list[dict[str, Any]]:
        clauses, params = [], []
        if repo_id:
            clauses.append("repo_id=?")
            params.append(repo_id)
        if task_id:
            clauses.append("task_id=?")
            params.append(task_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(200, int(limit))))
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(f"SELECT * FROM runs {where} ORDER BY started_at_utc DESC LIMIT ?", params).fetchall()]

    def recent_consecutive_failures(self, repo_id: str, task_id: str, limit: int = 10) -> int:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status FROM runs WHERE repo_id=? AND task_id=? AND status IN ('succeeded', 'failed') ORDER BY started_at_utc DESC LIMIT ?",
                (repo_id, task_id, limit),
            ).fetchall()
        streak = 0
        for r in rows:
            if r["status"] == "failed":
                streak += 1
            else:
                break
        return streak

    def acquire_lock(self, lock_name: str, owner_run_id: str, ttl_seconds: int = 1800, now_utc: dt.datetime | None = None) -> bool:
        now = now_utc or utc_now()
        now_iso = to_utc_iso(now)
        exp_iso = to_utc_iso(now + dt.timedelta(seconds=max(30, ttl_seconds)))
        with self._connect() as conn:
            conn.execute("DELETE FROM resource_locks WHERE expires_at_utc <= ?", (now_iso,))
            try:
                conn.execute(
                    "INSERT INTO resource_locks (lock_name, owner_run_id, owner_pid, acquired_at_utc, expires_at_utc) VALUES (?, ?, ?, ?, ?)",
                    (lock_name, owner_run_id, os.getpid(), now_iso, exp_iso),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def release_lock(self, lock_name: str, owner_run_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM resource_locks WHERE lock_name=? AND owner_run_id=?", (lock_name, owner_run_id))

    def count_active_slots(self, prefix: str, now_utc: dt.datetime | None = None) -> int:
        now_iso = to_utc_iso(now_utc)
        with self._connect() as conn:
            conn.execute("DELETE FROM resource_locks WHERE expires_at_utc <= ?", (now_iso,))
            row = conn.execute("SELECT COUNT(*) AS c FROM resource_locks WHERE lock_name LIKE ?", (f"{prefix}%",)).fetchone()
            return int(row["c"]) if row else 0

    def add_oneshot(self, *, job_id: str, repo_id: str, title: str, run_at_utc: str, payload: dict[str, Any], now_utc: dt.datetime | None = None) -> dict[str, Any]:
        ts = to_utc_iso(now_utc)
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO oneshot_jobs (job_id, repo_id, title, run_at_utc, payload_json, status, created_at_utc, updated_at_utc)
                   VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (job_id, repo_id, title, run_at_utc, json.dumps(payload, ensure_ascii=False), ts, ts),
            )
        return {"job_id": job_id, "repo_id": repo_id, "title": title, "run_at_utc": run_at_utc, "status": "pending"}

    def list_oneshots(self, *, repo_id: str = "", include_finished: bool = False) -> list[dict[str, Any]]:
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

    def claim_due_oneshots(self, now_utc: dt.datetime | None = None) -> list[dict[str, Any]]:
        now_iso = to_utc_iso(now_utc)
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM oneshot_jobs WHERE status='pending' AND run_at_utc <= ? ORDER BY run_at_utc ASC", (now_iso,)).fetchall()]
            for r in rows:
                conn.execute("UPDATE oneshot_jobs SET status='running', updated_at_utc=? WHERE job_id=?", (now_iso, r["job_id"]))
                r["payload"] = json.loads(r.pop("payload_json"))
        return rows

    def update_oneshot_status(self, job_id: str, status: str, *, run_id: str = "", now_utc: dt.datetime | None = None) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE oneshot_jobs SET status=?, run_id=CASE WHEN ?!='' THEN ? ELSE run_id END, updated_at_utc=? WHERE job_id=?",
                (status, run_id, run_id, to_utc_iso(now_utc), job_id),
            )
            return cur.rowcount > 0

    def prune(self, *, db_retention_days: int = 90, now_utc: dt.datetime | None = None) -> dict[str, int]:
        cutoff = to_utc_iso((now_utc or utc_now()) - dt.timedelta(days=max(1, db_retention_days)))
        with self._connect() as conn:
            r_del = conn.execute("DELETE FROM runs WHERE started_at_utc < ? AND status != 'running'", (cutoff,)).rowcount
            o_del = conn.execute("DELETE FROM oneshot_jobs WHERE updated_at_utc < ? AND status NOT IN ('pending', 'running')", (cutoff,)).rowcount
        return {"runs_deleted": r_del, "oneshots_deleted": o_del}

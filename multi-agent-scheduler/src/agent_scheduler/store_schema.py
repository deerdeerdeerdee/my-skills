"""SQLite DDL and idempotent schema migrations for SchedulerStore."""
from __future__ import annotations

import sqlite3

DDL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=10000;
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, repo_id TEXT NOT NULL, task_id TEXT NOT NULL, trigger_kind TEXT NOT NULL,
    slot_key TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, run_dir TEXT NOT NULL DEFAULT '',
    output_path TEXT NOT NULL DEFAULT '', artifacts_dir TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
    owner_pid INTEGER NOT NULL DEFAULT 0, host_boot_id TEXT NOT NULL DEFAULT '', on_interrupt TEXT NOT NULL DEFAULT 'abort',
    progress_text TEXT NOT NULL DEFAULT '', budget_scope_id TEXT NOT NULL DEFAULT '', lineage_root_run_id TEXT NOT NULL DEFAULT '',
    started_at_utc TEXT NOT NULL, finished_at_utc TEXT NOT NULL DEFAULT '', elapsed_seconds REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_runs_repo_started ON runs(repo_id, started_at_utc DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_slot_unique ON runs(repo_id, task_id, slot_key) WHERE slot_key != '';
CREATE TABLE IF NOT EXISTS step_runs (
    step_run_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    step_id TEXT NOT NULL, kind TEXT NOT NULL, tier_used TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
    retry_index INTEGER NOT NULL DEFAULT 0, output_path TEXT NOT NULL DEFAULT '', error_summary TEXT NOT NULL DEFAULT '',
    adopted_attempt_id TEXT NOT NULL DEFAULT '', adopted_family TEXT NOT NULL DEFAULT '',
    output_sha256 TEXT NOT NULL DEFAULT '', input_fingerprint TEXT NOT NULL DEFAULT '',
    started_at_utc TEXT NOT NULL, finished_at_utc TEXT NOT NULL DEFAULT '', elapsed_seconds REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_step_runs_run ON step_runs(run_id, started_at_utc ASC);
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY, step_run_id TEXT NOT NULL REFERENCES step_runs(step_run_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL, agent TEXT NOT NULL, model TEXT NOT NULL, effort TEXT NOT NULL DEFAULT '',
    exit_code INTEGER NOT NULL DEFAULT 0, error_kind TEXT NOT NULL DEFAULT '', raw_error TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '', elapsed_seconds REAL NOT NULL DEFAULT 0.0,
    input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0, est_cost_usd REAL NOT NULL DEFAULT 0.0, started_at_utc TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'finished', cost_pool TEXT NOT NULL DEFAULT 'abundant',
    reserved_cost_usd REAL NOT NULL DEFAULT 0.0, is_cost_observed INTEGER NOT NULL DEFAULT 1,
    is_adopted INTEGER NOT NULL DEFAULT 0, output_sha256 TEXT NOT NULL DEFAULT '',
    budget_scope_id TEXT NOT NULL DEFAULT '', owner_pid INTEGER NOT NULL DEFAULT 0, host_boot_id TEXT NOT NULL DEFAULT ''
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
    host_boot_id TEXT NOT NULL DEFAULT '', acquired_at_utc TEXT NOT NULL, expires_at_utc TEXT NOT NULL,
    lease_epoch INTEGER NOT NULL DEFAULT 1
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

MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("runs", "owner_pid", "INTEGER NOT NULL DEFAULT 0"),
    ("runs", "host_boot_id", "TEXT NOT NULL DEFAULT ''"),
    ("runs", "on_interrupt", "TEXT NOT NULL DEFAULT 'abort'"),
    ("runs", "progress_text", "TEXT NOT NULL DEFAULT ''"),
    ("runs", "budget_scope_id", "TEXT NOT NULL DEFAULT ''"),
    ("runs", "lineage_root_run_id", "TEXT NOT NULL DEFAULT ''"),
    ("step_runs", "adopted_attempt_id", "TEXT NOT NULL DEFAULT ''"),
    ("step_runs", "adopted_family", "TEXT NOT NULL DEFAULT ''"),
    ("step_runs", "output_sha256", "TEXT NOT NULL DEFAULT ''"),
    ("step_runs", "input_fingerprint", "TEXT NOT NULL DEFAULT ''"),
    ("oneshot_jobs", "expires_at_utc", "TEXT NOT NULL DEFAULT ''"),
    ("oneshot_jobs", "owner_pid", "INTEGER NOT NULL DEFAULT 0"),
    ("oneshot_jobs", "host_boot_id", "TEXT NOT NULL DEFAULT ''"),
    ("oneshot_jobs", "on_interrupt", "TEXT NOT NULL DEFAULT 'abort'"),
    ("oneshot_jobs", "retry_count", "INTEGER NOT NULL DEFAULT 0"),
    ("resource_locks", "host_boot_id", "TEXT NOT NULL DEFAULT ''"),
    ("resource_locks", "lease_epoch", "INTEGER NOT NULL DEFAULT 1"),
    ("attempts", "input_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("attempts", "output_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("attempts", "cache_read_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("attempts", "est_cost_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("attempts", "status", "TEXT NOT NULL DEFAULT 'finished'"),
    ("attempts", "cost_pool", "TEXT NOT NULL DEFAULT 'abundant'"),
    ("attempts", "reserved_cost_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("attempts", "is_cost_observed", "INTEGER NOT NULL DEFAULT 1"),
    ("attempts", "is_adopted", "INTEGER NOT NULL DEFAULT 0"),
    ("attempts", "output_sha256", "TEXT NOT NULL DEFAULT ''"),
    ("attempts", "budget_scope_id", "TEXT NOT NULL DEFAULT ''"),
    ("attempts", "owner_pid", "INTEGER NOT NULL DEFAULT 0"),
    ("attempts", "host_boot_id", "TEXT NOT NULL DEFAULT ''"),
)


def init_store_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    for table, col, ddl_type in MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl_type}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_attempts_bscope ON attempts(budget_scope_id, cost_pool, status)")

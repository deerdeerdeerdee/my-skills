"""Project-local SQLite WAL ledger (<state_dir>/ledger.db) for batches, jobs, and provenance assets."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from media_forge_pkg.db_conn import connect_wal, new_id, utc_now_iso

PROJECT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    spec_path TEXT NOT NULL DEFAULT '',
    track_id TEXT NOT NULL DEFAULT '',
    budget_cny REAL NOT NULL DEFAULT 15.0,
    spent_cny REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'running',
    review_sheet_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL DEFAULT '',
    shot_id TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT UNIQUE,
    kind TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    relay_id TEXT NOT NULL DEFAULT '',
    remote_task_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    loop_idx INTEGER NOT NULL DEFAULT 1,
    error_class TEXT NOT NULL DEFAULT '',
    est_cost_cny REAL NOT NULL DEFAULT 0.0,
    prompt TEXT NOT NULL DEFAULT '',
    output_rel_path TEXT NOT NULL DEFAULT '',
    l1_json TEXT NOT NULL DEFAULT '{}',
    l3_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_batch ON jobs(batch_id, shot_id);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);

CREATE TABLE IF NOT EXISTS assets (
    asset_id TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL DEFAULT '',
    rel_path TEXT UNIQUE NOT NULL,
    media_type TEXT NOT NULL,
    origin_type TEXT NOT NULL DEFAULT 'ai_concept',
    track_id TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    raw_source_rel TEXT NOT NULL DEFAULT '',
    parent_asset_ids_json TEXT NOT NULL DEFAULT '[]',
    style_id TEXT NOT NULL DEFAULT '',
    l1_passed INTEGER NOT NULL DEFAULT 1,
    l3_score INTEGER,
    l3_reviewer TEXT NOT NULL DEFAULT '',
    risk_notes TEXT NOT NULL DEFAULT '',
    approved_state TEXT NOT NULL DEFAULT 'pending',
    sink_synced_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assets_sha ON assets(sha256);
CREATE INDEX IF NOT EXISTS idx_assets_track ON assets(track_id);
"""


class ProjectLedger:
    """Concurrency-safe project-local SQLite WAL ledger (<state_dir>/ledger.db)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        with connect_wal(self.db_path) as conn:
            conn.executescript(PROJECT_SCHEMA_SQL)

    def upsert_batch(
        self, batch_id: str, *, spec_path: str = "", track_id: str = "", budget_cny: float = 15.0,
        spent_cny: float | None = None, status: str = "running", review_sheet_path: str = "",
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with connect_wal(self.db_path) as conn:
            prev = conn.execute("SELECT * FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
            sp = spent_cny if spent_cny is not None else (float(prev["spent_cny"]) if prev else 0.0)
            conn.execute(
                """INSERT INTO batches (batch_id, spec_path, track_id, budget_cny, spent_cny, status, review_sheet_path, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(batch_id) DO UPDATE SET
                    spec_path=COALESCE(NULLIF(excluded.spec_path,''), batches.spec_path),
                    track_id=COALESCE(NULLIF(excluded.track_id,''), batches.track_id),
                    budget_cny=excluded.budget_cny, spent_cny=excluded.spent_cny,
                    status=excluded.status,
                    review_sheet_path=COALESCE(NULLIF(excluded.review_sheet_path,''), batches.review_sheet_path),
                    updated_at=excluded.updated_at""",
                (batch_id, spec_path, track_id, float(budget_cny), round(float(sp), 4), status, review_sheet_path, now, now),
            )
            return dict(conn.execute("SELECT * FROM batches WHERE batch_id = ?", (batch_id,)).fetchone())

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        with connect_wal(self.db_path) as conn:
            row = conn.execute("SELECT * FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
            return dict(row) if row else None

    def upsert_job(self, job: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        jid = job.get("job_id") or new_id("job")
        with connect_wal(self.db_path) as conn:
            conn.execute(
                """INSERT INTO jobs
                   (job_id, batch_id, shot_id, idempotency_key, kind, provider, relay_id, remote_task_id,
                    status, loop_idx, error_class, est_cost_cny, prompt, output_rel_path, l1_json, l3_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(job_id) DO UPDATE SET
                    provider=excluded.provider, relay_id=excluded.relay_id, remote_task_id=excluded.remote_task_id,
                    status=excluded.status, loop_idx=excluded.loop_idx, error_class=excluded.error_class,
                    est_cost_cny=excluded.est_cost_cny, output_rel_path=excluded.output_rel_path,
                    l1_json=excluded.l1_json, l3_json=excluded.l3_json, updated_at=excluded.updated_at""",
                (
                    jid, str(job.get("batch_id") or ""), str(job.get("shot_id") or ""),
                    job.get("idempotency_key"), str(job.get("kind") or "image"),
                    str(job.get("provider") or ""), str(job.get("relay_id") or ""),
                    str(job.get("remote_task_id") or ""), str(job.get("status") or "pending"),
                    int(job.get("loop_idx") or 1), str(job.get("error_class") or ""),
                    round(float(job.get("est_cost_cny") or 0.0), 4), str(job.get("prompt") or ""),
                    str(job.get("output_rel_path") or ""),
                    json.dumps(job.get("l1") or {}, ensure_ascii=False),
                    json.dumps(job.get("l3") or {}, ensure_ascii=False),
                    now, now,
                ),
            )
            return dict(conn.execute("SELECT * FROM jobs WHERE job_id = ?", (jid,)).fetchone())

    def find_job_by_idempotency(self, key: str) -> dict[str, Any] | None:
        with connect_wal(self.db_path) as conn:
            row = conn.execute("SELECT * FROM jobs WHERE idempotency_key = ?", (key,)).fetchone()
            return dict(row) if row else None

    def list_jobs(self, *, batch_id: str | None = None, statuses: list[str] | None = None) -> list[dict[str, Any]]:
        q = "SELECT * FROM jobs WHERE 1=1"
        params: list[Any] = []
        if batch_id:
            q += " AND batch_id = ?"
            params.append(batch_id)
        if statuses:
            q += f" AND status IN ({','.join('?' for _ in statuses)})"
            params.extend(statuses)
        q += " ORDER BY created_at ASC"
        with connect_wal(self.db_path) as conn:
            return [dict(r) for r in conn.execute(q, params).fetchall()]

    def batch_spent_cny(self, batch_id: str) -> float:
        with connect_wal(self.db_path) as conn:
            row = conn.execute("SELECT COALESCE(SUM(est_cost_cny), 0) AS s FROM jobs WHERE batch_id = ?", (batch_id,)).fetchone()
            return round(float(row["s"]), 4)

    def shot_spent_cny(self, batch_id: str, shot_id: str) -> float:
        with connect_wal(self.db_path) as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(est_cost_cny), 0) AS s FROM jobs WHERE batch_id = ? AND shot_id = ?",
                (batch_id, shot_id),
            ).fetchone()
            return round(float(row["s"]), 4)

    def upsert_asset(self, asset: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        aid = asset.get("asset_id") or new_id("ast")
        rel_path = str(asset["rel_path"]).replace("\\", "/").lstrip("./")
        with connect_wal(self.db_path) as conn:
            conn.execute(
                """INSERT INTO assets
                   (asset_id, sha256, rel_path, media_type, origin_type, track_id, source_url, raw_source_rel,
                    parent_asset_ids_json, style_id, l1_passed, l3_score, l3_reviewer, risk_notes, approved_state, sink_synced_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(rel_path) DO UPDATE SET
                    sha256=excluded.sha256, origin_type=excluded.origin_type,
                    track_id=COALESCE(NULLIF(excluded.track_id,''), assets.track_id),
                    source_url=COALESCE(NULLIF(excluded.source_url,''), assets.source_url),
                    raw_source_rel=COALESCE(NULLIF(excluded.raw_source_rel,''), assets.raw_source_rel),
                    style_id=COALESCE(NULLIF(excluded.style_id,''), assets.style_id),
                    l1_passed=excluded.l1_passed, l3_score=COALESCE(excluded.l3_score, assets.l3_score),
                    l3_reviewer=COALESCE(NULLIF(excluded.l3_reviewer,''), assets.l3_reviewer),
                    risk_notes=COALESCE(NULLIF(excluded.risk_notes,''), assets.risk_notes),
                    approved_state=excluded.approved_state, sink_synced_at=excluded.sink_synced_at""",
                (
                    aid, str(asset.get("sha256") or ""), rel_path, str(asset.get("media_type") or "image"),
                    str(asset.get("origin_type") or "ai_concept"), str(asset.get("track_id") or ""),
                    str(asset.get("source_url") or ""), str(asset.get("raw_source_rel") or ""),
                    json.dumps(asset.get("parent_asset_ids") or [], ensure_ascii=False),
                    str(asset.get("style_id") or ""), int(bool(asset.get("l1_passed", True))),
                    asset.get("l3_score"), str(asset.get("l3_reviewer") or ""),
                    str(asset.get("risk_notes") or ""), str(asset.get("approved_state") or "pending"),
                    str(asset.get("sink_synced_at") or ""), now,
                ),
            )
            return dict(conn.execute("SELECT * FROM assets WHERE rel_path = ?", (rel_path,)).fetchone())

    def list_assets(self, *, track_id: str | None = None, origin_type: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        q = "SELECT * FROM assets WHERE 1=1"
        params: list[Any] = []
        if track_id:
            q += " AND track_id = ?"
            params.append(track_id)
        if origin_type:
            q += " AND origin_type = ?"
            params.append(origin_type)
        q += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with connect_wal(self.db_path) as conn:
            return [dict(r) for r in conn.execute(q, params).fetchall()]

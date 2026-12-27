"""Machine-global SQLite WAL ledger (~/.media-forge/global.db) + ProjectLedger re-export."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from media_forge_pkg.db_conn import connect_wal, file_sha256, new_id, utc_now_iso
from media_forge_pkg.project_ledger import ProjectLedger

__all__ = ["GlobalLedger", "ProjectLedger", "file_sha256", "new_id", "utc_now_iso"]

GLOBAL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS channel_state (
    channel_id TEXT PRIMARY KEY,
    relay_id TEXT NOT NULL,
    api_key_env TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'direct',
    status TEXT NOT NULL DEFAULT 'unverified',
    cap_matrix_json TEXT NOT NULL DEFAULT '{}',
    cooldown_until_ts REAL NOT NULL DEFAULT 0,
    cooldown_reason TEXT NOT NULL DEFAULT '',
    last_probed_at TEXT NOT NULL DEFAULT '',
    last_balance_cny REAL,
    balance_checked_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_channel_relay_key ON channel_state(relay_id, api_key_env);

CREATE TABLE IF NOT EXISTS usage_events (
    event_id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    day_utc TEXT NOT NULL,
    month_utc TEXT NOT NULL,
    project TEXT NOT NULL DEFAULT '',
    channel_id TEXT NOT NULL,
    relay_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    capability TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    error_class TEXT NOT NULL DEFAULT '',
    latency_s REAL NOT NULL DEFAULT 0,
    est_cost_cny REAL NOT NULL DEFAULT 0,
    l1_passed INTEGER,
    l3_score INTEGER,
    accepted INTEGER
);
CREATE INDEX IF NOT EXISTS idx_usage_day ON usage_events(day_utc);
CREATE INDEX IF NOT EXISTS idx_usage_channel ON usage_events(channel_id, kind);

CREATE TABLE IF NOT EXISTS lessons (
    lesson_id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    model_family TEXT NOT NULL DEFAULT '',
    symptom TEXT NOT NULL,
    fix_rule TEXT NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS relay_state (
    relay_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'active',
    daily_cap_cny REAL,
    manual_topup_cny REAL,
    last_balance_cny REAL,
    last_balance_checked_at TEXT NOT NULL DEFAULT '',
    drift_notes TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
"""


class GlobalLedger:
    """Concurrency-safe machine-global SQLite WAL ledger (~/.media-forge/global.db)."""

    MAX_LESSONS = 100

    def __init__(self, home_dir: Path) -> None:
        self.db_path = Path(home_dir) / "global.db"
        with connect_wal(self.db_path) as conn:
            conn.executescript(GLOBAL_SCHEMA_SQL)

    @staticmethod
    def _decode_channel_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["cap_matrix"] = json.loads(d.pop("cap_matrix_json") or "{}")
        except json.JSONDecodeError:
            d["cap_matrix"] = {}
        return d

    def get_channel_state(self, channel_id: str) -> dict[str, Any] | None:
        with connect_wal(self.db_path) as conn:
            row = conn.execute("SELECT * FROM channel_state WHERE channel_id = ?", (channel_id,)).fetchone()
            return self._decode_channel_row(row) if row else None

    def list_channel_states(self) -> dict[str, dict[str, Any]]:
        with connect_wal(self.db_path) as conn:
            rows = conn.execute("SELECT * FROM channel_state").fetchall()
            return {r["channel_id"]: self._decode_channel_row(r) for r in rows}

    def upsert_channel_state(
        self, channel_id: str, *, relay_id: str, api_key_env: str = "", source: str = "direct",
        status: str | None = None, cap_updates: dict[str, Any] | None = None,
        cooldown_until_ts: float | None = None, cooldown_reason: str | None = None,
        last_probed_at: str | None = None, last_balance_cny: float | None = None,
        balance_checked_at: str | None = None,
    ) -> dict[str, Any]:
        now_iso = utc_now_iso()
        with connect_wal(self.db_path) as conn:
            existing = conn.execute("SELECT * FROM channel_state WHERE channel_id = ?", (channel_id,)).fetchone()
            cur = self._decode_channel_row(existing) if existing else {
                "status": "unverified", "cap_matrix": {}, "cooldown_until_ts": 0.0,
                "cooldown_reason": "", "last_probed_at": "", "last_balance_cny": None, "balance_checked_at": "",
            }
            caps = dict(cur.get("cap_matrix") or {})
            if cap_updates:
                caps.update(cap_updates)
            conn.execute(
                """INSERT INTO channel_state
                   (channel_id, relay_id, api_key_env, source, status, cap_matrix_json,
                    cooldown_until_ts, cooldown_reason, last_probed_at, last_balance_cny, balance_checked_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(channel_id) DO UPDATE SET
                    relay_id=excluded.relay_id, api_key_env=excluded.api_key_env, source=excluded.source,
                    status=excluded.status, cap_matrix_json=excluded.cap_matrix_json,
                    cooldown_until_ts=excluded.cooldown_until_ts, cooldown_reason=excluded.cooldown_reason,
                    last_probed_at=excluded.last_probed_at, last_balance_cny=excluded.last_balance_cny,
                    balance_checked_at=excluded.balance_checked_at, updated_at=excluded.updated_at""",
                (
                    channel_id, relay_id, api_key_env, source,
                    status if status is not None else cur["status"],
                    json.dumps(caps, ensure_ascii=False),
                    cooldown_until_ts if cooldown_until_ts is not None else float(cur["cooldown_until_ts"] or 0.0),
                    (cooldown_reason[:240] if cooldown_reason is not None else cur["cooldown_reason"]),
                    last_probed_at if last_probed_at is not None else cur["last_probed_at"],
                    last_balance_cny if last_balance_cny is not None else cur["last_balance_cny"],
                    balance_checked_at if balance_checked_at is not None else cur["balance_checked_at"],
                    now_iso,
                ),
            )
            return self._decode_channel_row(conn.execute("SELECT * FROM channel_state WHERE channel_id = ?", (channel_id,)).fetchone())

    def is_cooling(self, channel_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else now
        st = self.get_channel_state(channel_id)
        if st and float(st.get("cooldown_until_ts") or 0.0) > ts:
            return {"until_ts": st["cooldown_until_ts"], "reason": st.get("cooldown_reason", "")}
        return None

    def mark_cooldown(
        self, channel_id: str, *, relay_id: str, api_key_env: str = "", minutes: int, reason: str,
        status: str | None = None, cap_updates: dict[str, Any] | None = None, now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        until = round(ts + max(0, minutes) * 60.0, 2) if minutes > 0 else 0.0
        self.upsert_channel_state(
            channel_id, relay_id=relay_id, api_key_env=api_key_env, status=status,
            cap_updates=cap_updates, cooldown_until_ts=until, cooldown_reason=reason,
        )

    def mark_key_group_status(
        self, *, relay_id: str, api_key_env: str, channel_ids: list[str], status: str,
        minutes: int, reason: str, now: float | None = None,
    ) -> list[str]:
        ts = time.time() if now is None else now
        until = round(ts + max(0, minutes) * 60.0, 2) if minutes > 0 else 0.0
        for cid in channel_ids:
            self.upsert_channel_state(
                cid, relay_id=relay_id, api_key_env=api_key_env, status=status,
                cooldown_until_ts=until, cooldown_reason=reason,
            )
        return list(channel_ids)

    def clear_cooldown(self, channel_id: str | None = None) -> int:
        with connect_wal(self.db_path) as conn:
            if channel_id:
                cur = conn.execute(
                    "UPDATE channel_state SET cooldown_until_ts=0, cooldown_reason='', updated_at=? WHERE channel_id=?",
                    (utc_now_iso(), channel_id),
                )
            else:
                cur = conn.execute("UPDATE channel_state SET cooldown_until_ts=0, cooldown_reason='', updated_at=?", (utc_now_iso(),))
            return cur.rowcount

    def record_usage(
        self, *, channel_id: str, relay_id: str, kind: str, status: str, est_cost_cny: float = 0.0,
        project: str = "", capability: str = "", error_class: str = "", latency_s: float = 0.0,
        l1_passed: bool | None = None, l3_score: int | None = None, accepted: bool | None = None,
        now: float | None = None,
    ) -> str:
        ts = time.time() if now is None else now
        now_dt = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc)
        eid = new_id("evt")
        with connect_wal(self.db_path) as conn:
            conn.execute(
                """INSERT INTO usage_events
                   (event_id, ts, day_utc, month_utc, project, channel_id, relay_id, kind, capability,
                    status, error_class, latency_s, est_cost_cny, l1_passed, l3_score, accepted)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    eid, ts, now_dt.strftime("%Y-%m-%d"), now_dt.strftime("%Y-%m"), project,
                    channel_id, relay_id, kind, capability, status, error_class, round(latency_s, 3),
                    round(float(est_cost_cny), 4),
                    (None if l1_passed is None else int(bool(l1_passed))),
                    l3_score,
                    (None if accepted is None else int(bool(accepted))),
                ),
            )
        return eid

    def daily_spend_cny(self, *, day_utc: str | None = None) -> float:
        day = day_utc or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        with connect_wal(self.db_path) as conn:
            row = conn.execute("SELECT COALESCE(SUM(est_cost_cny), 0) AS s FROM usage_events WHERE day_utc = ?", (day,)).fetchone()
            return round(float(row["s"]), 4)

    def monthly_spend_cny(self, *, month_utc: str | None = None) -> float:
        month = month_utc or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m")
        with connect_wal(self.db_path) as conn:
            row = conn.execute("SELECT COALESCE(SUM(est_cost_cny), 0) AS s FROM usage_events WHERE month_utc = ?", (month,)).fetchone()
            return round(float(row["s"]), 4)

    def relay_spend_since(self, relay_id: str, *, days: int = 30) -> float:
        cutoff = time.time() - days * 86400.0
        with connect_wal(self.db_path) as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(est_cost_cny), 0) AS s FROM usage_events WHERE relay_id = ? AND ts >= ?",
                (relay_id, cutoff),
            ).fetchone()
            return round(float(row["s"]), 4)

    def relay_daily_spend_cny(self, relay_id: str, *, day_utc: str | None = None) -> float:
        day = day_utc or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        with connect_wal(self.db_path) as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(est_cost_cny), 0) AS s FROM usage_events WHERE relay_id = ? AND day_utc = ?",
                (relay_id, day),
            ).fetchone()
            return round(float(row["s"]), 4)

    def get_relay_state(self, relay_id: str) -> dict[str, Any] | None:
        with connect_wal(self.db_path) as conn:
            row = conn.execute("SELECT * FROM relay_state WHERE relay_id = ?", (relay_id,)).fetchone()
            return dict(row) if row else None

    def list_relay_states(self) -> dict[str, dict[str, Any]]:
        with connect_wal(self.db_path) as conn:
            return {r["relay_id"]: dict(r) for r in conn.execute("SELECT * FROM relay_state").fetchall()}

    def upsert_relay_state(
        self, relay_id: str, *, status: str | None = None, daily_cap_cny: float | None = None,
        manual_topup_cny: float | None = None, last_balance_cny: float | None = None,
        last_balance_checked_at: str | None = None, drift_notes: str | None = None,
    ) -> dict[str, Any]:
        now_iso = utc_now_iso()
        with connect_wal(self.db_path) as conn:
            prev = conn.execute("SELECT * FROM relay_state WHERE relay_id = ?", (relay_id,)).fetchone()
            cur = dict(prev) if prev else {
                "status": "active", "daily_cap_cny": None, "manual_topup_cny": None,
                "last_balance_cny": None, "last_balance_checked_at": "", "drift_notes": "",
            }
            conn.execute(
                """INSERT INTO relay_state
                   (relay_id, status, daily_cap_cny, manual_topup_cny, last_balance_cny, last_balance_checked_at, drift_notes, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(relay_id) DO UPDATE SET
                    status=excluded.status, daily_cap_cny=excluded.daily_cap_cny,
                    manual_topup_cny=excluded.manual_topup_cny, last_balance_cny=excluded.last_balance_cny,
                    last_balance_checked_at=excluded.last_balance_checked_at,
                    drift_notes=excluded.drift_notes, updated_at=excluded.updated_at""",
                (
                    relay_id,
                    status if status is not None else cur["status"],
                    daily_cap_cny if daily_cap_cny is not None else cur["daily_cap_cny"],
                    manual_topup_cny if manual_topup_cny is not None else cur["manual_topup_cny"],
                    last_balance_cny if last_balance_cny is not None else cur["last_balance_cny"],
                    last_balance_checked_at if last_balance_checked_at is not None else cur["last_balance_checked_at"],
                    (drift_notes[:240] if drift_notes is not None else cur["drift_notes"]),
                    now_iso,
                ),
            )
            return dict(conn.execute("SELECT * FROM relay_state WHERE relay_id = ?", (relay_id,)).fetchone())

    def recent_quality_failures(self, channel_id: str, *, window: int = 3) -> int:
        with connect_wal(self.db_path) as conn:
            rows = conn.execute(
                "SELECT l1_passed, l3_score, status FROM usage_events WHERE channel_id = ? ORDER BY ts DESC LIMIT ?",
                (channel_id, window),
            ).fetchall()
        fails = 0
        for r in rows:
            if r["status"] != "ok" or r["l1_passed"] == 0 or (r["l3_score"] is not None and int(r["l3_score"]) < 70):
                fails += 1
            else:
                break
        return fails

    def ecpa_stats(self, *, days: int = 30) -> dict[str, dict[str, Any]]:
        cutoff = time.time() - days * 86400.0
        with connect_wal(self.db_path) as conn:
            rows = conn.execute(
                """SELECT channel_id, relay_id, kind,
                          COUNT(*) AS total_runs,
                          SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) AS ok_runs,
                          SUM(CASE WHEN accepted=1 OR (accepted IS NULL AND status='ok' AND COALESCE(l1_passed,1)=1 AND COALESCE(l3_score,85)>=85) THEN 1 ELSE 0 END) AS approved_runs,
                          COALESCE(SUM(est_cost_cny), 0) AS total_cost_cny,
                          AVG(CASE WHEN l3_score IS NOT NULL THEN l3_score END) AS avg_l3_score,
                          AVG(CASE WHEN latency_s > 0 THEN latency_s END) AS avg_latency_s
                   FROM usage_events WHERE ts >= ?
                   GROUP BY channel_id, relay_id, kind""",
                (cutoff,),
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            total, ok, appr = int(r["total_runs"] or 0), int(r["ok_runs"] or 0), int(r["approved_runs"] or 0)
            cost = round(float(r["total_cost_cny"] or 0.0), 4)
            out[r["channel_id"]] = {
                "channel_id": r["channel_id"], "relay_id": r["relay_id"], "kind": r["kind"],
                "total_runs": total, "ok_runs": ok, "approved_runs": appr,
                "success_rate": round(ok / max(1, total), 3), "approval_rate": round(appr / max(1, total), 3),
                "total_cost_cny": cost, "ecpa_cny": round(cost / appr, 4) if appr > 0 else None,
                "avg_l3_score": round(float(r["avg_l3_score"]), 1) if r["avg_l3_score"] is not None else None,
                "avg_latency_s": round(float(r["avg_latency_s"]), 2) if r["avg_latency_s"] is not None else None,
            }
        return out

    def add_lesson(self, *, category: str, symptom: str, fix_rule: str, model_family: str = "", ttl_days: int = 30) -> str:
        now = dt.datetime.now(dt.timezone.utc)
        exp = (now + dt.timedelta(days=ttl_days)).isoformat(timespec="seconds")
        lid = f"les_{hashlib.sha1(f'{category}|{model_family}|{symptom.lower().strip()}'.encode('utf-8')).hexdigest()[:12]}"
        with connect_wal(self.db_path) as conn:
            conn.execute(
                """INSERT INTO lessons (lesson_id, category, model_family, symptom, fix_rule, hit_count, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                   ON CONFLICT(lesson_id) DO UPDATE SET
                    fix_rule=excluded.fix_rule, hit_count=hit_count+1, expires_at=excluded.expires_at""",
                (lid, category, model_family, symptom[:240], fix_rule[:360], now.isoformat(timespec="seconds"), exp),
            )
            conn.execute("DELETE FROM lessons WHERE expires_at < ?", (now.isoformat(timespec="seconds"),))
            conn.execute(
                "DELETE FROM lessons WHERE lesson_id NOT IN (SELECT lesson_id FROM lessons ORDER BY hit_count DESC, created_at DESC LIMIT ?)",
                (self.MAX_LESSONS,),
            )
        return lid

    def list_lessons(self, *, model_family: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        now_iso = utc_now_iso()
        with connect_wal(self.db_path) as conn:
            if model_family:
                rows = conn.execute(
                    "SELECT * FROM lessons WHERE expires_at >= ? AND (model_family=? OR model_family='') ORDER BY hit_count DESC LIMIT ?",
                    (now_iso, model_family, limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM lessons WHERE expires_at >= ? ORDER BY hit_count DESC LIMIT ?", (now_iso, limit)).fetchall()
            return [dict(r) for r in rows]

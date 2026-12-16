"""SQLite cache and daily/monthly spend & call quota ledger for agent-contact-gateway."""
from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator
import zlib

from .config import utc_now


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cache_entries (
    cache_key TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    provider TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    payload_zlib BLOB NOT NULL,
    created_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_cache_expires ON cache_entries(expires_at_utc);
CREATE INDEX IF NOT EXISTS idx_cache_ns ON cache_entries(namespace);

CREATE TABLE IF NOT EXISTS usage_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    day_utc TEXT NOT NULL,
    month_utc TEXT NOT NULL,
    provider TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    http_status INTEGER NOT NULL DEFAULT 0,
    usd_cost REAL NOT NULL DEFAULT 0.0,
    credits_used REAL NOT NULL DEFAULT 0.0,
    cache_hit INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_usage_day ON usage_ledger(day_utc, provider, endpoint);
CREATE INDEX IF NOT EXISTS idx_usage_month ON usage_ledger(month_utc, provider);
"""


def make_cache_key(namespace: str, provider: str, endpoint: str, params: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"ns": namespace, "p": provider, "e": endpoint, "params": params},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class GatewayStorage:
    """Thread/process-safe SQLite storage for response cache and cost/quota accounting."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "contact_gateway.db"
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.db_path, timeout=20.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL;")
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def _init_db(self) -> None:
        with self._connect() as con:
            con.executescript(SCHEMA_SQL)

    def cache_get(self, cache_key: str, *, now: dt.datetime | None = None) -> dict[str, Any] | None:
        ref = (now or utc_now()).isoformat()
        with self._connect() as con:
            row = con.execute(
                "SELECT payload_zlib, expires_at_utc FROM cache_entries WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            if str(row["expires_at_utc"]) <= ref:
                con.execute("DELETE FROM cache_entries WHERE cache_key = ?", (cache_key,))
                return None
            con.execute(
                "UPDATE cache_entries SET hit_count = hit_count + 1 WHERE cache_key = ?",
                (cache_key,),
            )
            raw = zlib.decompress(bytes(row["payload_zlib"])).decode("utf-8")
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"value": parsed}

    def cache_put(
        self,
        *,
        cache_key: str,
        namespace: str,
        provider: str,
        endpoint: str,
        payload: dict[str, Any],
        ttl_days: int = 30,
        now: dt.datetime | None = None,
    ) -> None:
        ref = now or utc_now()
        exp = ref + dt.timedelta(days=max(1, int(ttl_days)))
        blob = zlib.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"), level=6)
        with self._connect() as con:
            con.execute(
                """
                INSERT INTO cache_entries (cache_key, namespace, provider, endpoint, payload_zlib, created_at_utc, expires_at_utc, hit_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(cache_key) DO UPDATE SET
                    payload_zlib = excluded.payload_zlib,
                    created_at_utc = excluded.created_at_utc,
                    expires_at_utc = excluded.expires_at_utc
                """,
                (cache_key, namespace, provider, endpoint, blob, ref.isoformat(), exp.isoformat()),
            )

    def purge_cache(self, *, expired_only: bool = True, namespace: str = "", now: dt.datetime | None = None) -> int:
        ref = (now or utc_now()).isoformat()
        with self._connect() as con:
            if expired_only and namespace:
                cur = con.execute(
                    "DELETE FROM cache_entries WHERE expires_at_utc <= ? AND namespace = ?",
                    (ref, namespace),
                )
            elif expired_only:
                cur = con.execute("DELETE FROM cache_entries WHERE expires_at_utc <= ?", (ref,))
            elif namespace:
                cur = con.execute("DELETE FROM cache_entries WHERE namespace = ?", (namespace,))
            else:
                cur = con.execute("DELETE FROM cache_entries")
            return int(cur.rowcount or 0)

    def record_usage(
        self,
        *,
        provider: str,
        endpoint: str,
        target: str = "",
        status: str = "ok",
        http_status: int = 200,
        usd_cost: float = 0.0,
        credits_used: float = 0.0,
        cache_hit: bool = False,
        meta: dict[str, Any] | None = None,
        now: dt.datetime | None = None,
    ) -> None:
        ref = now or utc_now()
        with self._connect() as con:
            con.execute(
                """
                INSERT INTO usage_ledger (
                    ts_utc, day_utc, month_utc, provider, endpoint, target,
                    status, http_status, usd_cost, credits_used, cache_hit, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ref.isoformat(),
                    ref.strftime("%Y-%m-%d"),
                    ref.strftime("%Y-%m"),
                    provider,
                    endpoint,
                    str(target or "")[:200],
                    status,
                    int(http_status or 0),
                    float(usd_cost or 0.0),
                    float(credits_used or 0.0),
                    1 if cache_hit else 0,
                    json.dumps(meta or {}, ensure_ascii=False),
                ),
            )

    def get_spend_and_counts(self, *, now: dt.datetime | None = None) -> dict[str, Any]:
        ref = now or utc_now()
        day = ref.strftime("%Y-%m-%d")
        month = ref.strftime("%Y-%m")
        with self._connect() as con:
            monid_day_usd = float(
                con.execute(
                    "SELECT COALESCE(SUM(usd_cost), 0) FROM usage_ledger WHERE day_utc = ? AND provider LIKE 'monid%' AND cache_hit = 0",
                    (day,),
                ).fetchone()[0]
            )
            monid_month_usd = float(
                con.execute(
                    "SELECT COALESCE(SUM(usd_cost), 0) FROM usage_ledger WHERE month_utc = ? AND provider LIKE 'monid%' AND cache_hit = 0",
                    (month,),
                ).fetchone()[0]
            )
            monid_free_people_day = int(
                con.execute(
                    "SELECT COUNT(*) FROM usage_ledger WHERE day_utc = ? AND provider = 'monid:sft' AND endpoint = '/free/people/enrich' AND cache_hit = 0 AND status != 'blocked'",
                    (day,),
                ).fetchone()[0]
            )
            monid_free_linkedin_day = int(
                con.execute(
                    "SELECT COUNT(*) FROM usage_ledger WHERE day_utc = ? AND provider = 'monid:sft' AND endpoint IN ('/free/linkedin/search','/free/linkedin/enrich') AND cache_hit = 0 AND status != 'blocked'",
                    (day,),
                ).fetchone()[0]
            )
            monid_free_social_day = int(
                con.execute(
                    "SELECT COUNT(*) FROM usage_ledger WHERE day_utc = ? AND provider = 'monid:sft' AND endpoint NOT IN ('/free/people/enrich','/free/linkedin/search','/free/linkedin/enrich') AND cache_hit = 0 AND status != 'blocked'",
                    (day,),
                ).fetchone()[0]
            )
            hunter_month_credits = float(
                con.execute(
                    "SELECT COALESCE(SUM(credits_used), 0) FROM usage_ledger WHERE month_utc = ? AND provider = 'hunter' AND cache_hit = 0",
                    (month,),
                ).fetchone()[0]
            )
            apollo_month_credits = float(
                con.execute(
                    "SELECT COALESCE(SUM(credits_used), 0) FROM usage_ledger WHERE month_utc = ? AND provider = 'apollo' AND cache_hit = 0",
                    (month,),
                ).fetchone()[0]
            )
            cache_rows = int(con.execute("SELECT COUNT(*) FROM cache_entries").fetchone()[0])
            cache_hits = int(con.execute("SELECT COALESCE(SUM(hit_count), 0) FROM cache_entries").fetchone()[0])
        return {
            "day_utc": day,
            "month_utc": month,
            "monid_day_usd": round(monid_day_usd, 6),
            "monid_month_usd": round(monid_month_usd, 6),
            "monid_free_people_day": monid_free_people_day,
            "monid_free_linkedin_day": monid_free_linkedin_day,
            "monid_free_social_day": monid_free_social_day,
            "hunter_month_credits": round(hunter_month_credits, 2),
            "apollo_month_credits": round(apollo_month_credits, 2),
            "cache_entries": cache_rows,
            "cache_hits_total": cache_hits,
        }

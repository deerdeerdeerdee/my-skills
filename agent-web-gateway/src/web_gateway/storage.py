"""SQLite WAL storage: zero-lock startup, incremental vacuum, buffered hit accounting, negative cache, and delta overrides."""
from __future__ import annotations

import atexit
import base64
from contextlib import contextmanager
import datetime as dt
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable, Iterable
import zlib

from .config import day_key_utc, format_utc, month_key_utc, parse_utc, scrub_text, utc_now
from .extractors import is_garbled_text
from .fidelity import evaluate_search_fidelity
from .query_analyzer import analyze_query

SCHEMA_VERSION = 2
ZLIB_PREFIX = "zlib:"
PAID_PROVIDERS = {
    "keenable",
    "keenable_fetch",
    "langsearch",
    "serper",
    "jina_search",
    "bocha",
    "exa",
    "exa_similar",
    "tavily",
    "deepseek",
    "deepseek_fetch",
    "brightdata_fetch",
    "firecrawl_search",
    "firecrawl_scrape",
    "firecrawl_map",
    "firecrawl_branding",
}


def encode_payload(payload: dict[str, Any], *, compress: bool = True) -> str:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if compress and len(raw) >= 512:
        compressed = zlib.compress(raw, level=6)
        if len(compressed) + 16 < len(raw):
            return ZLIB_PREFIX + base64.b64encode(compressed).decode("ascii")
    return raw.decode("utf-8")


def decode_payload(stored: str) -> dict[str, Any]:
    if stored.startswith(ZLIB_PREFIX):
        raw = zlib.decompress(base64.b64decode(stored[len(ZLIB_PREFIX) :]))
        return json.loads(raw.decode("utf-8"))
    return json.loads(stored)


class GatewayStorage:
    """Thread/process-safe SQLite WAL backing store with zero-lock startup and buffered hit accounting."""

    def __init__(
        self,
        db_path: Path,
        *,
        now_fn: Callable[[], dt.datetime] | None = None,
        secrets_list: list[str] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self._now_fn = now_fn or utc_now
        self._secrets = secrets_list or []
        self._writes_since_prune = 0
        self._hit_lock = threading.Lock()
        # (month_utc, day_utc, caller_host, provider) -> [hits, paid_saved]
        self._pending_hits: dict[tuple[str, str, str, str], list[int]] = {}
        self._last_flush_mono = time.monotonic()
        self._init_db_zero_lock()
        atexit.register(self._atexit_flush)

    def _atexit_flush(self) -> None:
        try:
            self.flush_pending_hits()
        except Exception:
            pass

    @contextmanager
    def connect(self, *, write: bool = False) -> Any:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        last_exc: Exception | None = None
        conn: sqlite3.Connection | None = None
        for attempt in range(4):
            try:
                conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=15000")
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                last_exc = exc
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
                if "locked" in str(exc).lower() and attempt < 3:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
        if conn is None:
            raise last_exc or sqlite3.OperationalError("failed to open sqlite connection")
        try:
            yield conn
            if write and conn.in_transaction:
                conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
            raise
        finally:
            conn.close()

    def _ensure_column(self, conn: sqlite3.Connection, table: str, col: str, ddl_type: str) -> None:
        cols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl_type}")

    def _init_db_zero_lock(self) -> None:
        """Fast read-only schema check on startup; avoids write-lock storms during parallel MCP launches."""
        if self.db_path.is_file():
            try:
                with self.connect(write=False) as conn:
                    ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    if ver >= SCHEMA_VERSION:
                        return
            except sqlite3.OperationalError:
                pass
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        is_new = not self.db_path.is_file()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000")
            if is_new:
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cache_entries (
                    cache_key TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    url_or_query TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_cache_expires ON cache_entries(expires_at_utc);
                CREATE TABLE IF NOT EXISTS negative_cache (
                    cache_key TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    target TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    status_code INTEGER NOT NULL DEFAULT 0,
                    created_at_utc TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_neg_cache_expires ON negative_cache(expires_at_utc);
                CREATE TABLE IF NOT EXISTS provider_usage (
                    month_utc TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    calls_ok INTEGER NOT NULL DEFAULT 0,
                    calls_fail INTEGER NOT NULL DEFAULT 0,
                    credits_used REAL NOT NULL DEFAULT 0.0,
                    rmb_used REAL NOT NULL DEFAULT 0.0,
                    cache_hits INTEGER NOT NULL DEFAULT 0,
                    paid_calls_saved INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (month_utc, provider)
                );
                CREATE TABLE IF NOT EXISTS daily_usage (
                    day_utc TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    calls_ok INTEGER NOT NULL DEFAULT 0,
                    calls_fail INTEGER NOT NULL DEFAULT 0,
                    credits_used REAL NOT NULL DEFAULT 0.0,
                    rmb_used REAL NOT NULL DEFAULT 0.0,
                    cache_hits INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (day_utc, provider)
                );
                CREATE TABLE IF NOT EXISTS host_usage (
                    month_utc TEXT NOT NULL,
                    caller_host TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    calls_ok INTEGER NOT NULL DEFAULT 0,
                    calls_fail INTEGER NOT NULL DEFAULT 0,
                    credits_used REAL NOT NULL DEFAULT 0.0,
                    rmb_used REAL NOT NULL DEFAULT 0.0,
                    cache_hits INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (month_utc, caller_host, provider)
                );
                CREATE TABLE IF NOT EXISTS provider_health (
                    provider TEXT PRIMARY KEY,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    cooldown_until_utc TEXT NOT NULL DEFAULT '',
                    exhausted_until_utc TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS quota_overrides (
                    month_utc TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    remaining_override REAL NOT NULL,
                    baseline_used REAL NOT NULL DEFAULT 0.0,
                    updated_at_utc TEXT NOT NULL,
                    PRIMARY KEY (month_utc, provider)
                );
                """
            )
            self._ensure_column(conn, "provider_usage", "paid_calls_saved", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "provider_health", "exhausted_until_utc", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "quota_overrides", "baseline_used", "REAL NOT NULL DEFAULT 0.0")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            if conn.in_transaction:
                conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
            raise
        finally:
            conn.close()

    @staticmethod
    def make_cache_key(kind: str, canonical_payload: dict[str, Any]) -> str:
        raw = json.dumps({"kind": kind, **canonical_payload}, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def cache_get(self, cache_key: str) -> tuple[dict[str, Any], str] | None:
        now_dt = self._now_fn()
        with self.connect(write=False) as conn:
            row = conn.execute(
                "SELECT provider, payload_json, expires_at_utc FROM cache_entries WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            exp = parse_utc(row["expires_at_utc"])
            if exp is None or exp <= now_dt:
                return None
            try:
                payload = decode_payload(str(row["payload_json"]))
            except Exception:
                return None
            if not isinstance(payload, dict):
                return None
            full_md = str(payload.get("full_markdown") or "")
            if full_md and is_garbled_text(full_md):
                return None
            return payload, str(row["provider"])

    def cache_put(
        self,
        cache_key: str,
        kind: str,
        url_or_query: str,
        provider: str,
        payload: dict[str, Any],
        ttl_days: int,
        *,
        max_cache_chars: int = 250000,
    ) -> None:
        now_dt = self._now_fn()
        exp_dt = now_dt + dt.timedelta(days=max(1, int(ttl_days)))
        to_store = dict(payload)
        if "full_markdown" in to_store and isinstance(to_store["full_markdown"], str):
            if len(to_store["full_markdown"]) > max_cache_chars:
                to_store["full_markdown"] = to_store["full_markdown"][:max_cache_chars]
        encoded = encode_payload(to_store, compress=True)
        self._writes_since_prune += 1
        with self.connect(write=True) as conn:
            conn.execute(
                """
                INSERT INTO cache_entries(cache_key, kind, url_or_query, provider, payload_json, created_at_utc, expires_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    provider = excluded.provider,
                    payload_json = excluded.payload_json,
                    created_at_utc = excluded.created_at_utc,
                    expires_at_utc = excluded.expires_at_utc
                """,
                (
                    cache_key,
                    kind,
                    url_or_query[:500],
                    provider,
                    encoded,
                    format_utc(now_dt),
                    format_utc(exp_dt),
                ),
            )
            if self._writes_since_prune >= 25:
                self._writes_since_prune = 0
                now_s = format_utc(now_dt)
                conn.execute("DELETE FROM cache_entries WHERE expires_at_utc <= ?", (now_s,))
                conn.execute("DELETE FROM negative_cache WHERE expires_at_utc <= ?", (now_s,))
                try:
                    conn.execute("PRAGMA incremental_vacuum(200)")
                except sqlite3.OperationalError:
                    pass

    def negative_cache_get(self, cache_key: str) -> dict[str, Any] | None:
        now_dt = self._now_fn()
        with self.connect(write=False) as conn:
            row = conn.execute(
                "SELECT kind, target, reason, status_code, created_at_utc, expires_at_utc FROM negative_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            exp = parse_utc(row["expires_at_utc"])
            if exp is None or exp <= now_dt:
                return None
            return {
                "kind": str(row["kind"]),
                "target": str(row["target"]),
                "reason": str(row["reason"]),
                "status_code": int(row["status_code"]),
                "created_at_utc": str(row["created_at_utc"]),
                "expires_at_utc": str(row["expires_at_utc"]),
            }

    def negative_cache_put(
        self,
        cache_key: str,
        *,
        kind: str,
        target: str,
        reason: str,
        status_code: int,
        ttl_hours: float,
    ) -> None:
        if ttl_hours <= 0:
            return
        now_dt = self._now_fn()
        exp_dt = now_dt + dt.timedelta(hours=float(ttl_hours))
        with self.connect(write=True) as conn:
            conn.execute(
                """
                INSERT INTO negative_cache(cache_key, kind, target, reason, status_code, created_at_utc, expires_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    reason = excluded.reason,
                    status_code = excluded.status_code,
                    created_at_utc = excluded.created_at_utc,
                    expires_at_utc = excluded.expires_at_utc
                """,
                (
                    cache_key,
                    kind,
                    target[:500],
                    reason[:160],
                    int(status_code or 0),
                    format_utc(now_dt),
                    format_utc(exp_dt),
                ),
            )

    def negative_cache_delete(self, cache_key: str) -> None:
        with self.connect(write=True) as conn:
            conn.execute("DELETE FROM negative_cache WHERE cache_key = ?", (cache_key,))

    def flush_pending_hits(self) -> None:
        with self._hit_lock:
            if not self._pending_hits:
                return
            batch = dict(self._pending_hits)
            self._pending_hits.clear()
            self._last_flush_mono = time.monotonic()
        with self.connect(write=True) as conn:
            for (m_key, d_key, caller_host, provider), (hits, paid_saved) in batch.items():
                conn.execute(
                    """
                    INSERT INTO provider_usage(month_utc, provider, calls_ok, calls_fail, credits_used, rmb_used, cache_hits, paid_calls_saved)
                    VALUES (?, ?, 0, 0, 0.0, 0.0, ?, ?)
                    ON CONFLICT(month_utc, provider) DO UPDATE SET
                        cache_hits = provider_usage.cache_hits + excluded.cache_hits,
                        paid_calls_saved = provider_usage.paid_calls_saved + excluded.paid_calls_saved
                    """,
                    (m_key, provider, hits, paid_saved),
                )
                conn.execute(
                    """
                    INSERT INTO daily_usage(day_utc, provider, calls_ok, calls_fail, credits_used, rmb_used, cache_hits)
                    VALUES (?, ?, 0, 0, 0.0, 0.0, ?)
                    ON CONFLICT(day_utc, provider) DO UPDATE SET
                        cache_hits = daily_usage.cache_hits + excluded.cache_hits
                    """,
                    (d_key, provider, hits),
                )
                conn.execute(
                    """
                    INSERT INTO host_usage(month_utc, caller_host, provider, calls_ok, calls_fail, credits_used, rmb_used, cache_hits)
                    VALUES (?, ?, ?, 0, 0, 0.0, 0.0, ?)
                    ON CONFLICT(month_utc, caller_host, provider) DO UPDATE SET
                        cache_hits = host_usage.cache_hits + excluded.cache_hits
                    """,
                    (m_key, caller_host, provider, hits),
                )

    def record_usage(
        self,
        provider: str,
        *,
        ok: bool = False,
        fail: bool = False,
        credits: float = 0.0,
        rmb: float = 0.0,
        cache_hit: bool = False,
        caller_host: str = "cli",
    ) -> None:
        now_dt = self._now_fn()
        m_key = month_key_utc(now_dt)
        d_key = day_key_utc(now_dt)
        host = caller_host or "cli"
        paid_saved = 1 if (cache_hit and provider in PAID_PROVIDERS) else 0

        # Buffer pure cache-hit increments to eliminate write-lock contention on concurrent cache reads
        if cache_hit and (not ok) and (not fail) and credits == 0.0 and rmb == 0.0:
            should_flush = False
            with self._hit_lock:
                k = (m_key, d_key, host, provider)
                slot = self._pending_hits.setdefault(k, [0, 0])
                slot[0] += 1
                slot[1] += paid_saved
                if (time.monotonic() - self._last_flush_mono) >= 5.0 or sum(v[0] for v in self._pending_hits.values()) >= 20:
                    should_flush = True
            if should_flush:
                self.flush_pending_hits()
            return

        self.flush_pending_hits()
        with self.connect(write=True) as conn:
            conn.execute(
                """
                INSERT INTO provider_usage(month_utc, provider, calls_ok, calls_fail, credits_used, rmb_used, cache_hits, paid_calls_saved)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(month_utc, provider) DO UPDATE SET
                    calls_ok = provider_usage.calls_ok + excluded.calls_ok,
                    calls_fail = provider_usage.calls_fail + excluded.calls_fail,
                    credits_used = ROUND(provider_usage.credits_used + excluded.credits_used, 6),
                    rmb_used = ROUND(provider_usage.rmb_used + excluded.rmb_used, 6),
                    cache_hits = provider_usage.cache_hits + excluded.cache_hits,
                    paid_calls_saved = provider_usage.paid_calls_saved + excluded.paid_calls_saved
                """,
                (m_key, provider, 1 if ok else 0, 1 if fail else 0, float(credits), float(rmb), 1 if cache_hit else 0, paid_saved),
            )
            conn.execute(
                """
                INSERT INTO daily_usage(day_utc, provider, calls_ok, calls_fail, credits_used, rmb_used, cache_hits)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(day_utc, provider) DO UPDATE SET
                    calls_ok = daily_usage.calls_ok + excluded.calls_ok,
                    calls_fail = daily_usage.calls_fail + excluded.calls_fail,
                    credits_used = ROUND(daily_usage.credits_used + excluded.credits_used, 6),
                    rmb_used = ROUND(daily_usage.rmb_used + excluded.rmb_used, 6),
                    cache_hits = daily_usage.cache_hits + excluded.cache_hits
                """,
                (d_key, provider, 1 if ok else 0, 1 if fail else 0, float(credits), float(rmb), 1 if cache_hit else 0),
            )
            conn.execute(
                """
                INSERT INTO host_usage(month_utc, caller_host, provider, calls_ok, calls_fail, credits_used, rmb_used, cache_hits)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(month_utc, caller_host, provider) DO UPDATE SET
                    calls_ok = host_usage.calls_ok + excluded.calls_ok,
                    calls_fail = host_usage.calls_fail + excluded.calls_fail,
                    credits_used = ROUND(host_usage.credits_used + excluded.credits_used, 6),
                    rmb_used = ROUND(host_usage.rmb_used + excluded.rmb_used, 6),
                    cache_hits = host_usage.cache_hits + excluded.cache_hits
                """,
                (m_key, host, provider, 1 if ok else 0, 1 if fail else 0, float(credits), float(rmb), 1 if cache_hit else 0),
            )

    def get_health_block(self, provider: str) -> tuple[str | None, str]:
        """Return (block_reason, until_utc) if provider is exhausted or in short-term cooldown."""
        now_dt = self._now_fn()
        with self.connect(write=False) as conn:
            row = conn.execute(
                "SELECT consecutive_failures, cooldown_until_utc, exhausted_until_utc FROM provider_health WHERE provider = ?",
                (provider,),
            ).fetchone()
            if not row:
                return None, ""
            exh = parse_utc(row["exhausted_until_utc"])
            if exh and exh > now_dt:
                if exh.year >= 9000:
                    return "onetime_drained", str(row["exhausted_until_utc"])
                return "quota_exhausted_until_reset", str(row["exhausted_until_utc"])
            cd = parse_utc(row["cooldown_until_utc"])
            if cd and cd > now_dt:
                return "circuit_breaker", str(row["cooldown_until_utc"])
            return None, ""

    def record_health(
        self,
        provider: str,
        *,
        ok: bool,
        error: str = "",
        failure_threshold: int = 3,
        cooldown_seconds: int = 600,
        exhausted_until_utc: str = "",
    ) -> None:
        now_dt = self._now_fn()
        with self.connect(write=True) as conn:
            if ok:
                conn.execute(
                    """
                    INSERT INTO provider_health(provider, consecutive_failures, last_error, cooldown_until_utc, exhausted_until_utc)
                    VALUES (?, 0, '', '', '')
                    ON CONFLICT(provider) DO UPDATE SET
                        consecutive_failures = 0,
                        last_error = '',
                        cooldown_until_utc = '',
                        exhausted_until_utc = ''
                    """,
                    (provider,),
                )
                return

            scrubbed = scrub_text(error, self._secrets)[:400]
            if exhausted_until_utc:
                conn.execute(
                    """
                    INSERT INTO provider_health(provider, consecutive_failures, last_error, cooldown_until_utc, exhausted_until_utc)
                    VALUES (?, 0, ?, '', ?)
                    ON CONFLICT(provider) DO UPDATE SET
                        last_error = excluded.last_error,
                        exhausted_until_utc = excluded.exhausted_until_utc
                    """,
                    (provider, scrubbed, exhausted_until_utc),
                )
                return

            row = conn.execute(
                "SELECT consecutive_failures, exhausted_until_utc FROM provider_health WHERE provider = ?",
                (provider,),
            ).fetchone()
            prev = int(row["consecutive_failures"]) if row else 0
            exh_existing = str(row["exhausted_until_utc"]) if row else ""
            nxt = prev + 1
            until_str = format_utc(now_dt + dt.timedelta(seconds=cooldown_seconds)) if nxt >= failure_threshold else ""
            conn.execute(
                """
                INSERT INTO provider_health(provider, consecutive_failures, last_error, cooldown_until_utc, exhausted_until_utc)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(provider) DO UPDATE SET
                    consecutive_failures = excluded.consecutive_failures,
                    last_error = excluded.last_error,
                    cooldown_until_utc = excluded.cooldown_until_utc
                """,
                (provider, nxt, scrubbed, until_str, exh_existing),
            )

    def clear_health(self, provider: str) -> None:
        clean = provider.strip().lower()
        with self.connect(write=True) as conn:
            conn.execute("DELETE FROM provider_health WHERE provider = ? OR provider LIKE ?", (clean, f"{clean}_%"))

    def monthly_usage_map(self, month_utc: str | None = None) -> dict[str, dict[str, Any]]:
        self.flush_pending_hits()
        target_m = month_utc or month_key_utc(self._now_fn())
        with self.connect(write=False) as conn:
            rows = conn.execute(
                "SELECT provider, calls_ok, calls_fail, credits_used, rmb_used, cache_hits, paid_calls_saved FROM provider_usage WHERE month_utc = ?",
                (target_m,),
            ).fetchall()
            return {
                str(r["provider"]): {
                    "calls_ok": int(r["calls_ok"]),
                    "calls_fail": int(r["calls_fail"]),
                    "credits_used": float(r["credits_used"]),
                    "rmb_used": float(r["rmb_used"]),
                    "cache_hits": int(r["cache_hits"]),
                    "paid_calls_saved": int(r["paid_calls_saved"]),
                }
                for r in rows
            }

    def daily_usage_map(self, day_utc: str | None = None) -> dict[str, dict[str, Any]]:
        self.flush_pending_hits()
        target_d = day_utc or day_key_utc(self._now_fn())
        with self.connect(write=False) as conn:
            rows = conn.execute(
                "SELECT provider, calls_ok, calls_fail, credits_used, rmb_used, cache_hits FROM daily_usage WHERE day_utc = ?",
                (target_d,),
            ).fetchall()
            return {
                str(r["provider"]): {
                    "calls_ok": int(r["calls_ok"]),
                    "calls_fail": int(r["calls_fail"]),
                    "credits_used": float(r["credits_used"]),
                    "rmb_used": float(r["rmb_used"]),
                    "cache_hits": int(r["cache_hits"]),
                }
                for r in rows
            }

    def lifetime_usage_map(self) -> dict[str, dict[str, Any]]:
        self.flush_pending_hits()
        with self.connect(write=False) as conn:
            rows = conn.execute(
                "SELECT provider, SUM(calls_ok) AS ok_cnt, SUM(calls_fail) AS fail_cnt, "
                "ROUND(SUM(credits_used), 6) AS credits, ROUND(SUM(rmb_used), 6) AS rmb, SUM(cache_hits) AS hits "
                "FROM provider_usage GROUP BY provider"
            ).fetchall()
            return {
                str(r["provider"]): {
                    "calls_ok": int(r["ok_cnt"] or 0),
                    "calls_fail": int(r["fail_cnt"] or 0),
                    "credits_used": float(r["credits"] or 0.0),
                    "rmb_used": float(r["rmb"] or 0.0),
                    "cache_hits": int(r["hits"] or 0),
                }
                for r in rows
            }

    def host_usage_map(self, month_utc: str | None = None) -> dict[str, dict[str, Any]]:
        self.flush_pending_hits()
        target_m = month_utc or month_key_utc(self._now_fn())
        with self.connect(write=False) as conn:
            rows = conn.execute(
                "SELECT caller_host, SUM(calls_ok) AS ok_cnt, SUM(calls_fail) AS fail_cnt, "
                "ROUND(SUM(credits_used), 4) AS credits, ROUND(SUM(rmb_used), 4) AS rmb, SUM(cache_hits) AS hits "
                "FROM host_usage WHERE month_utc = ? GROUP BY caller_host",
                (target_m,),
            ).fetchall()
            return {
                str(r["caller_host"]): {
                    "calls_ok": int(r["ok_cnt"] or 0),
                    "calls_fail": int(r["fail_cnt"] or 0),
                    "credits_used": float(r["credits"] or 0.0),
                    "rmb_used": float(r["rmb"] or 0.0),
                    "cache_hits": int(r["hits"] or 0),
                }
                for r in rows
            }

    def set_quota_override(
        self,
        provider: str,
        remaining: float,
        *,
        month_utc: str | None = None,
        baseline_used: float | None = None,
        family_members: Iterable[str] | None = None,
        unit: str = "credits",
    ) -> None:
        """Record a delta-safe remaining calibration so subsequent calls still deduct accurately."""
        m_key = month_utc or month_key_utc(self._now_fn())
        fam = provider.strip().lower()
        now_str = format_utc(self._now_fn())

        if baseline_used is None:
            usage = self.monthly_usage_map(m_key)
            metric_key = "rmb_used" if unit == "rmb" else "credits_used"
            if family_members:
                members = tuple(family_members)
            else:
                members = tuple(k for k in usage if k == fam or k.startswith(f"{fam}_")) or (fam,)
            baseline_val = round(sum(float((usage.get(m) or {}).get(metric_key, 0.0)) for m in members), 6)
        else:
            baseline_val = float(baseline_used)

        with self.connect(write=True) as conn:
            conn.execute(
                """
                INSERT INTO quota_overrides(month_utc, provider, remaining_override, baseline_used, updated_at_utc)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(month_utc, provider) DO UPDATE SET
                    remaining_override = excluded.remaining_override,
                    baseline_used = excluded.baseline_used,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (m_key, fam, float(remaining), baseline_val, now_str),
            )
            if float(remaining) > 0:
                conn.execute(
                    "UPDATE provider_health SET exhausted_until_utc = '' WHERE provider = ? OR provider LIKE ?",
                    (fam, f"{fam}_%"),
                )

    def get_quota_overrides(self, month_utc: str | None = None) -> dict[str, dict[str, float]]:
        m_key = month_utc or month_key_utc(self._now_fn())
        with self.connect(write=False) as conn:
            rows = conn.execute(
                "SELECT provider, remaining_override, baseline_used FROM quota_overrides WHERE month_utc = ?",
                (m_key,),
            ).fetchall()
            return {
                str(r["provider"]): {
                    "remaining": float(r["remaining_override"]),
                    "baseline_used": float(r["baseline_used"] or 0.0),
                }
                for r in rows
            }

    def health_snapshot(self) -> tuple[dict[str, dict[str, Any]], int, int]:
        now_dt = self._now_fn()
        breakers: dict[str, dict[str, Any]] = {}
        with self.connect(write=False) as conn:
            for r in conn.execute(
                "SELECT provider, consecutive_failures, last_error, cooldown_until_utc, exhausted_until_utc FROM provider_health"
            ).fetchall():
                until = parse_utc(r["cooldown_until_utc"])
                exh = parse_utc(r["exhausted_until_utc"])
                breakers[str(r["provider"])] = {
                    "consecutive_failures": int(r["consecutive_failures"]),
                    "last_error": str(r["last_error"]),
                    "cooldown_until_utc": str(r["cooldown_until_utc"]),
                    "exhausted_until_utc": str(r["exhausted_until_utc"]),
                    "active": bool(until and until > now_dt),
                    "exhausted": bool(exh and exh > now_dt),
                }
            cache_count = int(conn.execute("SELECT COUNT(*) FROM cache_entries").fetchone()[0])
        db_bytes = self.db_path.stat().st_size if self.db_path.is_file() else 0
        return breakers, cache_count, db_bytes

    def purge_cache(self, *, mode: str = "expired", vacuum: bool = True, max_raw_bytes: int = 500000) -> dict[str, Any]:
        """Purge expired, corrupt (garbled PDF, broken URLs, site: violations, oversized), or all cache entries."""
        self.flush_pending_hits()
        now_str = format_utc(self._now_fn())
        before_bytes = self.db_path.stat().st_size if self.db_path.is_file() else 0
        deleted = 0
        neg_deleted = 0
        corrupt_keys: list[str] = []

        if mode == "all":
            with self.connect(write=True) as conn:
                deleted = conn.execute("DELETE FROM cache_entries").rowcount
                neg_deleted = conn.execute("DELETE FROM negative_cache").rowcount
        elif mode == "corrupt":
            with self.connect(write=False) as conn:
                rows = conn.execute(
                    "SELECT cache_key, kind, url_or_query, provider, payload_json, expires_at_utc FROM cache_entries"
                ).fetchall()
            for r in rows:
                key = str(r["cache_key"])
                kind = str(r["kind"] or "")
                prov = str(r["provider"] or "")
                raw_stored = str(r["payload_json"] or "")
                if str(r["expires_at_utc"] or "") <= now_str:
                    corrupt_keys.append(key)
                    continue
                if not raw_stored.startswith(ZLIB_PREFIX) and len(raw_stored) > max_raw_bytes:
                    corrupt_keys.append(key)
                    continue
                try:
                    payload = decode_payload(raw_stored)
                except Exception:
                    corrupt_keys.append(key)
                    continue
                if not isinstance(payload, dict):
                    corrupt_keys.append(key)
                    continue
                full_md = str(payload.get("full_markdown") or "")
                if full_md and is_garbled_text(full_md):
                    corrupt_keys.append(key)
                    continue
                if kind == "search":
                    q_txt = str(payload.get("query") or r["url_or_query"] or "")
                    items = payload.get("items") or []
                    if prov == "searxng":
                        # Purge poisoned legacy SearXNG entries (broken Google redirect URLs or bad bing decoys)
                        feats = analyze_query(q_txt)
                        ok_fid, cleaned, _ = evaluate_search_fidelity(items, feats)
                        if (not ok_fid) or (len(cleaned) < len(items)):
                            corrupt_keys.append(key)
                            continue
                    else:
                        feats = analyze_query(q_txt)
                        ok_fid, _, _ = evaluate_search_fidelity(items, feats)
                        if not ok_fid:
                            corrupt_keys.append(key)
                            continue
            if corrupt_keys:
                with self.connect(write=True) as conn:
                    for i in range(0, len(corrupt_keys), 200):
                        batch = corrupt_keys[i : i + 200]
                        placeholders = ",".join("?" for _ in batch)
                        deleted += conn.execute(f"DELETE FROM cache_entries WHERE cache_key IN ({placeholders})", batch).rowcount
                    neg_deleted = conn.execute("DELETE FROM negative_cache WHERE expires_at_utc <= ?", (now_str,)).rowcount
        else:
            with self.connect(write=True) as conn:
                deleted = conn.execute("DELETE FROM cache_entries WHERE expires_at_utc <= ?", (now_str,)).rowcount
                neg_deleted = conn.execute("DELETE FROM negative_cache WHERE expires_at_utc <= ?", (now_str,)).rowcount

        if vacuum and self.db_path.is_file():
            conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
            try:
                conn.execute("PRAGMA busy_timeout=15000")
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.execute("VACUUM")
            finally:
                conn.close()

        after_bytes = self.db_path.stat().st_size if self.db_path.is_file() else 0
        return {
            "ok": True,
            "mode": mode,
            "deleted": deleted,
            "negative_deleted": neg_deleted,
            "size_before_bytes": before_bytes,
            "size_after_bytes": after_bytes,
        }

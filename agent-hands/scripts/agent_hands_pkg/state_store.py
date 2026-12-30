"""SQLite WAL state kernel for Agent Hands v2.1 (6 core tables + notification bus ledger)."""
from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Iterator
import uuid

from . import (
    ACCOUNT_HEALTH_STATES,
    ACTION_STATES,
    CUTOVER_STATES,
    EFFECTS,
    IDENTITY_CONFIDENCE_LEVELS,
    RESOURCE_KINDS,
    RESOURCE_OWNERSHIP,
    RESOURCE_STATES,
    SURFACE_STATES,
    normalize_surface_key,
)
from .config import state_db_path
from .win_health import parse_iso_utc, post_close_and_verify_window, to_iso_utc, utc_now

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS account_bindings (
    account_key            TEXT PRIMARY KEY,
    provider               TEXT NOT NULL,
    container_ref          TEXT NOT NULL DEFAULT '',
    driver                 TEXT NOT NULL DEFAULT '',
    surface_key            TEXT NOT NULL DEFAULT '',
    expected_identity_hint TEXT NOT NULL DEFAULT '',
    verified_identity      TEXT NOT NULL DEFAULT '',
    identity_confidence    TEXT NOT NULL DEFAULT 'unverified',
    verified_at_utc        TEXT NOT NULL DEFAULT '',
    cutover_state          TEXT NOT NULL DEFAULT 'active',
    health_state           TEXT NOT NULL DEFAULT 'healthy',
    allowed_domains_json   TEXT NOT NULL DEFAULT '[]',
    allow_unattended_write INTEGER NOT NULL DEFAULT 0,
    previous_binding_json  TEXT NOT NULL DEFAULT '{}',
    updated_at_utc         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS surface_leases (
    surface_key              TEXT PRIMARY KEY,
    lease_id                 TEXT NOT NULL DEFAULT '',
    generation               INTEGER NOT NULL DEFAULT 0,
    surface_state            TEXT NOT NULL DEFAULT 'ready',
    project_id               TEXT NOT NULL DEFAULT '',
    holder_host              TEXT NOT NULL DEFAULT '',
    owner_pid                INTEGER NOT NULL DEFAULT 0,
    owner_create_time_100ns  INTEGER NOT NULL DEFAULT 0,
    job_object_name          TEXT NOT NULL DEFAULT '',
    driver_session_name      TEXT NOT NULL DEFAULT '',
    worker_pids_json         TEXT NOT NULL DEFAULT '[]',
    acquired_at_utc          TEXT NOT NULL DEFAULT '',
    heartbeat_at_utc         TEXT NOT NULL DEFAULT '',
    expires_at_utc           TEXT NOT NULL DEFAULT '',
    quarantine_reason        TEXT NOT NULL DEFAULT '',
    handoff_meta_json        TEXT NOT NULL DEFAULT '{}',
    updated_at_utc           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lease_tickets (
    ticket_id      TEXT PRIMARY KEY,
    lease_id       TEXT NOT NULL,
    surface_key    TEXT NOT NULL,
    generation     INTEGER NOT NULL,
    allowed_effect TEXT NOT NULL,
    is_root        INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'active',
    created_at_utc TEXT NOT NULL,
    closed_at_utc  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_lease_tickets_surface
    ON lease_tickets (surface_key, lease_id, generation, status);

CREATE TABLE IF NOT EXISTS channel_cooldowns (
    account_key         TEXT PRIMARY KEY,
    last_write_at_utc   TEXT NOT NULL,
    next_allowed_at_utc TEXT NOT NULL,
    last_action_id      TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS managed_resources (
    resource_id       TEXT PRIMARY KEY,
    resource_kind     TEXT NOT NULL,
    provider          TEXT NOT NULL DEFAULT '',
    pid               INTEGER NOT NULL DEFAULT 0,
    proc_create_100ns INTEGER NOT NULL DEFAULT 0,
    hwnd              INTEGER NOT NULL DEFAULT 0,
    workspace_id      TEXT NOT NULL DEFAULT '',
    tab_ref           TEXT NOT NULL DEFAULT '',
    lease_id          TEXT NOT NULL DEFAULT '',
    generation        INTEGER NOT NULL DEFAULT 0,
    ownership         TEXT NOT NULL DEFAULT 'hands_ephemeral',
    state             TEXT NOT NULL DEFAULT 'open',
    created_at_utc    TEXT NOT NULL,
    updated_at_utc    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_managed_resources_hwnd
    ON managed_resources (hwnd, state);
CREATE INDEX IF NOT EXISTS idx_managed_resources_lease
    ON managed_resources (lease_id, generation, ownership, state);

CREATE TABLE IF NOT EXISTS action_journal (
    action_id             TEXT PRIMARY KEY,
    idempotency_key       TEXT NOT NULL UNIQUE,
    project_id            TEXT NOT NULL,
    account_key           TEXT NOT NULL,
    target_ref            TEXT NOT NULL,
    content_sha256        TEXT NOT NULL,
    agov_receipt_id       TEXT NOT NULL DEFAULT '',
    lease_generation      INTEGER NOT NULL DEFAULT 0,
    state                 TEXT NOT NULL,
    pre_evidence_ref      TEXT NOT NULL DEFAULT '',
    post_evidence_ref     TEXT NOT NULL DEFAULT '',
    reconcile_evidence_ref TEXT NOT NULL DEFAULT '',
    error_code            TEXT NOT NULL DEFAULT '',
    meta_json             TEXT NOT NULL DEFAULT '{}',
    created_at_utc        TEXT NOT NULL,
    updated_at_utc        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_action_journal_account_state
    ON action_journal (account_key, state);

CREATE TABLE IF NOT EXISTS events_log (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id       TEXT NOT NULL UNIQUE,
    event_key      TEXT NOT NULL UNIQUE,
    channel        TEXT NOT NULL,
    source_kind    TEXT NOT NULL,
    handler        TEXT NOT NULL,
    origin         TEXT NOT NULL,
    title          TEXT NOT NULL DEFAULT '',
    body           TEXT NOT NULL DEFAULT '',
    arrival_ft     INTEGER NOT NULL DEFAULT 0,
    arrival_utc    TEXT NOT NULL,
    ingested_utc   TEXT NOT NULL,
    payload_json   TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_log_arrival
    ON events_log (arrival_ft, seq);

CREATE TABLE IF NOT EXISTS event_consumers (
    consumer_id         TEXT PRIMARY KEY,
    last_acked_seq      INTEGER NOT NULL DEFAULT 0,
    last_poll_utc       TEXT NOT NULL DEFAULT '',
    last_boot_epoch     INTEGER NOT NULL DEFAULT 0,
    last_ack_utc        TEXT NOT NULL DEFAULT '',
    pending_gap_flag    INTEGER NOT NULL DEFAULT 0,
    pending_gap_reasons TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS event_consumer_acks (
    consumer_id  TEXT NOT NULL,
    event_id     TEXT NOT NULL,
    acked_at_utc TEXT NOT NULL,
    PRIMARY KEY (consumer_id, event_id)
);

CREATE TABLE IF NOT EXISTS bus_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

BLOCKING_ACTION_STATES = frozenset({"dispatching", "unknown", "reconciling", "unresolved"})


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


class HandsStateStore:
    """Daemonless SQLite WAL kernel managing surfaces, tickets, cooldowns, resources, actions, and events."""

    def __init__(self, home_dir: Path | None = None, *, db_path: Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else state_db_path(home_dir)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA_SQL)
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        finally:
            conn.close()

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 1. Account Bindings & 4-Step Account-Scoped Cutover
    # ------------------------------------------------------------------

    def upsert_account_binding(
        self,
        account_key: str,
        *,
        provider: str,
        container_ref: str = "",
        driver: str = "",
        surface_key: str = "",
        expected_identity_hint: str = "",
        verified_identity: str = "",
        identity_confidence: str = "unverified",
        cutover_state: str = "active",
        health_state: str = "healthy",
        allowed_domains: list[str] | None = None,
        allow_unattended_write: bool = False,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        if identity_confidence not in IDENTITY_CONFIDENCE_LEVELS:
            raise ValueError(f"Invalid identity_confidence: {identity_confidence!r}")
        if cutover_state not in CUTOVER_STATES:
            raise ValueError(f"Invalid cutover_state: {cutover_state!r}")
        if health_state not in ACCOUNT_HEALTH_STATES:
            raise ValueError(f"Invalid health_state: {health_state!r}")
        ts = to_iso_utc(now_utc)
        verified_at = ts if identity_confidence == "verified" and verified_identity else ""
        doms_json = json.dumps([str(d).strip().lower() for d in (allowed_domains or []) if str(d).strip()], ensure_ascii=False)
        eff_surface = normalize_surface_key(surface_key or f"surface:{provider}:{container_ref or 'default'}")
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO account_bindings (
                    account_key, provider, container_ref, driver, surface_key,
                    expected_identity_hint, verified_identity, identity_confidence, verified_at_utc,
                    cutover_state, health_state, allowed_domains_json, allow_unattended_write, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_key) DO UPDATE SET
                    provider=excluded.provider,
                    container_ref=excluded.container_ref,
                    driver=excluded.driver,
                    surface_key=excluded.surface_key,
                    expected_identity_hint=excluded.expected_identity_hint,
                    verified_identity=excluded.verified_identity,
                    identity_confidence=excluded.identity_confidence,
                    verified_at_utc=CASE WHEN excluded.verified_at_utc != '' THEN excluded.verified_at_utc ELSE account_bindings.verified_at_utc END,
                    cutover_state=excluded.cutover_state,
                    health_state=excluded.health_state,
                    allowed_domains_json=excluded.allowed_domains_json,
                    allow_unattended_write=excluded.allow_unattended_write,
                    updated_at_utc=excluded.updated_at_utc
                """,
                (
                    account_key,
                    provider,
                    container_ref,
                    driver,
                    eff_surface,
                    expected_identity_hint,
                    verified_identity,
                    identity_confidence,
                    verified_at,
                    cutover_state,
                    health_state,
                    doms_json,
                    1 if allow_unattended_write else 0,
                    ts,
                ),
            )
            row = conn.execute("SELECT * FROM account_bindings WHERE account_key = ?", (account_key,)).fetchone()
        return self._decode_binding(row)  # type: ignore[arg-type]

    @staticmethod
    def _decode_binding(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["allowed_domains"] = json.loads(d.pop("allowed_domains_json") or "[]")
        d["previous_binding"] = json.loads(d.pop("previous_binding_json") or "{}")
        d["allow_unattended_write"] = bool(d.get("allow_unattended_write"))
        return d

    def get_account_binding(self, account_key: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM account_bindings WHERE account_key = ?", (account_key,)).fetchone()
        return self._decode_binding(row) if row is not None else None

    def list_account_bindings(self) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute("SELECT * FROM account_bindings ORDER BY account_key ASC").fetchall()
        return [self._decode_binding(r) for r in rows]

    def begin_account_cutover(self, account_key: str, *, now_utc: dt.datetime | None = None) -> dict[str, Any]:
        """Step 1 of Account-Scoped Cutover: freeze new writes (draining_for_switch)."""
        ts = to_iso_utc(now_utc)
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM account_bindings WHERE account_key = ?", (account_key,)).fetchone()
            if row is None:
                return {"ok": False, "error_code": "account_not_found", "account_key": account_key}
            conn.execute(
                "UPDATE account_bindings SET cutover_state = 'draining_for_switch', updated_at_utc = ? WHERE account_key = ?",
                (ts, account_key),
            )
            blocking = conn.execute(
                "SELECT action_id, idempotency_key, state FROM action_journal WHERE account_key = ? AND state IN ('dispatching','unknown','reconciling','unresolved')",
                (account_key,),
            ).fetchall()
        return {
            "ok": True,
            "account_key": account_key,
            "cutover_state": "draining_for_switch",
            "blocking_actions": [dict(r) for r in blocking],
            "drained": len(blocking) == 0,
        }

    def complete_account_cutover(
        self,
        account_key: str,
        *,
        new_provider: str,
        new_container_ref: str,
        new_driver: str,
        new_surface_key: str,
        observed_identity: str,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Steps 2-4 of Account-Scoped Cutover: assert drained + verify identity match + atomic switch."""
        ts = to_iso_utc(now_utc)
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM account_bindings WHERE account_key = ?", (account_key,)).fetchone()
            if row is None:
                return {"ok": False, "error_code": "account_not_found", "account_key": account_key}
            if row["cutover_state"] != "draining_for_switch":
                return {
                    "ok": False,
                    "error_code": "cutover_not_draining",
                    "cutover_state": row["cutover_state"],
                }
            blocking = conn.execute(
                "SELECT action_id, idempotency_key, state FROM action_journal WHERE account_key = ? AND state IN ('dispatching','unknown','reconciling','unresolved')",
                (account_key,),
            ).fetchall()
            if blocking:
                return {
                    "ok": False,
                    "error_code": "inflight_actions_not_drained",
                    "blocking_actions": [dict(r) for r in blocking],
                }
            expected = str(row["expected_identity_hint"] or "").strip().lower()
            obs = str(observed_identity or "").strip().lower()
            if not obs or (expected and expected not in obs and obs != expected):
                return {
                    "ok": False,
                    "error_code": "target_identity_mismatch",
                    "expected_identity_hint": row["expected_identity_hint"],
                    "observed_identity": observed_identity,
                }
            prev_snapshot = {
                "provider": row["provider"],
                "container_ref": row["container_ref"],
                "driver": row["driver"],
                "surface_key": row["surface_key"],
                "verified_identity": row["verified_identity"],
            }
            conn.execute(
                """
                UPDATE account_bindings
                SET provider = ?, container_ref = ?, driver = ?, surface_key = ?,
                    verified_identity = ?, identity_confidence = 'verified', verified_at_utc = ?,
                    cutover_state = 'active', previous_binding_json = ?, updated_at_utc = ?
                WHERE account_key = ?
                """,
                (
                    new_provider,
                    new_container_ref,
                    new_driver,
                    normalize_surface_key(new_surface_key),
                    observed_identity,
                    ts,
                    json.dumps(prev_snapshot, ensure_ascii=False),
                    ts,
                    account_key,
                ),
            )
            updated = conn.execute("SELECT * FROM account_bindings WHERE account_key = ?", (account_key,)).fetchone()
        return {"ok": True, "binding": self._decode_binding(updated)}  # type: ignore[arg-type]

    def rollback_account_cutover(
        self,
        account_key: str,
        *,
        observed_origin_identity: str,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Reverse cutover using the same drain + identity-verify + atomic switch invariant."""
        binding = self.get_account_binding(account_key)
        if not binding:
            return {"ok": False, "error_code": "account_not_found", "account_key": account_key}
        prev = binding.get("previous_binding") or {}
        if not prev.get("provider"):
            return {"ok": False, "error_code": "no_previous_binding", "account_key": account_key}
        if binding["cutover_state"] != "draining_for_switch":
            self.begin_account_cutover(account_key, now_utc=now_utc)
        return self.complete_account_cutover(
            account_key,
            new_provider=str(prev["provider"]),
            new_container_ref=str(prev.get("container_ref") or ""),
            new_driver=str(prev.get("driver") or ""),
            new_surface_key=str(prev.get("surface_key") or ""),
            observed_identity=observed_origin_identity,
            now_utc=now_utc,
        )

    # ------------------------------------------------------------------
    # 2. Surface Leases & Delegated Tickets
    # ------------------------------------------------------------------

    @staticmethod
    def _decode_surface(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["worker_pids"] = json.loads(d.pop("worker_pids_json") or "[]")
        d["handoff_meta"] = json.loads(d.pop("handoff_meta_json") or "{}")
        return d

    def get_surface_lease(self, surface_key: str) -> dict[str, Any] | None:
        skey = normalize_surface_key(surface_key)
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (skey,)).fetchone()
        return self._decode_surface(row) if row is not None else None

    def list_surface_leases(self) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute("SELECT * FROM surface_leases ORDER BY surface_key ASC").fetchall()
        return [self._decode_surface(r) for r in rows]

    def grant_surface_lease(
        self,
        surface_key: str,
        *,
        project_id: str,
        holder_host: str,
        owner_pid: int,
        owner_create_time_100ns: int,
        allowed_effect: str = "read",
        ttl_seconds: int = 180,
        worker_pids: list[int] | None = None,
        expected_state_in: tuple[str, ...] = ("ready", "draining_fencing"),
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Atomically increment generation, set surface active, and issue root ticket."""
        if allowed_effect not in EFFECTS:
            raise ValueError(f"Invalid allowed_effect: {allowed_effect!r}")
        surface_key = normalize_surface_key(surface_key)
        now = utc_now(now_utc)
        ts = to_iso_utc(now)
        exp = to_iso_utc(now + dt.timedelta(seconds=max(5, int(ttl_seconds))))
        pids = sorted({int(p) for p in (worker_pids or []) if int(p or 0) > 0})
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (surface_key,)).fetchone()
            if row is not None:
                if row["surface_state"] not in expected_state_in:
                    return {
                        "ok": False,
                        "error_code": f"surface_state_{row['surface_state']}",
                        "surface": self._decode_surface(row),
                    }
                next_gen = int(row["generation"]) + 1
            else:
                next_gen = 1

            lease_id = f"ls_{uuid.uuid4().hex[:12]}"
            ticket_id = f"tk_{uuid.uuid4().hex[:12]}"
            safe_surf = "".join(c if c.isalnum() else "_" for c in surface_key)[:36]
            job_name = f"Local\\AgentHands_{safe_surf}_g{next_gen}_{lease_id[-6:]}"
            driver_session = f"ahands-g{next_gen}"

            # Revoke any leftover active tickets from prior generations on this surface
            conn.execute(
                "UPDATE lease_tickets SET status = 'revoked', closed_at_utc = ? WHERE surface_key = ? AND status = 'active'",
                (ts, surface_key),
            )

            conn.execute(
                """
                INSERT INTO surface_leases (
                    surface_key, lease_id, generation, surface_state, project_id, holder_host,
                    owner_pid, owner_create_time_100ns, job_object_name, driver_session_name,
                    worker_pids_json, acquired_at_utc, heartbeat_at_utc, expires_at_utc,
                    quarantine_reason, handoff_meta_json, updated_at_utc
                ) VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '{}', ?)
                ON CONFLICT(surface_key) DO UPDATE SET
                    lease_id=excluded.lease_id,
                    generation=excluded.generation,
                    surface_state='active',
                    project_id=excluded.project_id,
                    holder_host=excluded.holder_host,
                    owner_pid=excluded.owner_pid,
                    owner_create_time_100ns=excluded.owner_create_time_100ns,
                    job_object_name=excluded.job_object_name,
                    driver_session_name=excluded.driver_session_name,
                    worker_pids_json=excluded.worker_pids_json,
                    acquired_at_utc=excluded.acquired_at_utc,
                    heartbeat_at_utc=excluded.heartbeat_at_utc,
                    expires_at_utc=excluded.expires_at_utc,
                    quarantine_reason='',
                    handoff_meta_json='{}',
                    updated_at_utc=excluded.updated_at_utc
                """,
                (
                    surface_key,
                    lease_id,
                    next_gen,
                    project_id,
                    holder_host,
                    int(owner_pid),
                    int(owner_create_time_100ns or 0),
                    job_name,
                    driver_session,
                    json.dumps(pids),
                    ts,
                    ts,
                    exp,
                    ts,
                ),
            )
            conn.execute(
                """
                INSERT INTO lease_tickets (
                    ticket_id, lease_id, surface_key, generation, allowed_effect, is_root, status, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, 1, 'active', ?)
                """,
                (ticket_id, lease_id, surface_key, next_gen, allowed_effect, ts),
            )
            surf = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (surface_key,)).fetchone()
            tkt = conn.execute("SELECT * FROM lease_tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()

        return {
            "ok": True,
            "lease": self._decode_surface(surf),  # type: ignore[arg-type]
            "ticket": dict(tkt),  # type: ignore[arg-type]
        }

    def transition_surface_draining(
        self,
        surface_key: str,
        *,
        expected_generation: int,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Atomically move an expired/dead active lease into draining_fencing and revoke its tickets."""
        surface_key = normalize_surface_key(surface_key)
        ts = to_iso_utc(now_utc)
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (surface_key,)).fetchone()
            if row is None:
                return {"ok": False, "error_code": "surface_not_found"}
            if int(row["generation"]) != int(expected_generation) or row["surface_state"] != "active":
                return {
                    "ok": False,
                    "error_code": "surface_state_changed",
                    "surface": self._decode_surface(row),
                }
            conn.execute(
                "UPDATE surface_leases SET surface_state = 'draining_fencing', updated_at_utc = ? WHERE surface_key = ?",
                (ts, surface_key),
            )
            conn.execute(
                "UPDATE lease_tickets SET status = 'revoked', closed_at_utc = ? WHERE surface_key = ? AND generation = ? AND status = 'active'",
                (ts, surface_key, int(expected_generation)),
            )
            updated = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (surface_key,)).fetchone()
        return {"ok": True, "surface": self._decode_surface(updated)}  # type: ignore[arg-type]

    def mark_surface_quarantined(
        self,
        surface_key: str,
        *,
        reason: str,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        surface_key = normalize_surface_key(surface_key)
        ts = to_iso_utc(now_utc)
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE surface_leases
                SET surface_state = 'quarantined', quarantine_reason = ?, updated_at_utc = ?
                WHERE surface_key = ?
                """,
                (reason, ts, surface_key),
            )
            conn.execute(
                "UPDATE lease_tickets SET status = 'revoked', closed_at_utc = ? WHERE surface_key = ? AND status = 'active'",
                (ts, surface_key),
            )
            row = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (surface_key,)).fetchone()
        return {"ok": True, "surface": self._decode_surface(row) if row else None}

    def mark_surface_ready(
        self,
        surface_key: str,
        *,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        surface_key = normalize_surface_key(surface_key)
        ts = to_iso_utc(now_utc)
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE surface_leases
                SET surface_state = 'ready', quarantine_reason = '', updated_at_utc = ?
                WHERE surface_key = ?
                """,
                (ts, surface_key),
            )
            conn.execute(
                "UPDATE lease_tickets SET status = 'closed', closed_at_utc = ? WHERE surface_key = ? AND status = 'active'",
                (ts, surface_key),
            )
            row = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (surface_key,)).fetchone()
        return {"ok": True, "surface": self._decode_surface(row) if row else None}

    def register_worker_pid(self, surface_key: str, generation: int, worker_pid: int) -> dict[str, Any]:
        surface_key = normalize_surface_key(surface_key)
        pid_i = int(worker_pid or 0)
        if pid_i <= 0:
            return {"ok": False, "error_code": "invalid_pid"}
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (surface_key,)).fetchone()
            if row is None or int(row["generation"]) != int(generation) or row["surface_state"] != "active":
                return {"ok": False, "error_code": "stale_generation"}
            pids = set(json.loads(row["worker_pids_json"] or "[]"))
            pids.add(pid_i)
            conn.execute(
                "UPDATE surface_leases SET worker_pids_json = ?, updated_at_utc = ? WHERE surface_key = ?",
                (json.dumps(sorted(pids)), to_iso_utc(), surface_key),
            )
        return {"ok": True, "worker_pids": sorted(pids)}

    def delegate_ticket(
        self,
        parent_ticket_id: str,
        *,
        allowed_effect: str = "read",
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Issue a child ticket bound to the parent's lease_id & generation (child release NEVER frees parent lease)."""
        if allowed_effect not in EFFECTS:
            raise ValueError(f"Invalid allowed_effect: {allowed_effect!r}")
        effect_rank = {"read": 1, "prefill": 2, "write": 3}
        ts = to_iso_utc(now_utc)
        with self.write_tx() as conn:
            parent = conn.execute("SELECT * FROM lease_tickets WHERE ticket_id = ?", (parent_ticket_id,)).fetchone()
            if parent is None or parent["status"] != "active":
                return {"ok": False, "error_code": "invalid_or_inactive_parent_ticket"}
            if effect_rank[allowed_effect] > effect_rank[parent["allowed_effect"]]:
                return {
                    "ok": False,
                    "error_code": "effect_escalation_denied",
                    "parent_allowed_effect": parent["allowed_effect"],
                    "requested_effect": allowed_effect,
                }
            surf = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (parent["surface_key"],)).fetchone()
            if (
                surf is None
                or surf["surface_state"] != "active"
                or surf["lease_id"] != parent["lease_id"]
                or int(surf["generation"]) != int(parent["generation"])
            ):
                return {"ok": False, "error_code": "stale_generation"}

            child_id = f"tk_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO lease_tickets (
                    ticket_id, lease_id, surface_key, generation, allowed_effect, is_root, status, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, 0, 'active', ?)
                """,
                (child_id, parent["lease_id"], parent["surface_key"], int(parent["generation"]), allowed_effect, ts),
            )
            child = conn.execute("SELECT * FROM lease_tickets WHERE ticket_id = ?", (child_id,)).fetchone()
        return {"ok": True, "ticket": dict(child)}  # type: ignore[arg-type]

    def get_ticket(self, ticket_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM lease_tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
        return _row_to_dict(row)

    def list_active_tickets(
        self,
        *,
        surface_key: str = "",
        lease_id: str = "",
        generation: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["status = 'active'"]
        params: list[Any] = []
        if surface_key:
            clauses.append("surface_key = ?")
            params.append(normalize_surface_key(surface_key))
        if lease_id:
            clauses.append("lease_id = ?")
            params.append(lease_id)
        if generation is not None:
            clauses.append("generation = ?")
            params.append(int(generation))
        where = " AND ".join(clauses)
        with self.read_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM lease_tickets WHERE {where} ORDER BY created_at_utc ASC",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def validate_ticket(
        self,
        ticket_id: str,
        *,
        required_effect: str = "read",
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Verify ticket is active, matches current surface lease generation, unexpired, and authorized for effect."""
        effect_rank = {"read": 1, "prefill": 2, "write": 3}
        if required_effect not in effect_rank:
            raise ValueError(f"Invalid required_effect: {required_effect!r}")
        now = utc_now(now_utc)
        with self.read_conn() as conn:
            tkt = conn.execute("SELECT * FROM lease_tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            if tkt is None:
                return {"ok": False, "error_code": "ticket_not_found"}
            if tkt["status"] != "active":
                return {"ok": False, "error_code": "ticket_not_active", "status": tkt["status"]}
            surf = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (tkt["surface_key"],)).fetchone()
            if surf is None:
                return {"ok": False, "error_code": "surface_not_found"}
            if surf["surface_state"] != "active":
                return {
                    "ok": False,
                    "error_code": f"surface_not_active:{surf['surface_state']}",
                    "surface_state": surf["surface_state"],
                }
            if surf["lease_id"] != tkt["lease_id"] or int(surf["generation"]) != int(tkt["generation"]):
                return {
                    "ok": False,
                    "error_code": "stale_generation",
                    "ticket_generation": int(tkt["generation"]),
                    "current_generation": int(surf["generation"]),
                }
            exp = parse_iso_utc(surf["expires_at_utc"])
            if exp is not None and now >= exp:
                return {"ok": False, "error_code": "lease_expired", "expires_at_utc": surf["expires_at_utc"]}
            if effect_rank[required_effect] > effect_rank[tkt["allowed_effect"]]:
                return {
                    "ok": False,
                    "error_code": "insufficient_ticket_effect",
                    "allowed_effect": tkt["allowed_effect"],
                    "required_effect": required_effect,
                }
            return {"ok": True, "ticket": dict(tkt), "surface": self._decode_surface(surf)}

    def pulse_ticket(
        self,
        ticket_id: str,
        *,
        extend_seconds: int = 180,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Renew lease heartbeat and TTL if ticket matches current active generation."""
        now = utc_now(now_utc)
        ts = to_iso_utc(now)
        new_exp = to_iso_utc(now + dt.timedelta(seconds=max(5, int(extend_seconds))))
        with self.write_tx() as conn:
            tkt = conn.execute("SELECT * FROM lease_tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            if tkt is None or tkt["status"] != "active":
                return {"ok": False, "error_code": "stale_or_inactive_ticket"}
            surf = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (tkt["surface_key"],)).fetchone()
            if (
                surf is None
                or surf["surface_state"] != "active"
                or surf["lease_id"] != tkt["lease_id"]
                or int(surf["generation"]) != int(tkt["generation"])
            ):
                return {"ok": False, "error_code": "stale_generation"}
            conn.execute(
                "UPDATE surface_leases SET heartbeat_at_utc = ?, expires_at_utc = ?, updated_at_utc = ? WHERE surface_key = ?",
                (ts, new_exp, ts, tkt["surface_key"]),
            )
            updated = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (tkt["surface_key"],)).fetchone()
        return {"ok": True, "ticket_id": ticket_id, "surface": self._decode_surface(updated)}  # type: ignore[arg-type]

    def release_ticket(
        self,
        ticket_id: str,
        *,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Close a ticket; only root ticket releases the parent surface lease (child ticket never frees parent)."""
        ts = to_iso_utc(now_utc)
        with self.write_tx() as conn:
            tkt = conn.execute("SELECT * FROM lease_tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            if tkt is None:
                return {"ok": False, "error_code": "ticket_not_found"}
            if tkt["status"] != "active":
                return {
                    "ok": True,
                    "already_closed": True,
                    "ticket_id": ticket_id,
                    "surface_released": False,
                }
            conn.execute(
                "UPDATE lease_tickets SET status = 'closed', closed_at_utc = ? WHERE ticket_id = ?",
                (ts, ticket_id),
            )
            surface_released = False
            if int(tkt["is_root"]) == 1:
                surf = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (tkt["surface_key"],)).fetchone()
                if (
                    surf is not None
                    and surf["surface_state"] == "active"
                    and surf["lease_id"] == tkt["lease_id"]
                    and int(surf["generation"]) == int(tkt["generation"])
                ):
                    conn.execute(
                        "UPDATE surface_leases SET surface_state = 'ready', updated_at_utc = ? WHERE surface_key = ?",
                        (ts, tkt["surface_key"]),
                    )
                    conn.execute(
                        "UPDATE lease_tickets SET status = 'closed', closed_at_utc = ? WHERE lease_id = ? AND status = 'active'",
                        (ts, tkt["lease_id"]),
                    )
                    surface_released = True
        return {
            "ok": True,
            "ticket_id": ticket_id,
            "is_root": bool(tkt["is_root"]),
            "surface_key": tkt["surface_key"],
            "lease_id": tkt["lease_id"],
            "generation": int(tkt["generation"]),
            "surface_released": surface_released,
        }

    def handoff_surface_to_human(
        self,
        ticket_id: str,
        *,
        account_key: str,
        page_url: str,
        hwnd: int,
        evidence_ref: str = "",
        reason: str = "human_gate",
        expires_seconds: int = 1800,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Transition active surface into handed_off_to_human and mark window keep_for_human."""
        now = utc_now(now_utc)
        ts = to_iso_utc(now)
        exp = to_iso_utc(now + dt.timedelta(seconds=max(60, int(expires_seconds))))
        meta = {
            "account_key": account_key,
            "page_url": page_url,
            "hwnd": int(hwnd),
            "evidence_ref": evidence_ref,
            "reason": reason,
            "handed_off_at_utc": ts,
            "expires_at_utc": exp,
        }
        with self.write_tx() as conn:
            tkt = conn.execute("SELECT * FROM lease_tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            if tkt is None or tkt["status"] != "active":
                return {"ok": False, "error_code": "stale_or_inactive_ticket"}
            surf = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (tkt["surface_key"],)).fetchone()
            if (
                surf is None
                or surf["surface_state"] != "active"
                or surf["lease_id"] != tkt["lease_id"]
                or int(surf["generation"]) != int(tkt["generation"])
            ):
                return {"ok": False, "error_code": "stale_generation"}
            conn.execute(
                "UPDATE surface_leases SET surface_state = 'handed_off_to_human', handoff_meta_json = ?, updated_at_utc = ? WHERE surface_key = ?",
                (json.dumps(meta, ensure_ascii=False), ts, tkt["surface_key"]),
            )
            conn.execute(
                "UPDATE lease_tickets SET status = 'revoked', closed_at_utc = ? WHERE surface_key = ? AND status = 'active'",
                (ts, tkt["surface_key"]),
            )
            if int(hwnd) > 0:
                conn.execute(
                    "UPDATE managed_resources SET ownership = 'handed_off_to_human', updated_at_utc = ? WHERE hwnd = ? AND state = 'open'",
                    (ts, int(hwnd)),
                )
            updated = conn.execute("SELECT * FROM surface_leases WHERE surface_key = ?", (tkt["surface_key"],)).fetchone()
        return {"ok": True, "surface": self._decode_surface(updated)}  # type: ignore[arg-type]

    def resume_surface_from_human(
        self,
        surface_key: str,
        *,
        observed_hwnd: int,
        observed_identity: str,
        observed_url: str,
        project_id: str,
        holder_host: str,
        owner_pid: int,
        owner_create_time_100ns: int,
        allowed_effect: str = "write",
        ttl_seconds: int = 180,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Re-verify hwnd, account identity, and page domain before resuming from human handoff."""
        surface_key = normalize_surface_key(surface_key)
        surf = self.get_surface_lease(surface_key)
        if surf is None or surf["surface_state"] != "handed_off_to_human":
            return {"ok": False, "error_code": "surface_not_handed_off"}
        meta = surf.get("handoff_meta") or {}
        if int(meta.get("hwnd") or 0) > 0 and int(observed_hwnd) != int(meta["hwnd"]):
            return {"ok": False, "error_code": "handoff_hwnd_mismatch", "expected_hwnd": meta["hwnd"], "observed_hwnd": observed_hwnd}
        acct_key = str(meta.get("account_key") or "")
        if acct_key:
            binding = self.get_account_binding(acct_key)
            if binding and binding.get("expected_identity_hint"):
                exp_id = str(binding["expected_identity_hint"]).strip().lower()
                if exp_id not in str(observed_identity or "").strip().lower():
                    return {
                        "ok": False,
                        "error_code": "handoff_identity_mismatch",
                        "expected_identity_hint": binding["expected_identity_hint"],
                        "observed_identity": observed_identity,
                    }
        if meta.get("page_url") and not str(observed_url or "").strip():
            return {"ok": False, "error_code": "handoff_url_missing"}
        return self.grant_surface_lease(
            surface_key,
            project_id=project_id,
            holder_host=holder_host,
            owner_pid=owner_pid,
            owner_create_time_100ns=owner_create_time_100ns,
            allowed_effect=allowed_effect,
            ttl_seconds=ttl_seconds,
            expected_state_in=("handed_off_to_human",),
            now_utc=now_utc,
        )

    # ------------------------------------------------------------------
    # 3. Managed Resources (Non-Managed Window Hard-Block Ledger)
    # ------------------------------------------------------------------

    def register_managed_resource(
        self,
        *,
        resource_kind: str,
        provider: str = "",
        pid: int = 0,
        proc_create_100ns: int = 0,
        hwnd: int = 0,
        workspace_id: str = "",
        tab_ref: str = "",
        lease_id: str = "",
        generation: int = 0,
        ownership: str = "hands_ephemeral",
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        if resource_kind not in RESOURCE_KINDS:
            raise ValueError(f"Invalid resource_kind: {resource_kind!r}")
        if ownership not in RESOURCE_OWNERSHIP:
            raise ValueError(f"Invalid ownership: {ownership!r}")
        ts = to_iso_utc(now_utc)
        rid = f"res_{uuid.uuid4().hex[:12]}"
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO managed_resources (
                    resource_id, resource_kind, provider, pid, proc_create_100ns,
                    hwnd, workspace_id, tab_ref, lease_id, generation, ownership, state,
                    created_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
                """,
                (
                    rid,
                    resource_kind,
                    provider,
                    int(pid or 0),
                    int(proc_create_100ns or 0),
                    int(hwnd or 0),
                    str(workspace_id or ""),
                    str(tab_ref or ""),
                    str(lease_id or ""),
                    int(generation or 0),
                    ownership,
                    ts,
                    ts,
                ),
            )
            row = conn.execute("SELECT * FROM managed_resources WHERE resource_id = ?", (rid,)).fetchone()
        return dict(row)  # type: ignore[arg-type]

    def get_managed_resource_by_hwnd(self, hwnd: int, *, include_closed: bool = False) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            if include_closed:
                row = conn.execute(
                    "SELECT * FROM managed_resources WHERE hwnd = ? ORDER BY created_at_utc DESC LIMIT 1",
                    (int(hwnd),),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM managed_resources WHERE hwnd = ? AND state IN ('open','closing','orphan_pending_reap') ORDER BY created_at_utc DESC LIMIT 1",
                    (int(hwnd),),
                ).fetchone()
        return _row_to_dict(row)

    def list_managed_resources(
        self,
        *,
        lease_id: str | None = None,
        generation: int | None = None,
        ownership: str | None = None,
        states: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if lease_id is not None:
            clauses.append("lease_id = ?")
            params.append(lease_id)
        if generation is not None:
            clauses.append("generation = ?")
            params.append(int(generation))
        if ownership is not None:
            clauses.append("ownership = ?")
            params.append(ownership)
        if states:
            placeholders = ",".join("?" for _ in states)
            clauses.append(f"state IN ({placeholders})")
            params.extend(states)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.read_conn() as conn:
            rows = conn.execute(f"SELECT * FROM managed_resources {where} ORDER BY created_at_utc ASC", params).fetchall()
        return [dict(r) for r in rows]

    def update_managed_resource_state(
        self,
        resource_id: str,
        new_state: str,
        *,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        if new_state not in RESOURCE_STATES:
            raise ValueError(f"Invalid resource state: {new_state!r}")
        ts = to_iso_utc(now_utc)
        with self.write_tx() as conn:
            conn.execute(
                "UPDATE managed_resources SET state = ?, updated_at_utc = ? WHERE resource_id = ?",
                (new_state, ts, resource_id),
            )
            row = conn.execute("SELECT * FROM managed_resources WHERE resource_id = ?", (resource_id,)).fetchone()
        return dict(row) if row is not None else {}

    def close_managed_window(
        self,
        hwnd: int,
        *,
        allow_handed_off: bool = False,
        dry_run: bool = False,
        close_fn: Callable[[int], dict[str, Any]] | None = None,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Close ONLY an HWND registered in managed_resources and verify disappearance before closed_verified."""
        h = int(hwnd or 0)
        if h <= 0:
            raise ValueError(f"Invalid window_id: {hwnd!r}")
        rec = self.get_managed_resource_by_hwnd(h, include_closed=False)
        if rec is None:
            raise PermissionError(
                f"Refusing to close unmanaged personal/external window hwnd={h}: not registered in managed_resources."
            )
        if rec["ownership"] == "handed_off_to_human" and not allow_handed_off:
            raise PermissionError(
                f"Refusing to auto-close window hwnd={h}: currently handed_off_to_human (keep_for_human)."
            )
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "window_id": h,
                "resource_id": rec["resource_id"],
                "ownership": rec["ownership"],
                "state": rec["state"],
            }
        self.update_managed_resource_state(rec["resource_id"], "closing", now_utc=now_utc)
        closer = close_fn or post_close_and_verify_window
        res = closer(h)
        verified = bool(res.get("closed_verified"))
        final_state = "closed_verified" if verified else "orphan_pending_reap"
        self.update_managed_resource_state(rec["resource_id"], final_state, now_utc=now_utc)
        return {
            "ok": verified,
            "window_id": h,
            "resource_id": rec["resource_id"],
            "state": final_state,
            "closed_verified": verified,
            "detail": res,
        }

    # ------------------------------------------------------------------
    # 4. Channel Cooldowns (Decoupled from Surface Locks)
    # ------------------------------------------------------------------

    def record_cooldown(
        self,
        account_key: str,
        *,
        cooldown_seconds: int,
        action_id: str = "",
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        now = utc_now(now_utc)
        ts = to_iso_utc(now)
        next_allowed = to_iso_utc(now + dt.timedelta(seconds=max(0, int(cooldown_seconds))))
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO channel_cooldowns (account_key, last_write_at_utc, next_allowed_at_utc, last_action_id)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(account_key) DO UPDATE SET
                    last_write_at_utc=excluded.last_write_at_utc,
                    next_allowed_at_utc=excluded.next_allowed_at_utc,
                    last_action_id=excluded.last_action_id
                """,
                (account_key, ts, next_allowed, action_id),
            )
            row = conn.execute("SELECT * FROM channel_cooldowns WHERE account_key = ?", (account_key,)).fetchone()
        return dict(row)  # type: ignore[arg-type]

    def check_cooldown(self, account_key: str, *, now_utc: dt.datetime | None = None) -> dict[str, Any]:
        now = utc_now(now_utc)
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM channel_cooldowns WHERE account_key = ?", (account_key,)).fetchone()
        if row is None:
            return {"in_cooldown": False, "remaining_seconds": 0, "account_key": account_key}
        nxt = parse_iso_utc(row["next_allowed_at_utc"])
        if nxt is None or now >= nxt:
            return {
                "in_cooldown": False,
                "remaining_seconds": 0,
                "account_key": account_key,
                "last_action_id": row["last_action_id"],
                "next_allowed_at_utc": row["next_allowed_at_utc"],
            }
        rem = max(0, int((nxt - now).total_seconds()))
        return {
            "in_cooldown": True,
            "remaining_seconds": rem,
            "account_key": account_key,
            "last_action_id": row["last_action_id"],
            "next_allowed_at_utc": row["next_allowed_at_utc"],
        }

    # ------------------------------------------------------------------
    # 5. Action Journal (Account-Scoped Idempotent Write Ledger)
    # ------------------------------------------------------------------

    @staticmethod
    def _decode_action(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["meta"] = json.loads(d.pop("meta_json") or "{}")
        return d

    def get_action(self, action_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM action_journal WHERE action_id = ?", (action_id,)).fetchone()
        return self._decode_action(row) if row is not None else None

    def get_action_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM action_journal WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        return self._decode_action(row) if row is not None else None

    def list_blocking_actions(self, account_key: str) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM action_journal
                WHERE account_key = ? AND state IN ('dispatching','unknown','reconciling','unresolved')
                ORDER BY created_at_utc ASC
                """,
                (account_key,),
            ).fetchall()
        return [self._decode_action(r) for r in rows]

    def mark_generation_dispatching_unknown(
        self,
        surface_key: str,
        lease_generation: int,
        *,
        error_code: str = "fenced_while_dispatching",
        now_utc: dt.datetime | None = None,
    ) -> list[dict[str, Any]]:
        """During draining_fencing, transition any stranded dispatching actions of old generation to unknown."""
        surface_key = normalize_surface_key(surface_key)
        ts = to_iso_utc(now_utc)
        affected: list[dict[str, Any]] = []
        with self.write_tx() as conn:
            acct_rows = conn.execute(
                "SELECT account_key FROM account_bindings WHERE surface_key = ?",
                (surface_key,),
            ).fetchall()
            acct_keys = [str(r["account_key"]) for r in acct_rows]
            if acct_keys:
                placeholders = ",".join("?" for _ in acct_keys)
                rows = conn.execute(
                    f"""
                    SELECT * FROM action_journal
                    WHERE state = 'dispatching' AND lease_generation = ?
                      AND account_key IN ({placeholders})
                    """,
                    [int(lease_generation), *acct_keys],
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM action_journal WHERE state = 'dispatching' AND lease_generation = ?",
                    (int(lease_generation),),
                ).fetchall()
            for r in rows:
                conn.execute(
                    "UPDATE action_journal SET state = 'unknown', error_code = ?, updated_at_utc = ? WHERE action_id = ?",
                    (error_code, ts, r["action_id"]),
                )
                upd = conn.execute("SELECT * FROM action_journal WHERE action_id = ?", (r["action_id"],)).fetchone()
                if upd is not None:
                    affected.append(self._decode_action(upd))
        return affected

    def update_action_state(
        self,
        action_id: str,
        new_state: str,
        *,
        pre_evidence_ref: str | None = None,
        post_evidence_ref: str | None = None,
        reconcile_evidence_ref: str | None = None,
        error_code: str | None = None,
        meta_update: dict[str, Any] | None = None,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        if new_state not in ACTION_STATES:
            raise ValueError(f"Invalid action state: {new_state!r}")
        ts = to_iso_utc(now_utc)
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM action_journal WHERE action_id = ?", (action_id,)).fetchone()
            if row is None:
                raise KeyError(f"Action not found: {action_id}")
            meta = json.loads(row["meta_json"] or "{}")
            if meta_update:
                meta.update(meta_update)
            conn.execute(
                """
                UPDATE action_journal
                SET state = ?,
                    pre_evidence_ref = COALESCE(?, pre_evidence_ref),
                    post_evidence_ref = COALESCE(?, post_evidence_ref),
                    reconcile_evidence_ref = COALESCE(?, reconcile_evidence_ref),
                    error_code = COALESCE(?, error_code),
                    meta_json = ?,
                    updated_at_utc = ?
                WHERE action_id = ?
                """,
                (
                    new_state,
                    pre_evidence_ref,
                    post_evidence_ref,
                    reconcile_evidence_ref,
                    error_code,
                    json.dumps(meta, ensure_ascii=False),
                    ts,
                    action_id,
                ),
            )
            upd = conn.execute("SELECT * FROM action_journal WHERE action_id = ?", (action_id,)).fetchone()
        return self._decode_action(upd)  # type: ignore[arg-type]

    # ------------------------------------------------------------------
    # 6. Bus Metadata Helpers
    # ------------------------------------------------------------------

    def get_bus_meta(self, key: str, default: str = "") -> str:
        with self.read_conn() as conn:
            row = conn.execute("SELECT value FROM bus_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def set_bus_meta(self, key: str, value: str) -> None:
        with self.write_tx() as conn:
            conn.execute(
                "INSERT INTO bus_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )

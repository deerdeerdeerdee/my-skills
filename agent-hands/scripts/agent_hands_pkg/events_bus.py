"""Lock-free Windows wpndatabase.db notification bus with Persist-Then-ACK & gap detection."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any, Callable
import uuid
import xml.etree.ElementTree as ET

from .state_store import HandsStateStore
from .win_health import get_system_boot_epoch_seconds, parse_iso_utc, to_iso_utc, utc_now

FILETIME_EPOCH_DIFF_SECONDS = 11644473600
FILETIME_TICKS_PER_SECOND = 10_000_000
XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
URL_HOST_RE = re.compile(r"https?://([^/|#?:\"'\s<>]+)", re.IGNORECASE)
TAG_TEXT_RE = re.compile(r"<text([^>]*)>(.*?)</text>", re.IGNORECASE | re.DOTALL)
TOAST_ATTR_RE = re.compile(r"<toast\b([^>]*)>", re.IGNORECASE | re.DOTALL)
GENERIC_SOCIAL_NOISE_BODY_RE = re.compile(
    r"^(?:你有未读通知[。.]?|你有一条新通知[。.]?|you have (?:new |unread )?notifications?\.?|check your notifications?\.?)$",
    re.I,
)


def default_wpn_db_path(env: dict[str, str] | None = None) -> Path | None:
    if sys.platform != "win32" and env is None:
        return None
    env_map = dict(os.environ)
    if env:
        env_map.update(env)
    if sys.platform != "win32" and not env_map.get("LOCALAPPDATA"):
        return None
    local_app = (env_map.get("LOCALAPPDATA") or "").strip() or str(Path.home() / "AppData" / "Local")
    return Path(local_app) / "Microsoft" / "Windows" / "Notifications" / "wpndatabase.db"


def filetime_to_utc(filetime_val: int | str | None) -> dt.datetime | None:
    if filetime_val is None:
        return None
    try:
        ft = int(filetime_val)
    except (TypeError, ValueError):
        return None
    if ft <= 0:
        return None
    unix_ts = (ft / FILETIME_TICKS_PER_SECOND) - FILETIME_EPOCH_DIFF_SECONDS
    if unix_ts < 0 or unix_ts > 32503680000:
        return None
    return dt.datetime.fromtimestamp(unix_ts, tz=dt.timezone.utc)


def utc_to_filetime(ts: dt.datetime) -> int:
    u = utc_now(ts)
    return max(0, int((u.timestamp() + FILETIME_EPOCH_DIFF_SECONDS) * FILETIME_TICKS_PER_SECOND))


def _extract_host(raw: str | None) -> str:
    txt = (raw or "").strip().lower()
    if not txt:
        return ""
    m = URL_HOST_RE.search(txt)
    host = m.group(1) if m else txt
    host = host.split("/")[0].split("?")[0].split("#")[0].split(":")[0].strip()
    return host if "." in host else ""


def parse_toast_xml(payload: bytes | str | None) -> dict[str, str]:
    """Parse Windows Toast XML safely, tolerating truncated or malformed fragments."""
    if payload is None:
        return {"title": "", "body": "", "attribution": "", "launch_origin": "", "display_timestamp": ""}
    raw = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else str(payload)
    cleaned = XML_CTRL_RE.sub("", raw).strip()
    if not cleaned:
        return {"title": "", "body": "", "attribution": "", "launch_origin": "", "display_timestamp": ""}

    title = ""
    body_parts: list[str] = []
    attribution = ""
    launch_origin = ""
    display_ts = ""

    try:
        root = ET.fromstring(cleaned)
        launch_origin = _extract_host(root.attrib.get("launch", ""))
        display_ts = (root.attrib.get("displayTimestamp") or "").strip()
        plain_texts: list[str] = []
        for elem in root.iter():
            tag_name = elem.tag.rsplit("}", 1)[-1].lower()
            if tag_name != "text":
                continue
            placement = (elem.attrib.get("placement") or "").strip().lower()
            txt = "".join(elem.itertext()).strip()
            if not txt:
                continue
            if placement == "attribution":
                if not attribution:
                    attribution = _extract_host(txt) or txt.lower()
            else:
                plain_texts.append(" ".join(txt.split()))
        if plain_texts:
            title = plain_texts[0][:120]
            body_parts = plain_texts[1:]
    except ET.ParseError:
        toast_m = TOAST_ATTR_RE.search(cleaned)
        if toast_m:
            attrs = toast_m.group(1)
            launch_m = re.search(r'launch="([^"]*)"', attrs, re.IGNORECASE)
            if launch_m:
                launch_origin = _extract_host(launch_m.group(1))
            ts_m = re.search(r'displayTimestamp="([^"]*)"', attrs, re.IGNORECASE)
            if ts_m:
                display_ts = ts_m.group(1).strip()
        plain_texts = []
        for attrs, inner in TAG_TEXT_RE.findall(cleaned):
            txt = " ".join(re.sub(r"<[^>]+>", "", inner).split()).strip()
            if not txt:
                continue
            if re.search(r'placement\s*=\s*"attribution"', attrs, re.IGNORECASE):
                if not attribution:
                    attribution = _extract_host(txt) or txt.lower()
            else:
                plain_texts.append(txt)
        if plain_texts:
            title = plain_texts[0][:120]
            body_parts = plain_texts[1:]

    return {
        "title": title,
        "body": " | ".join(body_parts)[:240],
        "attribution": attribution,
        "launch_origin": launch_origin,
        "display_timestamp": display_ts,
    }


def _origin_matches(origin_host: str, allowed_origins: list[str]) -> bool:
    host = (origin_host or "").strip().lower()
    if not host:
        return False
    for allowed in allowed_origins:
        al = (allowed or "").strip().lower()
        if al and (host == al or host.endswith(f".{al}")):
            return True
    return False


def _map_channel(primary_id: str, origin_host: str) -> str:
    combined = f"{origin_host} {primary_id}".lower()
    if "whatsapp" in combined:
        return "whatsapp"
    if any(tok in combined for tok in ("1688.com", "1688", "aliworkbench", "aliim", "qianniu", "wangwang")):
        return "1688_wangwang"
    if "facebook.com" in combined:
        return "facebook"
    if "instagram.com" in combined:
        return "instagram"
    if "linkedin.com" in combined:
        return "linkedin"
    return "browser_business"


def match_notification(primary_id: str, parsed_xml: dict[str, str], cfg: dict[str, Any]) -> dict[str, str] | None:
    pid_lower = (primary_id or "").strip().lower()
    if not pid_lower:
        return None
    native_handlers = [str(x).strip().lower() for x in (cfg.get("native_business_handlers") or []) if str(x).strip()]
    browser_patterns = [str(x).strip().lower() for x in (cfg.get("browser_handler_patterns") or []) if str(x).strip()]
    allowed_origins = [str(x).strip().lower() for x in (cfg.get("allowed_origins") or []) if str(x).strip()]
    origin = _extract_host(parsed_xml.get("attribution")) or _extract_host(parsed_xml.get("launch_origin"))

    if any(pat in pid_lower for pat in native_handlers):
        return {
            "source_kind": "native_app",
            "channel": _map_channel(pid_lower, origin),
            "origin": origin or pid_lower,
            "handler": primary_id,
        }

    if any(pat in pid_lower for pat in browser_patterns) and _origin_matches(origin, allowed_origins):
        ch = _map_channel(pid_lower, origin)
        if ch in {"instagram", "facebook", "linkedin"}:
            t_low = (parsed_xml.get("title") or "").strip().lower()
            b_txt = (parsed_xml.get("body") or "").strip()
            if t_low in {"", "instagram", "facebook", "linkedin"} and GENERIC_SOCIAL_NOISE_BODY_RE.match(b_txt):
                return None
        return {
            "source_kind": "browser",
            "channel": ch,
            "origin": origin,
            "handler": primary_id,
        }

    return None


def snapshot_sqlite_readonly_memory(db_path: Path) -> tuple[sqlite3.Connection, str]:
    """Read a live WAL SQLite DB into an isolated :memory: snapshot using SQLite online backup (zero WinError 33)."""
    uri_base = db_path.resolve().as_uri()
    last_err: Exception | None = None
    for strategy, suffix in (
        ("sqlite_uri_ro_backup", "?mode=ro"),
        ("sqlite_uri_ro_immutable_backup", "?mode=ro&immutable=1"),
    ):
        src: sqlite3.Connection | None = None
        dst: sqlite3.Connection | None = None
        try:
            src = sqlite3.connect(f"{uri_base}{suffix}", uri=True, timeout=3.0)
            dst = sqlite3.connect(":memory:")
            src.backup(dst, pages=128, sleep=0.01)
            src.close()
            src = None
            dst.row_factory = sqlite3.Row
            return dst, strategy
        except sqlite3.Error as exc:
            last_err = exc
            if src is not None:
                try:
                    src.close()
                except Exception:
                    pass
            if dst is not None:
                try:
                    dst.close()
                except Exception:
                    pass
    raise RuntimeError(f"Failed read-only SQLite backup of {db_path}: {last_err}")


class NotificationBus:
    """Cross-project notification bus backed by lock-free SQLite online backup + Persist-Then-ACK cursors."""

    def __init__(
        self,
        store: HandsStateStore,
        *,
        config: dict[str, Any] | None = None,
        wpn_db_path: Path | None = None,
        boot_epoch_fn: Callable[[], int] | None = None,
    ) -> None:
        self.store = store
        self.config = (config or {}).get("notifications") or {
            "enabled": True,
            "bootstrap_lookback_minutes": 5,
            "max_poll_gap_seconds": 1800,
            "browser_handler_patterns": ["chrome", "ego", "msedge", "edge", "brave", "firefox"],
            "native_business_handlers": ["whatsapp", "aliworkbench", "aliim", "qianniu", "wangwang"],
            "allowed_origins": [
                "web.whatsapp.com",
                "whatsapp.com",
                "air.1688.com",
                "1688.com",
                "facebook.com",
                "business.facebook.com",
                "instagram.com",
                "linkedin.com",
            ],
        }
        self.wpn_db_path = Path(wpn_db_path) if wpn_db_path is not None else default_wpn_db_path()
        self.boot_epoch_fn = boot_epoch_fn or get_system_boot_epoch_seconds

    def ingest_from_wpn(
        self,
        *,
        db_path: Path | None = None,
        include_recent_minutes: int | None = None,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Ingest new whitelisted notifications into events_log using lock-free SQLite online backup."""
        t0 = time.perf_counter()
        now = utc_now(now_utc)
        target = Path(db_path) if db_path is not None else self.wpn_db_path
        if target is None or not target.is_file():
            return {
                "ok": True,
                "supported": False,
                "reason": "wpndatabase_unavailable",
                "ingested_count": 0,
                "gap_detected": False,
                "gap_reasons": [],
                "lock_errors": 0,
            }

        prev_max_ft = int(self.store.get_bus_meta("wpn_last_max_ft", "0") or 0)
        prev_boot = int(self.store.get_bus_meta("wpn_last_boot_epoch", "0") or 0)
        cur_boot = int(self.boot_epoch_fn() or 0)

        mem_conn, read_strategy = snapshot_sqlite_readonly_memory(target)
        gap_reasons: list[str] = []
        ingested_ids: list[str] = []
        scanned_rows = 0
        db_min_ft = 0
        db_max_ft = 0
        db_total = 0

        try:
            tables = {
                str(r[0])
                for r in mem_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "Notification" not in tables or "NotificationHandler" not in tables:
                return {
                    "ok": True,
                    "supported": False,
                    "reason": "wpndatabase_schema_missing",
                    "ingested_count": 0,
                    "gap_detected": False,
                    "gap_reasons": [],
                    "lock_errors": 0,
                }

            stats = mem_conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(MIN(ArrivalTime), 0) AS min_ft, COALESCE(MAX(ArrivalTime), 0) AS max_ft FROM Notification"
            ).fetchone()
            db_total = int(stats["cnt"] or 0) if stats else 0
            db_min_ft = int(stats["min_ft"] or 0) if stats else 0
            db_max_ft = int(stats["max_ft"] or 0) if stats else 0

            # Gap detection: reboot or wpndatabase history truncation/reset
            if prev_boot > 0 and cur_boot > 0 and abs(cur_boot - prev_boot) > 120:
                gap_reasons.append("os_reboot_detected")
            if prev_max_ft > 0:
                if db_max_ft > 0 and db_max_ft < prev_max_ft:
                    gap_reasons.append("wpndatabase_reset_or_recreated")
                elif db_total > 0 and db_min_ft > prev_max_ft:
                    gap_reasons.append("wpndatabase_history_truncated")

            if include_recent_minutes is not None:
                min_ft = utc_to_filetime(now - dt.timedelta(minutes=max(0, int(include_recent_minutes))))
            elif prev_max_ft == 0:
                lookback = int(self.config.get("bootstrap_lookback_minutes", 5))
                min_ft = utc_to_filetime(now - dt.timedelta(minutes=max(0, lookback)))
            elif gap_reasons:
                # History reset: scan from current db_min_ft so we don't miss post-reset records
                min_ft = 0
            else:
                min_ft = prev_max_ft

            rows = mem_conn.execute(
                """
                SELECT n.Id AS notif_id, n.Type AS notif_type, n.ArrivalTime AS arrival_ft,
                       n.Payload AS payload, h.PrimaryId AS primary_id
                FROM Notification n
                LEFT JOIN NotificationHandler h ON n.HandlerId = h.RecordId
                WHERE n.ArrivalTime >= ?
                ORDER BY n.ArrivalTime ASC, n.Id ASC
                """,
                (min_ft,),
            ).fetchall()
            scanned_rows = len(rows)

            to_insert: list[tuple[Any, ...]] = []
            ts_ingested = to_iso_utc(now)
            for r in rows:
                primary_id = str(r["primary_id"] or "").strip()
                parsed = parse_toast_xml(r["payload"])
                matched = match_notification(primary_id, parsed, self.config)
                if matched is None:
                    continue
                arrival_ft = int(r["arrival_ft"] or 0)
                notif_id = str(r["notif_id"] or "").strip()
                if notif_id:
                    dedupe = f"{matched['channel']}|{matched['origin']}|{arrival_ft}|{notif_id}"
                else:
                    digest = hashlib.sha1(
                        f"{parsed['title']}|{parsed['body']}|{arrival_ft}".encode("utf-8", errors="replace")
                    ).hexdigest()[:12]
                    dedupe = f"{matched['channel']}|{matched['origin']}|{arrival_ft}|{digest}"
                event_key = f"winnotify:{dedupe}"
                event_id = f"ev_{hashlib.sha1(event_key.encode('utf-8')).hexdigest()[:14]}"
                arrival_dt = filetime_to_utc(arrival_ft) or now
                to_insert.append(
                    (
                        event_id,
                        event_key,
                        matched["channel"],
                        matched["source_kind"],
                        matched["handler"],
                        matched["origin"],
                        parsed["title"],
                        parsed["body"],
                        arrival_ft,
                        to_iso_utc(arrival_dt),
                        ts_ingested,
                        json.dumps({"notif_id": notif_id, "display_timestamp": parsed["display_timestamp"]}, ensure_ascii=False),
                    )
                )
        finally:
            mem_conn.close()

        with self.store.write_tx() as conn:
            for item in to_insert:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO events_log (
                        event_id, event_key, channel, source_kind, handler, origin,
                        title, body, arrival_ft, arrival_utc, ingested_utc, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    item,
                )
                if cur.rowcount > 0:
                    ingested_ids.append(str(item[0]))
            if gap_reasons:
                # Propagate global gap flag to all registered consumers until acknowledged
                existing_consumers = conn.execute("SELECT consumer_id, pending_gap_reasons FROM event_consumers").fetchall()
                for crow in existing_consumers:
                    prev_reasons = json.loads(crow["pending_gap_reasons"] or "[]")
                    merged = sorted(set(prev_reasons) | set(gap_reasons))
                    conn.execute(
                        "UPDATE event_consumers SET pending_gap_flag = 1, pending_gap_reasons = ? WHERE consumer_id = ?",
                        (json.dumps(merged, ensure_ascii=False), crow["consumer_id"]),
                    )

        next_max_ft = db_max_ft if ("wpndatabase_reset_or_recreated" in gap_reasons) else max(prev_max_ft, db_max_ft)
        if next_max_ft == 0:
            next_max_ft = utc_to_filetime(now)
        self.store.set_bus_meta("wpn_last_max_ft", str(next_max_ft))
        if cur_boot > 0:
            self.store.set_bus_meta("wpn_last_boot_epoch", str(cur_boot))

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "ok": True,
            "supported": True,
            "read_strategy": read_strategy,
            "duration_ms": elapsed_ms,
            "lock_errors": 0,
            "db_total_rows": db_total,
            "scanned_rows": scanned_rows,
            "ingested_count": len(ingested_ids),
            "ingested_event_ids": ingested_ids,
            "db_min_ft": db_min_ft,
            "db_max_ft": db_max_ft,
            "gap_detected": bool(gap_reasons),
            "gap_reasons": gap_reasons,
        }

    def poll_events(
        self,
        consumer_id: str,
        *,
        limit: int = 50,
        skip_ingest: bool = False,
        db_path: Path | None = None,
        include_recent_minutes: int | None = None,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Persist-Then-ACK poll: returns un-ACKed events WITHOUT advancing consumer cursor."""
        cid = (consumer_id or "").strip()
        if not cid:
            raise ValueError("consumer_id is required.")
        now = utc_now(now_utc)
        ts = to_iso_utc(now)
        cur_boot = int(self.boot_epoch_fn() or 0)
        max_gap_s = int(self.config.get("max_poll_gap_seconds", 1800))

        ingest_res: dict[str, Any] = {"ok": True, "skipped": True, "gap_detected": False, "gap_reasons": []}
        if not skip_ingest:
            ingest_res = self.ingest_from_wpn(
                db_path=db_path,
                include_recent_minutes=include_recent_minutes,
                now_utc=now,
            )

        gap_reasons: list[str] = list(ingest_res.get("gap_reasons") or [])
        bootstrapped = False
        with self.store.write_tx() as conn:
            crow = conn.execute("SELECT * FROM event_consumers WHERE consumer_id = ?", (cid,)).fetchone()
            if crow is None:
                bootstrapped = True
                conn.execute(
                    """
                    INSERT INTO event_consumers (
                        consumer_id, last_acked_seq, last_poll_utc, last_boot_epoch,
                        last_ack_utc, pending_gap_flag, pending_gap_reasons
                    ) VALUES (?, 0, ?, ?, '', ?, ?)
                    """,
                    (cid, ts, cur_boot, 1 if gap_reasons else 0, json.dumps(gap_reasons, ensure_ascii=False)),
                )
                last_acked_seq = 0
                pending_reasons = list(gap_reasons)
            else:
                last_acked_seq = int(crow["last_acked_seq"] or 0)
                pending_reasons = list(json.loads(crow["pending_gap_reasons"] or "[]"))
                if int(crow["last_boot_epoch"] or 0) > 0 and cur_boot > 0:
                    if abs(cur_boot - int(crow["last_boot_epoch"])) > 120:
                        pending_reasons.append("os_reboot_detected")
                prev_poll = parse_iso_utc(crow["last_poll_utc"])
                if prev_poll is not None and (now - prev_poll).total_seconds() > max_gap_s:
                    pending_reasons.append("poll_interval_exceeded")
                pending_reasons = sorted(set(pending_reasons) | set(gap_reasons))
                conn.execute(
                    """
                    UPDATE event_consumers
                    SET last_poll_utc = ?, last_boot_epoch = ?,
                        pending_gap_flag = ?, pending_gap_reasons = ?
                    WHERE consumer_id = ?
                    """,
                    (ts, cur_boot or int(crow["last_boot_epoch"] or 0), 1 if pending_reasons else 0, json.dumps(pending_reasons, ensure_ascii=False), cid),
                )

            rows = conn.execute(
                """
                SELECT e.*
                FROM events_log e
                WHERE e.seq > ?
                  AND NOT EXISTS (
                      SELECT 1 FROM event_consumer_acks a
                      WHERE a.consumer_id = ? AND a.event_id = e.event_id
                  )
                ORDER BY e.seq ASC
                LIMIT ?
                """,
                (last_acked_seq, cid, max(1, int(limit))),
            ).fetchall()

        events = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d.pop("payload_json") or "{}")
            events.append(d)

        return {
            "ok": True,
            "consumer_id": cid,
            "bootstrapped": bootstrapped,
            "watermark_ft": int(ingest_res.get("db_max_ft") or 0),
            "last_acked_seq": last_acked_seq,
            "count": len(events),
            "events": events,
            "gap_detected": bool(pending_reasons),
            "gap_reasons": pending_reasons,
            "backfill_recommended": bool(pending_reasons),
            "ingest": ingest_res,
        }

    def ack_events(
        self,
        consumer_id: str,
        event_ids: list[str],
        *,
        clear_gap: bool = True,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Advance consumer ACK state AFTER the project has durably persisted events into its own DB."""
        cid = (consumer_id or "").strip()
        if not cid:
            raise ValueError("consumer_id is required.")
        ts = to_iso_utc(now_utc)
        clean_ids = [str(e).strip() for e in (event_ids or []) if str(e).strip()]

        acked_new = 0
        with self.store.write_tx() as conn:
            crow = conn.execute("SELECT * FROM event_consumers WHERE consumer_id = ?", (cid,)).fetchone()
            if crow is None:
                conn.execute(
                    "INSERT INTO event_consumers (consumer_id, last_acked_seq, last_poll_utc, last_boot_epoch, last_ack_utc) VALUES (?, 0, ?, 0, ?)",
                    (cid, ts, ts),
                )
                last_acked_seq = 0
            else:
                last_acked_seq = int(crow["last_acked_seq"] or 0)

            for eid in clean_ids:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO event_consumer_acks (consumer_id, event_id, acked_at_utc) VALUES (?, ?, ?)",
                    (cid, eid, ts),
                )
                if cur.rowcount > 0:
                    acked_new += 1

            # Advance contiguous watermark safely without skipping un-ACKed gaps
            unacked_min = conn.execute(
                """
                SELECT MIN(e.seq) AS min_seq
                FROM events_log e
                WHERE e.seq > ?
                  AND NOT EXISTS (
                      SELECT 1 FROM event_consumer_acks a
                      WHERE a.consumer_id = ? AND a.event_id = e.event_id
                  )
                """,
                (last_acked_seq, cid),
            ).fetchone()
            max_acked = conn.execute(
                """
                SELECT COALESCE(MAX(e.seq), ?) AS max_seq
                FROM events_log e
                INNER JOIN event_consumer_acks a ON a.event_id = e.event_id AND a.consumer_id = ?
                """,
                (last_acked_seq, cid),
            ).fetchone()
            if unacked_min and unacked_min["min_seq"] is not None:
                new_seq = max(last_acked_seq, int(unacked_min["min_seq"]) - 1)
            else:
                new_seq = max(last_acked_seq, int(max_acked["max_seq"] or last_acked_seq))

            if clear_gap:
                conn.execute(
                    """
                    UPDATE event_consumers
                    SET last_acked_seq = ?, last_ack_utc = ?, pending_gap_flag = 0, pending_gap_reasons = '[]'
                    WHERE consumer_id = ?
                    """,
                    (new_seq, ts, cid),
                )
            else:
                conn.execute(
                    "UPDATE event_consumers SET last_acked_seq = ?, last_ack_utc = ? WHERE consumer_id = ?",
                    (new_seq, ts, cid),
                )

        return {
            "ok": True,
            "consumer_id": cid,
            "acked_requested": len(clean_ids),
            "acked_new": acked_new,
            "last_acked_seq": new_seq,
            "gap_cleared": bool(clear_gap),
        }

    def inject_synthetic_event(
        self,
        *,
        channel: str,
        origin: str,
        title: str,
        body: str,
        source_kind: str = "browser",
        handler: str = "ego",
        arrival_ft: int | None = None,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Helper for deterministic offline testing without touching live OS databases."""
        now = utc_now(now_utc)
        aft = int(arrival_ft if arrival_ft is not None else utc_to_filetime(now))
        event_key = f"synthetic:{channel}|{origin}|{aft}|{uuid.uuid4().hex[:8]}"
        event_id = f"ev_{hashlib.sha1(event_key.encode('utf-8')).hexdigest()[:14]}"
        with self.store.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO events_log (
                    event_id, event_key, channel, source_kind, handler, origin,
                    title, body, arrival_ft, arrival_utc, ingested_utc, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
                """,
                (event_id, event_key, channel, source_kind, handler, origin, title, body, aft, to_iso_utc(now), to_iso_utc(now)),
            )
        return {"ok": True, "event_id": event_id, "event_key": event_key}

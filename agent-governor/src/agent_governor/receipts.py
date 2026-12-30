"""Fail-closed SQLite WAL Receipt Gate with SHA-256 content binding and self-healing errors."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from .config import GovernorConfig, to_posix
from .telemetry import record_miss

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS capability_receipts (
    receipt_id       TEXT PRIMARY KEY,
    gate_kind        TEXT NOT NULL,
    subject_key      TEXT NOT NULL,
    content_hash     TEXT NOT NULL DEFAULT '',
    verdict          TEXT NOT NULL,
    issuer           TEXT NOT NULL DEFAULT '',
    caller_mode      TEXT NOT NULL DEFAULT '',
    meta_json        TEXT NOT NULL DEFAULT '{}',
    created_at_utc   TEXT NOT NULL,
    expires_at_utc   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cap_receipts_lookup
    ON capability_receipts (gate_kind, subject_key, verdict, expires_at_utc);
"""

_DEFAULT_SKIP_DIRS = frozenset(
    {".git", "node_modules", "dist", ".astro", ".wrangler", "__pycache__", ".venv", "media-local", ".cache", ".turbo", "coverage"}
)
_DEFAULT_SKIP_FILES = frozenset({".dev.vars", ".env", ".env.local", ".env.production", ".ds_store", "thumbs.db"})
_DEFAULT_SKIP_SUFFIXES = (".tsbuildinfo", ".pyc", ".pyo", ".tmp")


def _utc_now(now_utc: dt.datetime | None = None) -> dt.datetime:
    if now_utc is None:
        return dt.datetime.now(dt.timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=dt.timezone.utc)
    return now_utc.astimezone(dt.timezone.utc)


def _iso_utc(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_content_hash(payload: Any) -> str:
    """Compute canonical SHA-256 hex digest for structured payloads or raw text."""
    if isinstance(payload, bytes):
        raw = payload
    elif isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def hash_file(path: str | Path) -> str:
    p = Path(path)
    if not p.is_file():
        return ""
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def hash_directory_tree(
    directory: str | Path,
    *,
    skip_dirs: frozenset[str] = _DEFAULT_SKIP_DIRS,
    include_exts: frozenset[str] | None = None,
) -> str:
    """Compute deterministic SHA-256 over all tracked source files inside a directory tree."""
    root = Path(directory).expanduser().resolve()
    if not root.is_dir():
        return ""
    h = hashlib.sha256()
    for cur_root, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs and not d.startswith(".tmp"))
        for fname in sorted(files):
            fl = fname.lower()
            if fl in _DEFAULT_SKIP_FILES or fl.startswith(".env.") or fl.endswith(_DEFAULT_SKIP_SUFFIXES):
                continue
            fp = Path(cur_root) / fname
            if include_exts and fp.suffix.lower() not in include_exts:
                continue
            rel = to_posix(fp.relative_to(root))
            h.update(rel.encode("utf-8"))
            h.update(b"\x00")
            try:
                h.update(fp.read_bytes())
            except OSError:
                continue
            h.update(b"\x00")
    return h.hexdigest()


def _connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.executescript(_SCHEMA_SQL)
    return conn


def issue_receipt(
    db_path: str | Path, *, gate_kind: str, subject_key: str, content_hash: str = "",
    verdict: str = "pass", issuer: str = "", caller_mode: str = "", ttl_hours: float = 72.0,
    meta: dict[str, Any] | None = None, now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Persist a time-bounded capability receipt into SQLite WAL."""
    gkind = str(gate_kind or "").strip()
    skey = str(subject_key or "").strip()
    if not gkind or not skey:
        raise ValueError("gate_kind and subject_key are required")
    ref = _utc_now(now_utc)
    exp = ref + dt.timedelta(hours=max(0.01, float(ttl_hours)))
    rid = f"rcpt_{uuid.uuid4().hex[:12]}"
    created_iso = _iso_utc(ref)
    expires_iso = _iso_utc(exp)
    meta_str = json.dumps(meta if isinstance(meta, dict) else {}, ensure_ascii=False)

    conn = _connect_db(Path(db_path))
    try:
        with conn:
            conn.execute(
                "INSERT INTO capability_receipts "
                "(receipt_id, gate_kind, subject_key, content_hash, verdict, issuer, caller_mode, meta_json, created_at_utc, expires_at_utc) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rid, gkind, skey, str(content_hash or "").strip(), str(verdict or "pass").strip(), str(issuer or "").strip(), str(caller_mode or "").strip(), meta_str, created_iso, expires_iso),
            )
    finally:
        conn.close()
    return {"ok": True, "receipt_id": rid, "gate_kind": gkind, "subject_key": skey, "content_hash": str(content_hash or "").strip(), "verdict": str(verdict or "pass").strip(), "issuer": str(issuer or "").strip(), "created_at_utc": created_iso, "expires_at_utc": expires_iso}


def list_receipts(
    db_path: str | Path, *, gate_kind: str = "", subject_key: str = "",
    active_only: bool = True, limit: int = 50, now_utc: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    p = Path(db_path)
    if not p.is_file():
        return []
    ref_iso = _iso_utc(_utc_now(now_utc))
    clauses: list[str] = []
    params: list[Any] = []
    if gate_kind:
        clauses.append("gate_kind = ?")
        params.append(gate_kind.strip())
    if subject_key:
        clauses.append("subject_key = ?")
        params.append(subject_key.strip())
    if active_only:
        clauses.append("expires_at_utc > ?")
        params.append(ref_iso)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(max(1, min(500, int(limit))))

    conn = _connect_db(p)
    try:
        rows = conn.execute(
            f"SELECT * FROM capability_receipts {where} ORDER BY created_at_utc DESC LIMIT ?",
            params,
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["meta"] = json.loads(str(d.pop("meta_json", "{}") or "{}"))
            except json.JSONDecodeError:
                d["meta"] = {}
            out.append(d)
        return out
    finally:
        conn.close()


def gc_receipts(
    db_path: str | Path, *, keep_expired_days: int = 30, now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    p = Path(db_path)
    if not p.is_file():
        return {"ok": True, "deleted": 0}
    cutoff = _iso_utc(_utc_now(now_utc) - dt.timedelta(days=max(1, int(keep_expired_days))))
    conn = _connect_db(p)
    try:
        with conn:
            cur = conn.execute("DELETE FROM capability_receipts WHERE expires_at_utc < ?", (cutoff,))
            deleted = int(cur.rowcount or 0)
        return {"ok": True, "deleted": deleted, "cutoff_utc": cutoff}
    finally:
        conn.close()


class _SafeDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _render_fix_command(template: str, *, subject_key: str, context: dict[str, Any]) -> str:
    if not template:
        return ""
    fmt = _SafeDict({"subject_key": subject_key, **{str(k): str(v) for k, v in (context or {}).items()}})
    if ":" in subject_key and "subject_id" not in fmt:
        fmt["subject_id"] = subject_key.split(":", 1)[1]
    return template.format_map(fmt)


def verify_receipt(
    cfg: GovernorConfig,
    *,
    rule_id: str,
    subject_key: str,
    content_hash: str = "",
    content_hashes: dict[str, str] | None = None,
    subject_keys: dict[str, str] | None = None,
    context: dict[str, Any] | None = None,
    emergency_override: bool = False,
    override_reason: str = "",
    caller_mode: str = "",
    host: str = "",
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Verify all required receipts for a declared Class A gate rule (off | warn_only | enforce)."""
    gates = cfg.gates
    default_mode = str(gates.get("default_mode") or "warn_only").strip().lower()
    rule = next(
        (r for r in (gates.get("rules") or []) if isinstance(r, dict) and str(r.get("id") or "") == rule_id),
        None,
    )
    if rule is None:
        return {"ok": False, "error": f"Unknown gate rule: {rule_id}", "gate_blocked": rule_id}

    mode = str(rule.get("mode") or default_mode).strip().lower()
    if mode == "off":
        return {"ok": True, "rule_id": rule_id, "mode": "off", "enforced": False}

    ctx = dict(context or {})
    ref = _utc_now(now_utc)
    ref_iso = _iso_utc(ref)
    matched_receipts: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []

    conn = _connect_db(cfg.receipt_db)
    try:
        for req in rule.get("required_receipts") or []:
            if not isinstance(req, dict):
                continue
            when_flag = str(req.get("when") or "").strip()
            if when_flag and not bool(ctx.get(when_flag)):
                continue
            gkind = str(req.get("kind") or "").strip()
            bind_hash = bool(req.get("bind_content_hash", False))
            eff_subject = str((subject_keys or {}).get(gkind) or subject_key).strip()
            eff_hash = str((content_hashes or {}).get(gkind) or content_hash).strip()

            row = conn.execute(
                """
                SELECT * FROM capability_receipts
                WHERE gate_kind = ? AND subject_key = ? AND verdict = 'pass' AND expires_at_utc > ?
                ORDER BY (CASE WHEN content_hash = ? THEN 1 ELSE 0 END) DESC, created_at_utc DESC, rowid DESC LIMIT 1
                """,
                (gkind, eff_subject, ref_iso, eff_hash),
            ).fetchone()

            if row is None:
                missing.append({"kind": gkind, "subject_key": eff_subject, "reason": "missing_or_expired", "fix_command": _render_fix_command(str(req.get("fix_hint_template") or rule.get("fix_hint_template") or ""), subject_key=eff_subject, context=ctx)})
                continue
            row_dict = dict(row)
            if bind_hash and eff_hash and str(row_dict.get("content_hash") or "") != eff_hash:
                missing.append({"kind": gkind, "subject_key": eff_subject, "reason": "content_hash_mismatch", "expected_hash": eff_hash[:16], "found_hash": str(row_dict.get("content_hash") or "")[:16], "fix_command": _render_fix_command(str(req.get("fix_hint_template") or rule.get("fix_hint_template") or ""), subject_key=eff_subject, context=ctx)})
                continue
            matched_receipts.append({"receipt_id": row_dict["receipt_id"], "gate_kind": gkind, "subject_key": eff_subject, "expires_at_utc": row_dict["expires_at_utc"]})
    finally:
        conn.close()
    if not missing:
        return {"ok": True, "rule_id": rule_id, "mode": mode, "enforced": mode == "enforce", "matched_receipts": matched_receipts}
    first_fix = next((m.get("fix_command") for m in missing if m.get("fix_command")), "") or _render_fix_command(str(rule.get("fix_hint_template") or ""), subject_key=subject_key, context=ctx)
    reason_summary = "; ".join(f"{m['kind']}({m['reason']})" for m in missing)
    record_miss(cfg, miss_type="receipt_gate", rule_id=rule_id, mode=mode, host=host, caller_mode=caller_mode, subject=subject_key, reason=reason_summary, now_utc=ref)
    if mode == "warn_only":
        return {"ok": True, "rule_id": rule_id, "mode": "warn_only", "warned": True, "enforced": False, "missing": missing, "reason": reason_summary, "next_command": first_fix}
    allow_cli_ov = bool(gates.get("allow_cli_override", False))
    env_key = str(gates.get("emergency_override_env") or "AGOV_EMERGENCY_OVERRIDE").strip()
    expected_token = str(gates.get("emergency_override_token") or "").strip()
    env_val = os.environ.get(env_key, "").strip() if env_key else ""
    env_authorized = bool(env_val) and (not expected_token or env_val == expected_token)
    ov_allowed = bool(str(override_reason or "").strip()) and (
        (emergency_override and allow_cli_ov) or env_authorized
    )
    if ov_allowed:
        ov = issue_receipt(cfg.receipt_db, gate_kind=f"override:{rule_id}", subject_key=subject_key, content_hash=content_hash, verdict="emergency_override", issuer="emergency_override", caller_mode=caller_mode, ttl_hours=24.0, meta={"reason": override_reason.strip(), "missing": missing}, now_utc=ref)
        return {"ok": True, "rule_id": rule_id, "mode": "enforce", "override": True, "override_receipt_id": ov["receipt_id"], "missing": missing}
    return {"ok": False, "rule_id": rule_id, "gate_blocked": rule_id, "mode": "enforce", "enforced": True, "subject_key": subject_key, "missing": missing, "reason": reason_summary, "next_command": first_fix}

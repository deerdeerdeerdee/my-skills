"""Two-layer atomic commit gate (hands_commit), read-only reconcile, and anti-bypass PreToolUse guard."""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable
import uuid

from .state_store import BLOCKING_ACTION_STATES, HandsStateStore
from .win_health import is_process_alive, parse_iso_utc, to_iso_utc, utc_now

_BYPASS_CLICK_OR_SUBMIT_PATTERNS = (
    re.compile(r"\.click\s*\(", re.I),
    re.compile(r"keyboard\.press\s*\(\s*['\"]enter['\"]", re.I),
    re.compile(r"\b(?:press|key)\b.*?\b(?:enter|return)\b", re.I),
    re.compile(r"\bsubmit\s*\(", re.I),
    re.compile(r"dispatchevent\s*\(\s*new\s+(?:mouse|pointer|keyboard)event", re.I),
    re.compile(r"(?:data-testid|aria-label)\s*=\s*['\"][^'\"]*(?:send|submit|发送|提交)[^'\"]*['\"]", re.I),
    re.compile(r"\b(?:click|tap)\b.*?(?:send|submit|发送|提交)", re.I),
)


def compute_text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def verify_agov_sqlite_receipt(
    agov_db_path: Path,
    *,
    receipt_id: str,
    content_sha256: str,
    subject_key: str = "",
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Verify a Class A receipt persisted by agent-governor in capability_receipts."""
    if not receipt_id:
        return {"ok": False, "error_code": "missing_agov_receipt_id"}
    if not agov_db_path.is_file():
        return {"ok": False, "error_code": "agov_receipt_db_not_found"}
    now = utc_now(now_utc)
    conn = sqlite3.connect(str(agov_db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM capability_receipts WHERE receipt_id = ?",
            (receipt_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"ok": False, "error_code": "agov_receipt_not_found", "receipt_id": receipt_id}
    if str(row["verdict"]).lower() != "pass":
        return {"ok": False, "error_code": "agov_receipt_not_pass", "verdict": row["verdict"]}
    exp = parse_iso_utc(row["expires_at_utc"])
    if exp is not None and now >= exp:
        return {"ok": False, "error_code": "agov_receipt_expired", "expires_at_utc": row["expires_at_utc"]}
    stored_hash = str(row["content_hash"] or "").strip().lower()
    if stored_hash and stored_hash != str(content_sha256 or "").strip().lower():
        return {
            "ok": False,
            "error_code": "agov_receipt_hash_mismatch",
            "expected_hash": stored_hash,
            "actual_hash": content_sha256,
        }
    if subject_key and row["subject_key"] and str(row["subject_key"]) != subject_key:
        return {
            "ok": False,
            "error_code": "agov_receipt_subject_mismatch",
            "expected_subject": row["subject_key"],
            "actual_subject": subject_key,
        }
    return {"ok": True, "receipt_id": receipt_id, "gate_kind": row["gate_kind"]}


def _domain_matches(observed_domain: str, allowed_domains: list[str]) -> bool:
    if not allowed_domains:
        return True
    obs = (observed_domain or "").strip().lower()
    if not obs:
        return False
    for raw in allowed_domains:
        dom = (raw or "").strip().lower()
        if not dom:
            continue
        if obs == dom or obs.endswith(f".{dom}"):
            return True
    return False


class CommitTokenRegistry:
    """Short-lived single-use in-process/DB dispatch token proving a driver step came from hands_commit."""

    def __init__(self, secret: str | None = None) -> None:
        self._secret = (secret or uuid.uuid4().hex).encode("utf-8")
        self._active: dict[str, dict[str, Any]] = {}

    def issue(self, *, action_id: str, ticket_id: str, generation: int, surface_key: str) -> str:
        nonce = uuid.uuid4().hex[:12]
        msg = f"{action_id}|{ticket_id}|{generation}|{surface_key}|{nonce}".encode("utf-8")
        sig = hmac.new(self._secret, msg, hashlib.sha256).hexdigest()[:24]
        token = f"hct_{nonce}_{sig}"
        self._active[token] = {
            "action_id": action_id,
            "ticket_id": ticket_id,
            "generation": int(generation),
            "surface_key": surface_key,
        }
        return token

    def validate(self, token: str, *, surface_key: str = "") -> bool:
        meta = self._active.get(str(token or ""))
        if meta is None:
            return False
        if surface_key and meta["surface_key"] != surface_key:
            return False
        return True

    def revoke(self, token: str) -> None:
        self._active.pop(str(token or ""), None)


class CommitGate:
    """Atomic two-layer hands_commit gate & read-only reconciler enforcing Table 1 (Action State Matrix)."""

    def __init__(
        self,
        store: HandsStateStore,
        *,
        receipt_verifier: Callable[[str, str, str, str], dict[str, Any]] | None = None,
        create_time_fn: Callable[[int], int | None] | None = None,
        token_registry: CommitTokenRegistry | None = None,
    ) -> None:
        self.store = store
        self.receipt_verifier = receipt_verifier
        self.create_time_fn = create_time_fn
        self.tokens = token_registry or CommitTokenRegistry()

    def _prepare_or_check_idempotency(
        self,
        *,
        idempotency_key: str,
        project_id: str,
        account_key: str,
        target_ref: str,
        content_sha256: str,
        agov_receipt_id: str,
        lease_generation: int,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        ts = to_iso_utc(now_utc)
        with self.store.write_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM action_journal WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                act = self.store._decode_action(existing)
                if act["content_sha256"] != content_sha256:
                    return {
                        "ok": False,
                        "short_circuit": True,
                        "error_code": "idempotency_conflict",
                        "action": act,
                    }
                if act["state"] == "confirmed":
                    cd_row = conn.execute(
                        "SELECT * FROM channel_cooldowns WHERE account_key = ?",
                        (account_key,),
                    ).fetchone()
                    return {
                        "ok": True,
                        "short_circuit": True,
                        "already_confirmed": True,
                        "dispatched_click": False,
                        "state": "confirmed",
                        "action": act,
                        "cooldown": dict(cd_row) if cd_row else None,
                    }
                if act["state"] in ("dispatching", "unknown", "reconciling"):
                    return {
                        "ok": False,
                        "short_circuit": True,
                        "dispatched_click": False,
                        "error_code": "blocked_requires_reconcile",
                        "state": act["state"],
                        "action": act,
                    }
                if act["state"] == "unresolved":
                    return {
                        "ok": False,
                        "short_circuit": True,
                        "dispatched_click": False,
                        "error_code": "blocked_unresolved_requires_human",
                        "state": "unresolved",
                        "action": act,
                    }
                # Previously not_performed (or prepared): safe to re-enter prepared with same idempotency_key
                conn.execute(
                    """
                    UPDATE action_journal
                    SET state = 'prepared', agov_receipt_id = ?, lease_generation = ?,
                        error_code = '', updated_at_utc = ?
                    WHERE action_id = ?
                    """,
                    (agov_receipt_id, int(lease_generation), ts, act["action_id"]),
                )
                upd = conn.execute("SELECT * FROM action_journal WHERE action_id = ?", (act["action_id"],)).fetchone()
                return {"ok": True, "short_circuit": False, "action": self.store._decode_action(upd)}  # type: ignore[arg-type]

            # Check account write gate: no OTHER blocking in-flight action on same account_key
            blocking = conn.execute(
                """
                SELECT action_id, idempotency_key, state FROM action_journal
                WHERE account_key = ? AND state IN ('dispatching','unknown','reconciling','unresolved')
                """,
                (account_key,),
            ).fetchall()
            if blocking:
                return {
                    "ok": False,
                    "short_circuit": True,
                    "dispatched_click": False,
                    "error_code": "account_write_gate_blocked",
                    "blocking_actions": [dict(r) for r in blocking],
                }

            action_id = f"act_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO action_journal (
                    action_id, idempotency_key, project_id, account_key, target_ref,
                    content_sha256, agov_receipt_id, lease_generation, state,
                    created_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'prepared', ?, ?)
                """,
                (
                    action_id,
                    idempotency_key,
                    project_id,
                    account_key,
                    target_ref,
                    content_sha256,
                    agov_receipt_id,
                    int(lease_generation),
                    ts,
                    ts,
                ),
            )
            created = conn.execute("SELECT * FROM action_journal WHERE action_id = ?", (action_id,)).fetchone()
        return {"ok": True, "short_circuit": False, "action": self.store._decode_action(created)}  # type: ignore[arg-type]

    def commit(
        self,
        *,
        ticket_id: str,
        idempotency_key: str,
        project_id: str,
        account_key: str,
        target_ref: str,
        content_sha256: str,
        agov_receipt_id: str,
        final_driver_step: Callable[[str], dict[str, Any]],
        mode: str = "unattended",
        observed_hwnd: int = 0,
        observed_domain: str = "",
        channel_verifier: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        pre_snapshot_fn: Callable[[dict[str, Any]], str] | None = None,
        post_snapshot_fn: Callable[[dict[str, Any]], str] | None = None,
        delivery_verifier_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        on_after_dispatching_persisted: Callable[[dict[str, Any]], None] | None = None,
        cooldown_seconds: int = 300,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Execute atomic 3-step hands_commit with dual-layer verification and zero blind retries."""
        now = utc_now(now_utc)

        # 0. Fast idempotency check BEFORE even touching ticket/driver so confirmed actions heal crashes with 0 clicks
        existing_act = self.store.get_action_by_idempotency_key(idempotency_key)
        if existing_act is not None:
            if existing_act["content_sha256"] != content_sha256:
                return {
                    "ok": False,
                    "dispatched_click": False,
                    "error_code": "idempotency_conflict",
                    "action": existing_act,
                }
            if existing_act["state"] == "confirmed":
                return {
                    "ok": True,
                    "already_confirmed": True,
                    "dispatched_click": False,
                    "state": "confirmed",
                    "action": existing_act,
                    "cooldown": self.store.check_cooldown(account_key, now_utc=now),
                }
            if existing_act["state"] in ("dispatching", "unknown", "reconciling"):
                return {
                    "ok": False,
                    "dispatched_click": False,
                    "error_code": "blocked_requires_reconcile",
                    "state": existing_act["state"],
                    "action": existing_act,
                }
            if existing_act["state"] == "unresolved":
                return {
                    "ok": False,
                    "dispatched_click": False,
                    "error_code": "blocked_unresolved_requires_human",
                    "state": "unresolved",
                    "action": existing_act,
                }

        # Step 1a: Validate write ticket & active lease generation
        tv = self.store.validate_ticket(ticket_id, required_effect="write", now_utc=now)
        if not tv.get("ok"):
            return {
                "ok": False,
                "dispatched_click": False,
                "error_code": tv.get("error_code", "invalid_ticket"),
                "detail": tv,
            }
        ticket = tv["ticket"]
        surface = tv["surface"]
        gen = int(ticket["generation"])

        # Step 1b: Validate account binding & cutover/health states
        binding = self.store.get_account_binding(account_key)
        if binding is None:
            return {"ok": False, "dispatched_click": False, "error_code": "account_binding_missing"}
        if binding["cutover_state"] != "active":
            return {
                "ok": False,
                "dispatched_click": False,
                "error_code": f"account_cutover_{binding['cutover_state']}",
            }
        if binding["health_state"] != "healthy":
            return {
                "ok": False,
                "dispatched_click": False,
                "error_code": f"account_health_{binding['health_state']}",
            }
        if binding.get("surface_key") and binding["surface_key"] != surface["surface_key"]:
            return {
                "ok": False,
                "dispatched_click": False,
                "error_code": "surface_account_mismatch",
                "expected_surface": binding["surface_key"],
                "actual_surface": surface["surface_key"],
            }

        # Step 1c: Validate upstream agov_receipt_id
        if not agov_receipt_id:
            return {"ok": False, "dispatched_click": False, "error_code": "missing_agov_receipt_id"}
        if self.receipt_verifier is not None:
            rv = self.receipt_verifier(agov_receipt_id, account_key, target_ref, content_sha256)
            if not rv.get("ok"):
                return {
                    "ok": False,
                    "dispatched_click": False,
                    "error_code": rv.get("error_code", "invalid_agov_receipt"),
                    "detail": rv,
                }

        # Step 1d: Enter 'prepared' atomically (and verify account write gate)
        prep = self._prepare_or_check_idempotency(
            idempotency_key=idempotency_key,
            project_id=project_id,
            account_key=account_key,
            target_ref=target_ref,
            content_sha256=content_sha256,
            agov_receipt_id=agov_receipt_id,
            lease_generation=gen,
            now_utc=now,
        )
        if prep.get("short_circuit"):
            return prep
        action = prep["action"]
        action_id = str(action["action_id"])

        # Step 1e: Layer 1 window/domain anchor check (failure before dispatching -> not_performed!)
        allowed_domains = list(binding.get("allowed_domains") or [])
        if allowed_domains and not _domain_matches(observed_domain, allowed_domains):
            upd = self.store.update_action_state(
                action_id,
                "not_performed",
                error_code="window_domain_mismatch",
                meta_update={"observed_domain": observed_domain, "allowed_domains": allowed_domains},
                now_utc=now,
            )
            return {
                "ok": False,
                "dispatched_click": False,
                "state": "not_performed",
                "error_code": "window_domain_mismatch",
                "action": upd,
            }

        # Step 1f: Layer 2 Channel Capability Graduation (mandatory triple check for unattended auto-commit)
        if mode == "unattended":
            if not binding.get("allow_unattended_write") or channel_verifier is None:
                upd = self.store.update_action_state(
                    action_id,
                    "not_performed",
                    error_code="channel_not_graduated_for_unattended",
                    now_utc=now,
                )
                return {
                    "ok": False,
                    "dispatched_click": False,
                    "state": "not_performed",
                    "error_code": "channel_not_graduated_for_unattended",
                    "action": upd,
                }

        if channel_verifier is not None:
            cv_ctx = {
                "account_key": account_key,
                "expected_identity_hint": binding.get("expected_identity_hint", ""),
                "target_ref": target_ref,
                "content_sha256": content_sha256,
                "observed_hwnd": observed_hwnd,
                "observed_domain": observed_domain,
            }
            try:
                cv = channel_verifier(cv_ctx)
            except Exception as exc:
                cv = {"ok": False, "error_code": f"channel_verifier_error:{exc}"}

            id_ok = bool(cv.get("logged_in_identity_ok", False))
            rcpt_ok = bool(cv.get("recipient_anchor_ok", False))
            draft_ok = bool(cv.get("draft_content_hash_ok", False))
            if not (cv.get("ok") and id_ok and rcpt_ok and draft_ok):
                if not id_ok:
                    err_code = str(cv.get("error_code") or "wrong_account_identity")
                elif not rcpt_ok:
                    err_code = str(cv.get("error_code") or "recipient_anchor_mismatch")
                elif not draft_ok:
                    err_code = str(cv.get("error_code") or "draft_content_tampered")
                else:
                    err_code = str(cv.get("error_code") or "channel_triple_verify_failed")
                upd = self.store.update_action_state(
                    action_id,
                    "not_performed",
                    error_code=err_code,
                    meta_update={"channel_verify": cv},
                    now_utc=now,
                )
                return {
                    "ok": False,
                    "dispatched_click": False,
                    "state": "not_performed",
                    "error_code": err_code,
                    "action": upd,
                }

        # Step 2: Capture pre-click snapshot & SYNCHRONOUSLY persist state='dispatching' BEFORE clicking!
        pre_ref = ""
        if pre_snapshot_fn is not None:
            try:
                pre_ref = str(pre_snapshot_fn({"action_id": action_id, "target_ref": target_ref}) or "")
            except Exception as exc:
                upd = self.store.update_action_state(
                    action_id,
                    "not_performed",
                    error_code=f"pre_snapshot_failed:{exc}",
                    now_utc=now,
                )
                return {
                    "ok": False,
                    "dispatched_click": False,
                    "state": "not_performed",
                    "error_code": "pre_snapshot_failed",
                    "action": upd,
                }

        self.store.update_action_state(
            action_id,
            "dispatching",
            pre_evidence_ref=pre_ref,
            now_utc=now,
        )

        # Deterministic fault-injection hook (tests lease hijack right after dispatching persisted, before click!)
        if on_after_dispatching_persisted is not None:
            on_after_dispatching_persisted(self.store.get_action(action_id) or action)

        # Step 3a: FINAL pre-dispatch generation & liveness re-check right before entering driver IPC!
        recheck = self.store.validate_ticket(ticket_id, required_effect="write", now_utc=now)
        owner_ok = True
        if recheck.get("ok"):
            rsurf = recheck["surface"]
            opid = int(rsurf.get("owner_pid") or 0)
            octime = int(rsurf.get("owner_create_time_100ns") or 0) or None
            if opid > 0:
                owner_ok = is_process_alive(opid, octime, create_time_fn=self.create_time_fn)

        if not recheck.get("ok") or not owner_ok or int(recheck["surface"]["generation"]) != gen:
            # Intercepted BEFORE driver IPC was invoked -> provably NOT clicked!
            err = "pre_dispatch_lease_lost"
            upd = self.store.update_action_state(
                action_id,
                "not_performed",
                error_code=err,
                meta_update={"recheck": recheck, "owner_alive": owner_ok},
                now_utc=now,
            )
            return {
                "ok": False,
                "dispatched_click": False,
                "state": "not_performed",
                "error_code": err,
                "action": upd,
            }

        # Step 3b: Issue single-use commit token and invoke the single final driver step
        commit_token = self.tokens.issue(
            action_id=action_id,
            ticket_id=ticket_id,
            generation=gen,
            surface_key=surface["surface_key"],
        )
        try:
            driver_res = final_driver_step(commit_token)
        except Exception as exc:
            # IPC was entered -> NEVER mark not_performed! Must go to unknown!
            upd = self.store.update_action_state(
                action_id,
                "unknown",
                error_code=f"driver_dispatch_exception:{type(exc).__name__}",
                meta_update={"exception": str(exc)},
                now_utc=now,
            )
            return {
                "ok": False,
                "dispatched_click": True,
                "state": "unknown",
                "error_code": "driver_dispatch_exception",
                "action": upd,
            }
        finally:
            self.tokens.revoke(commit_token)

        # Step 3c: Capture post-snapshot and evaluate POSITIVE delivery evidence
        post_ref = ""
        if post_snapshot_fn is not None:
            try:
                post_ref = str(post_snapshot_fn({"action_id": action_id, "driver_res": driver_res}) or "")
            except Exception:
                post_ref = ""

        confirmed = False
        verify_detail: dict[str, Any] = {}
        if delivery_verifier_fn is not None:
            try:
                verify_detail = delivery_verifier_fn(
                    {
                        "action_id": action_id,
                        "target_ref": target_ref,
                        "content_sha256": content_sha256,
                        "driver_res": driver_res,
                        "post_evidence_ref": post_ref,
                    }
                )
                confirmed = bool(verify_detail.get("confirmed"))
            except Exception as exc:
                verify_detail = {"confirmed": False, "error": str(exc)}
                confirmed = False
        else:
            confirmed = bool(driver_res.get("positive_delivery_confirmed"))

        if confirmed:
            upd = self.store.update_action_state(
                action_id,
                "confirmed",
                post_evidence_ref=post_ref,
                error_code="",
                meta_update={"driver_res": driver_res, "delivery_verify": verify_detail},
                now_utc=now,
            )
            cd = self.store.record_cooldown(
                account_key,
                cooldown_seconds=cooldown_seconds,
                action_id=action_id,
                now_utc=now,
            )
            return {
                "ok": True,
                "dispatched_click": True,
                "state": "confirmed",
                "action": upd,
                "cooldown": cd,
            }

        # No positive delivery confirmation -> MUST go to unknown (NEVER not_performed, NEVER auto-retry!)
        upd = self.store.update_action_state(
            action_id,
            "unknown",
            post_evidence_ref=post_ref,
            error_code="delivery_unconfirmed_requires_reconcile",
            meta_update={"driver_res": driver_res, "delivery_verify": verify_detail},
            now_utc=now,
        )
        return {
            "ok": False,
            "dispatched_click": True,
            "state": "unknown",
            "error_code": "delivery_unconfirmed_requires_reconcile",
            "action": upd,
        }

    def reconcile_action(
        self,
        *,
        idempotency_key: str,
        read_ticket_id: str,
        observer_fn: Callable[[dict[str, Any]], dict[str, Any]],
        cooldown_seconds: int = 300,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Read-only reconciliation for unknown actions: positive evidence -> confirmed, else -> unresolved."""
        now = utc_now(now_utc)
        tv = self.store.validate_ticket(read_ticket_id, required_effect="read", now_utc=now)
        if not tv.get("ok"):
            return {"ok": False, "error_code": tv.get("error_code", "invalid_read_ticket"), "detail": tv}

        act = self.store.get_action_by_idempotency_key(idempotency_key)
        if act is None:
            return {"ok": False, "error_code": "action_not_found"}
        if act["state"] == "confirmed":
            return {"ok": True, "state": "confirmed", "already_confirmed": True, "action": act}
        if act["state"] not in ("unknown", "reconciling"):
            return {"ok": False, "error_code": f"cannot_reconcile_state:{act['state']}", "action": act}

        action_id = str(act["action_id"])
        self.store.update_action_state(action_id, "reconciling", now_utc=now)

        try:
            obs = observer_fn(act)
        except Exception as exc:
            obs = {"found_sent_evidence": False, "error": str(exc), "evidence_ref": ""}

        rec_ref = str(obs.get("evidence_ref") or "")
        if bool(obs.get("found_sent_evidence")):
            upd = self.store.update_action_state(
                action_id,
                "confirmed",
                reconcile_evidence_ref=rec_ref,
                error_code="",
                meta_update={"reconcile_obs": obs},
                now_utc=now,
            )
            cd = self.store.record_cooldown(
                act["account_key"],
                cooldown_seconds=cooldown_seconds,
                action_id=action_id,
                now_utc=now,
            )
            return {
                "ok": True,
                "state": "confirmed",
                "action": upd,
                "cooldown": cd,
            }

        # Table 1 iron rule: even if draft text is still in input box, NEVER auto-mark not_performed or resend!
        upd = self.store.update_action_state(
            action_id,
            "unresolved",
            reconcile_evidence_ref=rec_ref,
            error_code="reconcile_no_positive_evidence",
            meta_update={"reconcile_obs": obs},
            now_utc=now,
        )
        return {
            "ok": False,
            "state": "unresolved",
            "requires_human_review": True,
            "error_code": "reconcile_no_positive_evidence",
            "evidence_bundle": {
                "pre_evidence_ref": upd.get("pre_evidence_ref", ""),
                "post_evidence_ref": upd.get("post_evidence_ref", ""),
                "reconcile_evidence_ref": upd.get("reconcile_evidence_ref", ""),
            },
            "action": upd,
        }

    def resolve_unresolved_action(
        self,
        *,
        idempotency_key: str,
        human_decision: str,
        operator: str = "boss",
        note: str = "",
        cooldown_seconds: int = 300,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Explicit human sign-off for unresolved actions: force_mark_not_performed or human_confirmed_sent."""
        now = utc_now(now_utc)
        act = self.store.get_action_by_idempotency_key(idempotency_key)
        if act is None:
            return {"ok": False, "error_code": "action_not_found"}
        if act["state"] != "unresolved":
            return {"ok": False, "error_code": f"action_not_unresolved:{act['state']}", "action": act}

        dec = (human_decision or "").strip().lower()
        if dec == "force_mark_not_performed":
            upd = self.store.update_action_state(
                act["action_id"],
                "not_performed",
                error_code="human_forced_not_performed",
                meta_update={"human_resolution": {"decision": dec, "operator": operator, "note": note, "at_utc": to_iso_utc(now)}},
                now_utc=now,
            )
            return {"ok": True, "state": "not_performed", "action": upd}
        if dec == "human_confirmed_sent":
            upd = self.store.update_action_state(
                act["action_id"],
                "confirmed",
                error_code="",
                meta_update={"human_resolution": {"decision": dec, "operator": operator, "note": note, "at_utc": to_iso_utc(now)}},
                now_utc=now,
            )
            cd = self.store.record_cooldown(
                act["account_key"],
                cooldown_seconds=cooldown_seconds,
                action_id=act["action_id"],
                now_utc=now,
            )
            return {"ok": True, "state": "confirmed", "action": upd, "cooldown": cd}
        return {"ok": False, "error_code": f"unknown_human_decision:{human_decision}"}


def evaluate_pre_tool_use_guard(
    *,
    tool_name: str,
    tool_input: dict[str, Any] | str,
    store: HandsStateStore,
    ticket_id: str = "",
    commit_token: str = "",
    token_registry: CommitTokenRegistry | None = None,
    protected_surface: bool = False,
    env: dict[str, str] | None = None,
    create_time_fn: Callable[[int], int | None] | None = None,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Four-host PreToolUse anti-bypass gate preventing raw click/Enter/script writes outside hands_commit."""
    tname = (tool_name or "").strip().lower()
    if tname in ("hands_acquire", "hands_pulse", "hands_commit", "hands_release", "hands_events"):
        return {"decision": "allow", "reason": "agent_hands_managed_tool"}

    if isinstance(tool_input, dict):
        raw_text = json.dumps(tool_input, ensure_ascii=False)
    else:
        raw_text = str(tool_input or "")
    low_text = raw_text.lower()

    # Always block raw unmanaged wpndatabase.db copy attempts
    if "wpndatabase.db" in low_text and any(k in low_text for k in ("copy-item", "shutil.copy", "copy ", "cp ")):
        return {
            "decision": "block",
            "error_code": "raw_wpndatabase_copy_denied",
            "reason": "Direct file copy of wpndatabase.db is forbidden; use `ahands events poll` (SQLite read-only backup).",
        }

    # Determine if this session/call is operating under a write-protected browser/IM context
    # Context pickup order: explicit ticket_id -> env AHANDS_TICKET -> live active write/prefill surface in state.db
    surface_key = ""
    has_write_context = bool(protected_surface)
    env_map = env if env is not None else os.environ
    eff_ticket_id = str(ticket_id or "").strip() or str(env_map.get("AHANDS_TICKET") or "").strip()
    if eff_ticket_id:
        tkt = store.get_ticket(eff_ticket_id)
        if tkt and tkt["status"] == "active":
            surface_key = str(tkt["surface_key"])
            if tkt["allowed_effect"] in ("write", "prefill"):
                has_write_context = True

    if not has_write_context:
        now = utc_now(now_utc)
        for surf in store.list_surface_leases():
            if surf.get("surface_state") != "active":
                continue
            exp = parse_iso_utc(surf.get("expires_at_utc"))
            if exp is not None and now >= exp:
                continue
            opid = int(surf.get("owner_pid") or 0)
            octime = int(surf.get("owner_create_time_100ns") or 0) or None
            if opid > 0 and not is_process_alive(opid, octime, create_time_fn=create_time_fn):
                continue
            active_tkts = store.list_active_tickets(
                surface_key=str(surf["surface_key"]),
                lease_id=str(surf.get("lease_id") or ""),
                generation=int(surf.get("generation") or 0),
            )
            if any(t.get("allowed_effect") in ("write", "prefill") for t in active_tkts):
                has_write_context = True
                surface_key = str(surf["surface_key"])
                break

    # Detect direct driver invocation (cua-driver / ego-browser / agent-browser / shell wrapper)
    is_driver_tool = any(
        k in tname or k in low_text
        for k in ("cua-driver", "cua_driver", "ego-browser", "agent-browser", "computer", "browser")
    )
    if not (has_write_context and is_driver_tool):
        return {"decision": "allow", "reason": "non_write_or_non_driver_call"}

    # Check if tool call carries a valid hands_commit dispatch token
    if commit_token and token_registry is not None and token_registry.validate(commit_token, surface_key=surface_key):
        return {"decision": "allow", "reason": "valid_hands_commit_token"}

    # Check if the action attempts a final send/click/submit/Enter bypass
    if isinstance(tool_input, dict):
        action_verb = str(tool_input.get("action") or tool_input.get("command") or "").strip().lower()
        key_val = str(tool_input.get("key") or tool_input.get("keys") or "").strip().lower()
        target_label = str(tool_input.get("target") or tool_input.get("label") or tool_input.get("text") or "").strip().lower()
        if action_verb in ("key", "press", "hotkey", "keyboard_press") and key_val in ("enter", "return", "ctrl+enter", "cmd+enter"):
            return {
                "decision": "block",
                "error_code": "bypass_hands_commit_denied",
                "reason": "Direct Enter/Submit keypress on write-protected surface is blocked; route final submission through hands_commit.",
            }
        if action_verb in ("click", "left_click", "tap", "submit") and any(
            w in target_label for w in ("send", "submit", "post", "publish", "发送", "提交", "回复")
        ):
            return {
                "decision": "block",
                "error_code": "bypass_hands_commit_denied",
                "reason": "Direct send/submit click on write-protected surface is blocked; route final submission through hands_commit.",
            }

    for pat in _BYPASS_CLICK_OR_SUBMIT_PATTERNS:
        if pat.search(raw_text):
            return {
                "decision": "block",
                "error_code": "bypass_hands_commit_denied",
                "reason": "Raw script/driver click or Enter submission cannot bypass hands_commit on a write-protected surface.",
            }

    return {"decision": "allow", "reason": "observe_or_prefill_permitted"}


def mark_queue_item_pending_reconcile(
    item: dict[str, Any],
    *,
    action_id: str,
    idempotency_key: str,
    reason: str = "v2_inflight_or_unknown_reconcile_guard",
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Transition a business queue item into `pending_reconcile` with v1 rollback double-send immunity.

    Unmodified v1 queue evaluators treat items as executable whenever (`approved_by` and `approved_at`)
    are present OR `status == 'approved'`. Therefore entering `pending_reconcile` MUST both set
    `status = 'pending_reconcile'` AND archive/strip `approved_by`/`approved_at` so an emergency
    rollback to v1 cannot re-dispatch an in-flight or `unknown` action.
    """
    out = dict(item)
    ts = to_iso_utc(now_utc)
    if out.get("approved_by") and not out.get("v2_prev_approved_by"):
        out["v2_prev_approved_by"] = out.get("approved_by")
    if out.get("approved_at") and not out.get("v2_prev_approved_at"):
        out["v2_prev_approved_at"] = out.get("approved_at")
    out.pop("approved_by", None)
    out.pop("approved_at", None)
    out["status"] = "pending_reconcile"
    out["v2_action_id"] = str(action_id)
    out["v2_idempotency_key"] = str(idempotency_key)
    out["v2_pending_reconcile_at_utc"] = ts
    out["v2_pending_reconcile_reason"] = str(reason)
    return out


def restore_queue_item_after_human_not_performed(
    item: dict[str, Any],
    *,
    operator: str = "boss",
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Re-enable a `pending_reconcile` queue item ONLY after explicit human `force_mark_not_performed`."""
    out = dict(item)
    ts = to_iso_utc(now_utc)
    out["status"] = "approved"
    out["approved_by"] = out.pop("v2_prev_approved_by", None) or operator
    out["approved_at"] = out.pop("v2_prev_approved_at", None) or ts
    out["v2_human_reapproved_by"] = operator
    out["v2_human_reapproved_at_utc"] = ts
    return out

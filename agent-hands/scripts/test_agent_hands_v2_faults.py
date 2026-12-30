"""Comprehensive H1 + H2 fault-injection & chaos test suite for Agent Hands v2.1.

Strictly offline & isolated (temp dirs + AHANDS_HOME only; zero writes to ~/.agent-hands/ or host configs).
"""
from __future__ import annotations

import datetime as dt
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from contextlib import redirect_stdout

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import agent_hands_cli as cli  # noqa: E402
from agent_hands_pkg.commit_gate import (  # noqa: E402
    CommitGate,
    compute_text_sha256,
    evaluate_pre_tool_use_guard,
    verify_agov_sqlite_receipt,
)
from agent_hands_pkg.config import default_config, hands_home_dir  # noqa: E402
from agent_hands_pkg.events_bus import NotificationBus, parse_toast_xml, utc_to_filetime  # noqa: E402
from agent_hands_pkg.fencing import SurfaceFencer  # noqa: E402
from agent_hands_pkg.launcher import close_warm_window  # noqa: E402
from agent_hands_pkg.mcp_server import estimate_schema_tokens, handle_rpc_request  # noqa: E402
from agent_hands_pkg.router import resolve_identity_route  # noqa: E402
from agent_hands_pkg.state_store import HandsStateStore  # noqa: E402
from agent_hands_pkg.win_health import (  # noqa: E402
    WindowsJobObject,
    get_commit_free_info,
    get_process_create_time_100ns,
    is_process_alive,
    to_iso_utc,
    utc_now,
)


def _green_mem() -> dict:
    gib = 1024 ** 3
    return {
        "supported": True,
        "source": "mock",
        "commit_limit_bytes": 64 * gib,
        "commit_free_bytes": 12 * gib,
        "commit_used_bytes": 52 * gib,
        "phys_total_bytes": 32 * gib,
        "phys_avail_bytes": 10 * gib,
    }


def _seed_wa_account(store: HandsStateStore, *, allow_unattended: bool = True) -> dict:
    return store.upsert_account_binding(
        "account:whatsapp:pengbridge",
        provider="ego-lite",
        container_ref="space:1",
        driver="ego-browser",
        surface_key="surface:ego:work",
        expected_identity_hint="pengbridge",
        verified_identity="pengbridge (+86-work)",
        identity_confidence="verified",
        allowed_domains=["web.whatsapp.com", "whatsapp.com"],
        allow_unattended_write=allow_unattended,
    )


class TestSharedBrowserStopHandFencing(unittest.TestCase):
    """Exit Criterion #1: Shared browser stop-hand test + quarantine isolation + real Windows Job Object."""

    def test_clean_fencing_stops_delayed_shared_browser_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HandsStateStore(home_dir=Path(tmp))
            t0 = dt.datetime(2026, 12, 30, 10, 0, 0, tzinfo=dt.timezone.utc)

            # Simulate a shared browser container with named sessions and a delayed async mutation
            shared_state = {
                "alive_pids": {41001: 999001},
                "active_sessions": {"ahands-g1"},
                "open_tabs": {"tab_tmp_1"},
                "mutations": [],
                "delayed_cancelled": False,
            }

            def fake_create_time(pid: int) -> int | None:
                if pid == os.getpid():
                    return 777000
                return shared_state["alive_pids"].get(pid)

            def fake_kill_tree(job_name: str, pids: list[int]) -> dict:
                for p in pids:
                    shared_state["alive_pids"].pop(p, None)
                return {"ok": True, "job_terminated": True, "remaining_pids": []}

            def fake_destroy_session(sess_name: str) -> dict:
                shared_state["active_sessions"].discard(sess_name)
                if sess_name == "ahands-g1":
                    shared_state["delayed_cancelled"] = True
                return {"ok": True, "destroyed": sess_name}

            def fake_close_res(rec: dict) -> dict:
                shared_state["open_tabs"].discard(rec["tab_ref"])
                return {"ok": True, "closed_verified": True}

            def fake_quiesce(surface_key: str, old_gen: int, sess_name: str) -> dict:
                # Attempt delayed mutation from old session; must NOT fire once killed/destroyed!
                if not shared_state["delayed_cancelled"] and sess_name in shared_state["active_sessions"]:
                    shared_state["mutations"].append(f"late_mutation_from_{sess_name}")
                    return {"ok": True, "quiescent": False, "residual_mutation_detected": True}
                return {"ok": True, "quiescent": True, "residual_mutation_detected": False}

            fencer = SurfaceFencer(
                store,
                create_time_fn=fake_create_time,
                terminate_tree_fn=fake_kill_tree,
                destroy_driver_session_fn=fake_destroy_session,
                close_resource_fn=fake_close_res,
                quiesce_probe_fn=fake_quiesce,
                memory_probe_fn=_green_mem,
            )

            # Old task acquires gen=1 and opens a temporary tab
            acq1 = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                allowed_effect="write",
                owner_pid=41001,
                owner_create_time_100ns=999001,
                worker_pids=[41001],
                ttl_seconds=60,
                now_utc=t0,
            )
            self.assertTrue(acq1["ok"])
            self.assertEqual(acq1["lease"]["generation"], 1)
            self.assertEqual(acq1["lease"]["driver_session_name"], "ahands-g1")
            res1 = store.register_managed_resource(
                resource_kind="ego_temp_tab",
                provider="ego-lite",
                tab_ref="tab_tmp_1",
                lease_id=acq1["lease"]["lease_id"],
                generation=1,
                ownership="hands_ephemeral",
                now_utc=t0,
            )

            # Before TTL expires: competing task gets deferred_busy
            busy = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                allowed_effect="read",
                now_utc=t0 + dt.timedelta(seconds=30),
            )
            self.assertFalse(busy["ok"])
            self.assertEqual(busy["error_code"], "deferred_busy")

            # After TTL expires: new task triggers draining_fencing -> kill tree -> destroy session -> reap tab -> quiesce probe -> gen=2!
            acq2 = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                allowed_effect="read",
                now_utc=t0 + dt.timedelta(seconds=65),
            )
            self.assertTrue(acq2["ok"])
            self.assertEqual(acq2["lease"]["generation"], 2)
            self.assertEqual(acq2["lease"]["driver_session_name"], "ahands-g2")
            self.assertEqual(shared_state["mutations"], [])
            self.assertNotIn("ahands-g1", shared_state["active_sessions"])
            self.assertEqual(shared_state["open_tabs"], set())
            self.assertEqual(
                store.list_managed_resources(lease_id=acq1["lease"]["lease_id"])[0]["state"],
                "closed_verified",
            )
            # Late pulse from revoked gen=1 ticket is hard-rejected
            late_pulse = store.pulse_ticket(acq1["ticket"]["ticket_id"], now_utc=t0 + dt.timedelta(seconds=66))
            self.assertFalse(late_pulse["ok"])
            self.assertIn(late_pulse["error_code"], ("stale_or_inactive_ticket", "stale_generation"))

    def test_residual_mutation_quarantines_only_affected_surface_not_independent_surfaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HandsStateStore(home_dir=Path(tmp))
            t0 = dt.datetime(2026, 12, 30, 10, 0, 0, tzinfo=dt.timezone.utc)

            # Shared surface exhibits unstoppable residual async mutation during quiesce probe!
            def unstoppable_quiesce(surface_key: str, old_gen: int, sess_name: str) -> dict:
                if surface_key == "surface:ego:work":
                    return {
                        "ok": True,
                        "quiescent": False,
                        "residual_mutation_detected": True,
                        "error": "delayed_dom_mutation_still_running",
                    }
                return {"ok": True, "quiescent": True, "residual_mutation_detected": False}

            fencer = SurfaceFencer(
                store,
                create_time_fn=lambda pid: 1001 if pid == os.getpid() else None,
                terminate_tree_fn=lambda j, p: {"ok": True, "remaining_pids": []},
                destroy_driver_session_fn=lambda s: {"ok": True},
                quiesce_probe_fn=unstoppable_quiesce,
                memory_probe_fn=_green_mem,
            )

            acq1 = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                owner_pid=99999,
                owner_create_time_100ns=12345,
                ttl_seconds=30,
                now_utc=t0,
            )
            self.assertTrue(acq1["ok"])

            # Next task tries to take over expired surface -> MUST enter quarantined!
            acq2 = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                now_utc=t0 + dt.timedelta(seconds=40),
            )
            self.assertFalse(acq2["ok"])
            self.assertEqual(acq2["error_code"], "surface_quarantined")
            self.assertEqual(store.get_surface_lease("surface:ego:work")["surface_state"], "quarantined")

            # Subsequent attempt fast-fails immediately with surface_quarantined
            acq3 = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                now_utc=t0 + dt.timedelta(seconds=41),
            )
            self.assertFalse(acq3["ok"])
            self.assertEqual(acq3["error_code"], "surface_quarantined")

            # Independent surface (e.g., anonymous headless browser) stays 100% unblocked!
            indep = fencer.acquire_surface(
                "surface:headless:anonymous",
                project_id="foreign-trade",
                now_utc=t0 + dt.timedelta(seconds=41),
            )
            self.assertTrue(indep["ok"])
            self.assertEqual(indep["lease"]["surface_state"], "active")

    @unittest.skipUnless(sys.platform == "win32", "Real Win32 Job Object kernel test runs on Windows")
    def test_real_win32_job_object_terminates_live_subprocess_tree(self) -> None:
        job = WindowsJobObject(name=f"Local\\AgentHandsTestJob_{os.getpid()}_{time.monotonic_ns()}")
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            ctime = get_process_create_time_100ns(proc.pid)
            self.assertIsNotNone(ctime)
            self.assertTrue(is_process_alive(proc.pid, ctime))
            assigned = job.assign_pid(proc.pid)
            self.assertTrue(assigned)
            self.assertGreaterEqual(job.active_process_count(), 1)
            res = job.terminate_and_wait(timeout_s=3.0)
            self.assertTrue(res["ok"])
            self.assertEqual(res["active_processes_remaining"], 0)
            proc.wait(timeout=3.0)
            self.assertFalse(is_process_alive(proc.pid, ctime))
        finally:
            job.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)


class TestDispatchingPreClickRaceAndTampering(unittest.TestCase):
    """Exit Criteria #2 & #3: Pre-dispatch lease hijack race + recipient/draft tampering + anti-bypass."""

    def test_dispatching_persisted_then_lease_reclaimed_before_click_zero_late_clicks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HandsStateStore(home_dir=Path(tmp))
            _seed_wa_account(store, allow_unattended=True)
            t0 = dt.datetime(2026, 12, 30, 10, 0, 0, tzinfo=dt.timezone.utc)

            fencer = SurfaceFencer(
                store,
                create_time_fn=lambda pid: 1000 + pid,
                terminate_tree_fn=lambda j, p: {"ok": True, "remaining_pids": []},
                destroy_driver_session_fn=lambda s: {"ok": True},
                quiesce_probe_fn=lambda sk, g, s: {"ok": True, "quiescent": True, "residual_mutation_detected": False},
                memory_probe_fn=_green_mem,
            )
            acq1 = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                allowed_effect="write",
                owner_pid=101,
                owner_create_time_100ns=1101,
                ttl_seconds=60,
                now_utc=t0,
            )
            self.assertTrue(acq1["ok"])

            gate = CommitGate(
                store,
                receipt_verifier=lambda r, a, t, h: {"ok": r == "agov_rcpt_ok"},
                create_time_fn=lambda pid: 1000 + pid,
            )
            click_calls = []

            def hijack_after_dispatching(action_row: dict) -> None:
                # Verify dispatching IS persisted on disk at this exact instant
                self.assertEqual(action_row["state"], "dispatching")
                # Concurrent task forcefully reclaims surface (draining_fencing -> gen=2)!
                acq2 = fencer.acquire_surface(
                    "surface:ego:work",
                    project_id="foreign-trade",
                    allowed_effect="read",
                    owner_pid=202,
                    owner_create_time_100ns=1202,
                    force_cancel_old=True,
                    now_utc=t0 + dt.timedelta(seconds=5),
                )
                self.assertTrue(acq2["ok"])
                self.assertEqual(acq2["lease"]["generation"], 2)

            res = gate.commit(
                ticket_id=acq1["ticket"]["ticket_id"],
                idempotency_key="ft:L-204:wa:reply:race01",
                project_id="foreign-trade",
                account_key="account:whatsapp:pengbridge",
                target_ref="Alice",
                content_sha256=compute_text_sha256("Hi Alice, quote attached."),
                agov_receipt_id="agov_rcpt_ok",
                observed_hwnd=5555,
                observed_domain="web.whatsapp.com",
                channel_verifier=lambda ctx: {
                    "ok": True,
                    "logged_in_identity_ok": True,
                    "recipient_anchor_ok": True,
                    "draft_content_hash_ok": True,
                },
                pre_snapshot_fn=lambda ctx: "evidence/pre_race01.png",
                on_after_dispatching_persisted=hijack_after_dispatching,
                final_driver_step=lambda tok: click_calls.append(tok) or {"positive_delivery_confirmed": True},
                now_utc=t0 + dt.timedelta(seconds=5),
            )
            self.assertFalse(res["ok"])
            self.assertFalse(res["dispatched_click"])
            self.assertEqual(res["error_code"], "pre_dispatch_lease_lost")
            self.assertEqual(res["state"], "not_performed")
            self.assertEqual(len(click_calls), 0)

    def test_killed_after_dispatching_fencer_marks_stranded_action_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HandsStateStore(home_dir=Path(tmp))
            _seed_wa_account(store, allow_unattended=True)
            t0 = dt.datetime(2026, 12, 30, 10, 0, 0, tzinfo=dt.timezone.utc)
            fencer = SurfaceFencer(
                store,
                create_time_fn=lambda pid: None if pid == 555 else 1000 + pid,
                terminate_tree_fn=lambda j, p: {"ok": True, "remaining_pids": []},
                destroy_driver_session_fn=lambda s: {"ok": True},
                quiesce_probe_fn=lambda sk, g, s: {"ok": True, "quiescent": True, "residual_mutation_detected": False},
                memory_probe_fn=_green_mem,
            )
            acq1 = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                allowed_effect="write",
                owner_pid=555,
                owner_create_time_100ns=1555,
                now_utc=t0,
            )
            # Simulate process killed immediately after Step 2 persisted 'dispatching'
            with store.write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO action_journal (
                        action_id, idempotency_key, project_id, account_key, target_ref,
                        content_sha256, agov_receipt_id, lease_generation, state, pre_evidence_ref,
                        created_at_utc, updated_at_utc
                    ) VALUES ('act_stranded', 'ft:L-900:wa:01', 'foreign-trade', 'account:whatsapp:pengbridge',
                              'Alice', 'abc', 'rcpt', 1, 'dispatching', 'ev/pre.png', ?, ?)
                    """,
                    (to_iso_utc(t0), to_iso_utc(t0)),
                )
            # Next task arrives -> detects dead owner_pid=555 -> fences -> marks stranded dispatching as unknown!
            acq2 = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                allowed_effect="read",
                owner_pid=666,
                owner_create_time_100ns=1666,
                now_utc=t0 + dt.timedelta(seconds=5),
            )
            self.assertTrue(acq2["ok"])
            self.assertEqual(acq2["lease"]["generation"], 2)
            self.assertIn("act_stranded", acq2["fencing_report"]["stranded_actions_marked_unknown"])
            self.assertEqual(store.get_action("act_stranded")["state"], "unknown")

    def test_same_window_same_domain_recipient_switch_and_draft_tampering_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HandsStateStore(home_dir=Path(tmp))
            _seed_wa_account(store, allow_unattended=True)
            t0 = dt.datetime(2026, 12, 30, 10, 0, 0, tzinfo=dt.timezone.utc)
            fencer = SurfaceFencer(store, create_time_fn=lambda pid: 1000 + pid, memory_probe_fn=_green_mem)
            acq = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                allowed_effect="write",
                owner_pid=101,
                owner_create_time_100ns=1101,
                now_utc=t0,
            )
            gate = CommitGate(store, receipt_verifier=lambda r, a, t, h: {"ok": True}, create_time_fn=lambda pid: 1000 + pid)
            approved_text = "Hi Alice, 20 sets FOB Shenzhen $18.50/set."
            approved_hash = compute_text_sha256(approved_text)
            clicks = []

            # Case A: Same window & same domain web.whatsapp.com, but active chat switched Alice -> Bob!
            res_rcpt = gate.commit(
                ticket_id=acq["ticket"]["ticket_id"],
                idempotency_key="ft:L-204:wa:reply:tamper01",
                project_id="foreign-trade",
                account_key="account:whatsapp:pengbridge",
                target_ref="Alice",
                content_sha256=approved_hash,
                agov_receipt_id="rcpt_1",
                observed_hwnd=5555,
                observed_domain="web.whatsapp.com",
                channel_verifier=lambda ctx: {
                    "ok": False,
                    "logged_in_identity_ok": True,
                    "recipient_anchor_ok": False,
                    "draft_content_hash_ok": True,
                    "observed_recipient": "Bob",
                },
                final_driver_step=lambda tok: clicks.append(tok) or {"positive_delivery_confirmed": True},
                now_utc=t0,
            )
            self.assertFalse(res_rcpt["ok"])
            self.assertEqual(res_rcpt["error_code"], "recipient_anchor_mismatch")
            self.assertEqual(res_rcpt["state"], "not_performed")
            self.assertEqual(len(clicks), 0)

            # Case B: Same recipient Alice, but draft text modified after approval!
            res_draft = gate.commit(
                ticket_id=acq["ticket"]["ticket_id"],
                idempotency_key="ft:L-204:wa:reply:tamper01",
                project_id="foreign-trade",
                account_key="account:whatsapp:pengbridge",
                target_ref="Alice",
                content_sha256=approved_hash,
                agov_receipt_id="rcpt_1",
                observed_hwnd=5555,
                observed_domain="web.whatsapp.com",
                channel_verifier=lambda ctx: {
                    "ok": False,
                    "logged_in_identity_ok": True,
                    "recipient_anchor_ok": True,
                    "draft_content_hash_ok": False,
                    "observed_draft_sha256": compute_text_sha256("Free samples for everyone!"),
                },
                final_driver_step=lambda tok: clicks.append(tok) or {"positive_delivery_confirmed": True},
                now_utc=t0 + dt.timedelta(seconds=2),
            )
            self.assertFalse(res_draft["ok"])
            self.assertEqual(res_draft["error_code"], "draft_content_tampered")
            self.assertEqual(res_draft["state"], "not_performed")
            self.assertEqual(len(clicks), 0)

            # Case C: Un-graduated channel denied unattended auto-commit
            store.upsert_account_binding(
                "account:instagram:pengbridge",
                provider="ego-lite",
                container_ref="space:1",
                driver="ego-browser",
                surface_key="surface:ego:work",
                expected_identity_hint="pengbridge",
                allowed_domains=["instagram.com"],
                allow_unattended_write=False,
            )
            res_ungrad = gate.commit(
                ticket_id=acq["ticket"]["ticket_id"],
                idempotency_key="ft:L-205:ig:reply:01",
                project_id="foreign-trade",
                account_key="account:instagram:pengbridge",
                target_ref="buyer_ig",
                content_sha256=approved_hash,
                agov_receipt_id="rcpt_2",
                observed_hwnd=5555,
                observed_domain="instagram.com",
                mode="unattended",
                final_driver_step=lambda tok: clicks.append(tok) or {"positive_delivery_confirmed": True},
                now_utc=t0 + dt.timedelta(seconds=3),
            )
            self.assertFalse(res_ungrad["ok"])
            self.assertEqual(res_ungrad["error_code"], "channel_not_graduated_for_unattended")
            self.assertEqual(len(clicks), 0)

    def test_anti_bypass_pre_tool_use_guard_blocks_raw_click_enter_and_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HandsStateStore(home_dir=Path(tmp))
            fencer = SurfaceFencer(store, create_time_fn=lambda pid: 1000 + pid, memory_probe_fn=_green_mem)
            acq = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                allowed_effect="write",
                owner_pid=101,
                owner_create_time_100ns=1101,
            )
            tid = acq["ticket"]["ticket_id"]
            gate = CommitGate(store)

            # 1. Raw cua-driver send click -> BLOCKED
            b1 = evaluate_pre_tool_use_guard(
                tool_name="cua-driver:computer",
                tool_input={"action": "click", "target": "Send message button"},
                store=store,
                ticket_id=tid,
                token_registry=gate.tokens,
            )
            self.assertEqual(b1["decision"], "block")
            self.assertEqual(b1["error_code"], "bypass_hands_commit_denied")

            # 2. Raw Enter keypress -> BLOCKED
            b2 = evaluate_pre_tool_use_guard(
                tool_name="cua-driver:computer",
                tool_input={"action": "key", "key": "Enter"},
                store=store,
                ticket_id=tid,
                token_registry=gate.tokens,
            )
            self.assertEqual(b2["decision"], "block")

            # 3. Raw ego-browser nodejs script calling .click() or Enter -> BLOCKED
            b3 = evaluate_pre_tool_use_guard(
                tool_name="run_command",
                tool_input={"CommandLine": 'ego-browser nodejs -e "await page.keyboard.press(\'Enter\')"'},
                store=store,
                ticket_id=tid,
                token_registry=gate.tokens,
            )
            self.assertEqual(b3["decision"], "block")

            # 4. Raw wpndatabase.db shutil.copy -> BLOCKED
            b4 = evaluate_pre_tool_use_guard(
                tool_name="run_command",
                tool_input={"CommandLine": "Copy-Item wpndatabase.db temp.db"},
                store=store,
            )
            self.assertEqual(b4["decision"], "block")
            self.assertEqual(b4["error_code"], "raw_wpndatabase_copy_denied")

            # 5. Read-only observe & prefill typing -> ALLOWED
            ok_obs = evaluate_pre_tool_use_guard(
                tool_name="cua-driver:browser",
                tool_input={"action": "snapshot", "target": "chat_pane"},
                store=store,
                ticket_id=tid,
                token_registry=gate.tokens,
            )
            self.assertEqual(ok_obs["decision"], "allow")

            # 6. Genuine hands_commit internal token -> ALLOWED, then revoked
            tok = gate.tokens.issue(action_id="act_1", ticket_id=tid, generation=1, surface_key="surface:ego:work")
            ok_tok = evaluate_pre_tool_use_guard(
                tool_name="cua-driver:computer",
                tool_input={"action": "key", "key": "Enter"},
                store=store,
                ticket_id=tid,
                commit_token=tok,
                token_registry=gate.tokens,
            )
            self.assertEqual(ok_tok["decision"], "allow")
            gate.tokens.revoke(tok)
            b_revoked = evaluate_pre_tool_use_guard(
                tool_name="cua-driver:computer",
                tool_input={"action": "key", "key": "Enter"},
                store=store,
                ticket_id=tid,
                commit_token=tok,
                token_registry=gate.tokens,
            )
            self.assertEqual(b_revoked["decision"], "block")


class TestDualCrashRecoveryToProjectLedger(unittest.TestCase):
    """Exit Criterion #4: Crash-after-click unknown reconcile + Hands-confirmed/project-unrecorded recovery."""

    def test_crash_after_click_unknown_reconcile_branch_b1_and_b2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HandsStateStore(home_dir=Path(tmp))
            _seed_wa_account(store, allow_unattended=True)
            t0 = dt.datetime(2026, 12, 30, 10, 0, 0, tzinfo=dt.timezone.utc)
            fencer = SurfaceFencer(store, create_time_fn=lambda pid: 1000 + pid, memory_probe_fn=_green_mem)
            acq_w = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                allowed_effect="write",
                owner_pid=101,
                owner_create_time_100ns=1101,
                now_utc=t0,
            )
            gate = CommitGate(store, receipt_verifier=lambda r, a, t, h: {"ok": True}, create_time_fn=lambda pid: 1000 + pid)
            project_ledger: dict[str, dict] = {}
            clicks = 0

            def crash_after_send(_tok: str) -> dict:
                nonlocal clicks
                clicks += 1
                raise ConnectionResetError("driver IPC dropped 1ms after click")

            key_b1 = "ft:L-204:wa:reply:b1"
            h_b1 = compute_text_sha256("Quote for Alice")
            r_crash = gate.commit(
                ticket_id=acq_w["ticket"]["ticket_id"],
                idempotency_key=key_b1,
                project_id="foreign-trade",
                account_key="account:whatsapp:pengbridge",
                target_ref="Alice",
                content_sha256=h_b1,
                agov_receipt_id="rcpt_b1",
                observed_domain="web.whatsapp.com",
                channel_verifier=lambda ctx: {
                    "ok": True,
                    "logged_in_identity_ok": True,
                    "recipient_anchor_ok": True,
                    "draft_content_hash_ok": True,
                },
                pre_snapshot_fn=lambda ctx: "ev/pre_b1.png",
                final_driver_step=crash_after_send,
                now_utc=t0,
            )
            self.assertFalse(r_crash["ok"])
            self.assertEqual(r_crash["state"], "unknown")
            self.assertEqual(clicks, 1)

            # Blind retry MUST be hard-blocked (0 extra clicks!)
            r_retry = gate.commit(
                ticket_id=acq_w["ticket"]["ticket_id"],
                idempotency_key=key_b1,
                project_id="foreign-trade",
                account_key="account:whatsapp:pengbridge",
                target_ref="Alice",
                content_sha256=h_b1,
                agov_receipt_id="rcpt_b1",
                observed_domain="web.whatsapp.com",
                final_driver_step=lambda tok: {"positive_delivery_confirmed": True},
                now_utc=t0 + dt.timedelta(seconds=5),
            )
            self.assertFalse(r_retry["ok"])
            self.assertEqual(r_retry["error_code"], "blocked_requires_reconcile")
            self.assertEqual(clicks, 1)

            # Release write lease, acquire fresh read ticket, run reconcile Branch B1 (sent bubble found!)
            fencer.release_ticket_with_cleanup(acq_w["ticket"]["ticket_id"], now_utc=t0 + dt.timedelta(seconds=6))
            acq_r = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                allowed_effect="read",
                owner_pid=102,
                owner_create_time_100ns=1102,
                now_utc=t0 + dt.timedelta(seconds=10),
            )
            rec_b1 = gate.reconcile_action(
                idempotency_key=key_b1,
                read_ticket_id=acq_r["ticket"]["ticket_id"],
                observer_fn=lambda act: {"found_sent_evidence": True, "evidence_ref": "ev/rec_b1.png"},
                cooldown_seconds=300,
                now_utc=t0 + dt.timedelta(seconds=12),
            )
            self.assertTrue(rec_b1["ok"])
            self.assertEqual(rec_b1["state"], "confirmed")
            project_ledger[key_b1] = {"action_id": rec_b1["action"]["action_id"], "status": "sent"}
            self.assertEqual(clicks, 1)
            self.assertTrue(store.check_cooldown("account:whatsapp:pengbridge", now_utc=t0 + dt.timedelta(seconds=20))["in_cooldown"])

            # Branch B2: Unconfirmed delivery + reconcile sees draft STILL in box -> MUST go unresolved (NEVER auto-resend!)
            fencer.release_ticket_with_cleanup(acq_r["ticket"]["ticket_id"], now_utc=t0 + dt.timedelta(seconds=15))
            acq_w2 = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                allowed_effect="write",
                owner_pid=103,
                owner_create_time_100ns=1103,
                now_utc=t0 + dt.timedelta(seconds=20),
            )
            key_b2 = "ft:L-204:wa:reply:b2"
            r_unconf = gate.commit(
                ticket_id=acq_w2["ticket"]["ticket_id"],
                idempotency_key=key_b2,
                project_id="foreign-trade",
                account_key="account:whatsapp:pengbridge",
                target_ref="Alice",
                content_sha256=compute_text_sha256("Followup 2"),
                agov_receipt_id="rcpt_b2",
                observed_domain="web.whatsapp.com",
                channel_verifier=lambda ctx: {
                    "ok": True,
                    "logged_in_identity_ok": True,
                    "recipient_anchor_ok": True,
                    "draft_content_hash_ok": True,
                },
                pre_snapshot_fn=lambda ctx: "ev/pre_b2.png",
                post_snapshot_fn=lambda ctx: "ev/post_b2.png",
                final_driver_step=lambda tok: {"clicked": True},
                delivery_verifier_fn=lambda ctx: {"confirmed": False, "draft_still_visible": True},
                now_utc=t0 + dt.timedelta(seconds=20),
            )
            self.assertFalse(r_unconf["ok"])
            self.assertEqual(r_unconf["state"], "unknown")

            rec_b2 = gate.reconcile_action(
                idempotency_key=key_b2,
                read_ticket_id=acq_w2["ticket"]["ticket_id"],
                observer_fn=lambda act: {"found_sent_evidence": False, "draft_still_present": True, "evidence_ref": "ev/rec_b2.png"},
                now_utc=t0 + dt.timedelta(seconds=25),
            )
            self.assertFalse(rec_b2["ok"])
            self.assertEqual(rec_b2["state"], "unresolved")
            self.assertTrue(rec_b2["requires_human_review"])
            self.assertEqual(rec_b2["evidence_bundle"]["pre_evidence_ref"], "ev/pre_b2.png")
            self.assertEqual(rec_b2["evidence_bundle"]["reconcile_evidence_ref"], "ev/rec_b2.png")

            # Human explicitly signs off force_mark_not_performed -> transitions cleanly to not_performed
            human_res = gate.resolve_unresolved_action(
                idempotency_key=key_b2,
                human_decision="force_mark_not_performed",
                operator="jack",
                note="Confirmed in WhatsApp chat not sent",
                now_utc=t0 + dt.timedelta(seconds=40),
            )
            self.assertTrue(human_res["ok"])
            self.assertEqual(human_res["state"], "not_performed")

    def test_hands_confirmed_but_project_crashed_before_recording_recovers_with_zero_clicks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HandsStateStore(home_dir=Path(tmp))
            _seed_wa_account(store, allow_unattended=True)
            t0 = dt.datetime(2026, 12, 30, 10, 0, 0, tzinfo=dt.timezone.utc)
            fencer = SurfaceFencer(store, create_time_fn=lambda pid: 1000 + pid, memory_probe_fn=_green_mem)
            acq = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                allowed_effect="write",
                owner_pid=101,
                owner_create_time_100ns=1101,
                now_utc=t0,
            )
            gate = CommitGate(store, receipt_verifier=lambda r, a, t, h: {"ok": True}, create_time_fn=lambda pid: 1000 + pid)
            clicks = 0
            project_outreach_db: dict[str, dict] = {}
            idem_key = "ft:L-301:wa:reply:01"
            content_hash = compute_text_sha256("Confirmed reply body")

            def real_click(_tok: str) -> dict:
                nonlocal clicks
                clicks += 1
                return {"positive_delivery_confirmed": True}

            # Attempt 1: Hands commits & confirms, THEN project crashes BEFORE writing project_outreach_db!
            r1 = gate.commit(
                ticket_id=acq["ticket"]["ticket_id"],
                idempotency_key=idem_key,
                project_id="foreign-trade",
                account_key="account:whatsapp:pengbridge",
                target_ref="Alice",
                content_sha256=content_hash,
                agov_receipt_id="rcpt_301",
                observed_domain="web.whatsapp.com",
                channel_verifier=lambda ctx: {
                    "ok": True,
                    "logged_in_identity_ok": True,
                    "recipient_anchor_ok": True,
                    "draft_content_hash_ok": True,
                },
                final_driver_step=real_click,
                cooldown_seconds=300,
                now_utc=t0,
            )
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["state"], "confirmed")
            self.assertEqual(clicks, 1)
            # Simulate project crash before project_outreach_db update (remains empty!)
            self.assertNotIn(idem_key, project_outreach_db)

            # Attempt 2: Project restarts and replays SAME idempotency_key -> Hands returns original confirmed receipt with 0 clicks!
            r2 = gate.commit(
                ticket_id=acq["ticket"]["ticket_id"],
                idempotency_key=idem_key,
                project_id="foreign-trade",
                account_key="account:whatsapp:pengbridge",
                target_ref="Alice",
                content_sha256=content_hash,
                agov_receipt_id="rcpt_301",
                observed_domain="web.whatsapp.com",
                final_driver_step=real_click,
                now_utc=t0 + dt.timedelta(seconds=30),
            )
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["already_confirmed"])
            self.assertFalse(r2["dispatched_click"])
            self.assertEqual(r2["action"]["action_id"], r1["action"]["action_id"])
            self.assertEqual(clicks, 1)

            # Project backfills its own ledger using returned action_id & cooldown
            project_outreach_db[idem_key] = {
                "action_id": r2["action"]["action_id"],
                "in_cooldown": r2["cooldown"]["in_cooldown"],
            }
            self.assertTrue(project_outreach_db[idem_key]["in_cooldown"])

            # Attempt 3: Same idempotency_key with DIFFERENT content hash -> idempotency_conflict!
            r_conflict = gate.commit(
                ticket_id=acq["ticket"]["ticket_id"],
                idempotency_key=idem_key,
                project_id="foreign-trade",
                account_key="account:whatsapp:pengbridge",
                target_ref="Alice",
                content_sha256=compute_text_sha256("Different body!"),
                agov_receipt_id="rcpt_301",
                observed_domain="web.whatsapp.com",
                final_driver_step=real_click,
                now_utc=t0 + dt.timedelta(seconds=35),
            )
            self.assertFalse(r_conflict["ok"])
            self.assertEqual(r_conflict["error_code"], "idempotency_conflict")
            self.assertEqual(clicks, 1)


class TestUnmanagedWindowAndGovernanceInvariants(unittest.TestCase):
    """Exit Criterion #5 + parent/child tickets + account cutover + CommitFree + agov receipt + MCP budget."""

    def test_unmanaged_personal_window_close_100pct_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HandsStateStore(home_dir=Path(tmp))
            closed_hwnds: list[int] = []

            def fake_win_close(h: int) -> dict:
                closed_hwnds.append(h)
                return {"posted": True, "closed_verified": True, "class_name": "Chrome_WidgetWin_1"}

            # Register ONLY Hands-managed window 2002; personal window 1001 is NOT registered!
            store.register_managed_resource(
                resource_kind="browser_window",
                provider="chrome:Default",
                hwnd=2002,
                ownership="hands_work_window",
            )

            # Personal window 1001 -> PermissionError, 0 OS close calls!
            with self.assertRaises(PermissionError):
                close_warm_window(1001, os_name="windows", win_close_fn=fake_win_close, store=store, require_managed=True)
            self.assertEqual(closed_hwnds, [])

            # Managed window 2002 -> closes cleanly and marks closed_verified!
            res = close_warm_window(2002, os_name="windows", win_close_fn=fake_win_close, store=store, require_managed=True)
            self.assertTrue(res["ok"])
            self.assertTrue(res["closed_verified"])
            self.assertEqual(res["state"], "closed_verified")
            self.assertEqual(closed_hwnds, [2002])

            # Handed-off human gate window 3003 -> protected from auto-close!
            store.register_managed_resource(
                resource_kind="browser_window",
                provider="chrome:Default",
                hwnd=3003,
                ownership="handed_off_to_human",
            )
            with self.assertRaises(PermissionError):
                close_warm_window(3003, os_name="windows", win_close_fn=fake_win_close, store=store, require_managed=True)
            self.assertEqual(closed_hwnds, [2002])

    def test_parent_child_delegated_ticket_never_releases_parent_lease_and_cooldown_decoupled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HandsStateStore(home_dir=Path(tmp))
            fencer = SurfaceFencer(store, create_time_fn=lambda pid: 1000 + pid, memory_probe_fn=_green_mem)
            acq = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                allowed_effect="write",
                owner_pid=101,
                owner_create_time_100ns=1101,
            )
            parent_tid = acq["ticket"]["ticket_id"]

            # Delegate read child ticket (no effect escalation allowed!)
            esc = store.delegate_ticket(parent_tid, allowed_effect="write")
            self.assertTrue(esc["ok"])
            child_read = store.delegate_ticket(parent_tid, allowed_effect="read")
            self.assertTrue(child_read["ok"])
            bad_esc = store.delegate_ticket(child_read["ticket"]["ticket_id"], allowed_effect="write")
            self.assertFalse(bad_esc["ok"])
            self.assertEqual(bad_esc["error_code"], "effect_escalation_denied")

            # Child releases its ticket -> parent surface lease MUST stay active!
            rel_child = fencer.release_ticket_with_cleanup(child_read["ticket"]["ticket_id"])
            self.assertTrue(rel_child["ok"])
            self.assertFalse(rel_child["surface_released"])
            self.assertEqual(store.get_surface_lease("surface:ego:work")["surface_state"], "active")
            self.assertTrue(store.validate_ticket(parent_tid, required_effect="write")["ok"])

            # Record a 300s channel cooldown, then release parent lease -> surface is FREE for read scans during cooldown!
            store.record_cooldown("account:whatsapp:pengbridge", cooldown_seconds=300, action_id="act_cd1")
            rel_parent = fencer.release_ticket_with_cleanup(parent_tid)
            self.assertTrue(rel_parent["surface_released"])
            self.assertTrue(store.check_cooldown("account:whatsapp:pengbridge")["in_cooldown"])
            read_acq = fencer.acquire_surface("surface:ego:work", project_id="foreign-trade", allowed_effect="read")
            self.assertTrue(read_acq["ok"])

    def test_account_cutover_and_rollback_preserve_action_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HandsStateStore(home_dir=Path(tmp))
            _seed_wa_account(store, allow_unattended=True)

            # Seed a confirmed action under account:whatsapp:pengbridge
            with store.write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO action_journal (
                        action_id, idempotency_key, project_id, account_key, target_ref,
                        content_sha256, agov_receipt_id, lease_generation, state, created_at_utc, updated_at_utc
                    ) VALUES ('act_hist_1', 'ft:L-1:wa:01', 'foreign-trade', 'account:whatsapp:pengbridge', 'Alice', 'h1', 'r1', 1, 'confirmed', ?, ?)
                    """,
                    (to_iso_utc(), to_iso_utc()),
                )

            # Step 1: Begin cutover -> draining_for_switch
            s1 = store.begin_account_cutover("account:whatsapp:pengbridge")
            self.assertTrue(s1["ok"])
            self.assertTrue(s1["drained"])

            # Wrong target identity -> rejected!
            bad_id = store.complete_account_cutover(
                "account:whatsapp:pengbridge",
                new_provider="chrome-profile",
                new_container_ref="Profile_Work",
                new_driver="cua-driver",
                new_surface_key="surface:chrome:Profile_Work",
                observed_identity="personal_wrong_account",
            )
            self.assertFalse(bad_id["ok"])
            self.assertEqual(bad_id["error_code"], "target_identity_mismatch")

            # Correct target identity -> cutover succeeds!
            ok_cut = store.complete_account_cutover(
                "account:whatsapp:pengbridge",
                new_provider="chrome-profile",
                new_container_ref="Profile_Work",
                new_driver="cua-driver",
                new_surface_key="surface:chrome:Profile_Work",
                observed_identity="pengbridge (+86-work)",
            )
            self.assertTrue(ok_cut["ok"])
            self.assertEqual(ok_cut["binding"]["provider"], "chrome-profile")

            # Rollback back to ego-lite -> succeeds AND original action_journal remains intact!
            rb = store.rollback_account_cutover(
                "account:whatsapp:pengbridge",
                observed_origin_identity="pengbridge (+86-work)",
            )
            self.assertTrue(rb["ok"])
            self.assertEqual(rb["binding"]["provider"], "ego-lite")
            self.assertEqual(store.get_action_by_idempotency_key("ft:L-1:wa:01")["state"], "confirmed")

    def test_commit_free_watermarks_agov_receipt_and_mcp_schema_budget(self) -> None:
        gib = 1024 ** 3
        red = get_commit_free_info(
            memory_probe_fn=lambda: {
                "supported": True,
                "commit_limit_bytes": 64 * gib,
                "commit_free_bytes": int(1.5 * gib),
                "commit_used_bytes": int(62.5 * gib),
            }
        )
        self.assertEqual(red["level"], "red")
        self.assertFalse(red["allow_new_chromium"])

        # Anonymous route degrades to web-gateway on red CommitFree
        rt = resolve_identity_route(
            "anonymous",
            effect="read",
            mode="unattended",
            config=default_config(),
            probe={"cli_tools": {"agent-browser": "/mock/ab"}, "system_browsers": {"chrome": "/mock/chrome"}},
            memory_probe_fn=lambda: {
                "supported": True,
                "commit_limit_bytes": 64 * gib,
                "commit_free_bytes": int(1.2 * gib),
                "commit_used_bytes": int(62.8 * gib),
            },
        )
        self.assertEqual(rt["status"], "degraded_low_commit")
        self.assertEqual(rt["provider"], "web-gateway")

        # user_daily unattended write denied
        ud = resolve_identity_route("user_daily", effect="write", mode="unattended", config=default_config())
        self.assertFalse(ud["allowed"])
        self.assertEqual(ud["error_code"], "user_daily_unattended_write_denied")

        # Verify agov SQLite receipt gate integration
        with tempfile.TemporaryDirectory() as tmp:
            agov_db = Path(tmp) / "receipts.db"
            conn = sqlite3.connect(str(agov_db))
            conn.execute(
                """
                CREATE TABLE capability_receipts (
                    receipt_id TEXT PRIMARY KEY, gate_kind TEXT, subject_key TEXT,
                    content_hash TEXT, verdict TEXT, expires_at_utc TEXT
                )
                """
            )
            h = compute_text_sha256("approved payload")
            exp = to_iso_utc(utc_now() + dt.timedelta(hours=1))
            conn.execute(
                "INSERT INTO capability_receipts VALUES ('rcpt_valid', 'whatsapp_reply', 'L-204', ?, 'pass', ?)",
                (h, exp),
            )
            conn.commit()
            conn.close()
            self.assertTrue(verify_agov_sqlite_receipt(agov_db, receipt_id="rcpt_valid", content_sha256=h, subject_key="L-204")["ok"])
            self.assertFalse(verify_agov_sqlite_receipt(agov_db, receipt_id="rcpt_valid", content_sha256="wrong", subject_key="L-204")["ok"])

            # Verify MCP schema token budget <= 600 tokens & JSON-RPC round-trip
            self.assertLessEqual(estimate_schema_tokens(), 600)
            init_resp = handle_rpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, home_dir=Path(tmp))
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "agent-hands")
            list_resp = handle_rpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, home_dir=Path(tmp))
            self.assertEqual(len(list_resp["result"]["tools"]), 5)


class TestShadowNotificationBus(unittest.TestCase):
    """Exit Criterion #6 (H2): Lock-free wpndatabase.db backup, Persist-Then-ACK replay & gap detection."""

    def _create_mock_wpn_db(self, db_path: Path, rows: list[tuple[int, int, bytes, str]]) -> None:
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("CREATE TABLE NotificationHandler (RecordId INTEGER PRIMARY KEY, PrimaryId TEXT)")
        conn.execute(
            "CREATE TABLE Notification (Id INTEGER PRIMARY KEY, HandlerId INTEGER, Type TEXT, ArrivalTime INTEGER, Payload BLOB)"
        )
        handlers: dict[str, int] = {}
        next_hid = 1
        for nid, aft, payload, pid in rows:
            if pid not in handlers:
                handlers[pid] = next_hid
                conn.execute("INSERT INTO NotificationHandler VALUES (?, ?)", (next_hid, pid))
                next_hid += 1
            conn.execute(
                "INSERT INTO Notification VALUES (?, ?, 'toast', ?, ?)",
                (nid, handlers[pid], aft, payload),
            )
        conn.commit()
        conn.close()

    def test_lock_free_backup_under_active_writer_persist_then_ack_and_gap_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            wpn_db = tmp_p / "wpndatabase.db"
            t0 = dt.datetime(2026, 12, 30, 10, 0, 0, tzinfo=dt.timezone.utc)
            ft1 = utc_to_filetime(t0 - dt.timedelta(seconds=30))
            ft2 = utc_to_filetime(t0 - dt.timedelta(seconds=10))
            ft_noise = utc_to_filetime(t0 - dt.timedelta(seconds=5))

            wa_xml = (
                b'<toast launch="https://web.whatsapp.com/"><visual><binding template="ToastGeneric">'
                b'<text>Alice Buyer</text><text>Can you quote 50 sets?</text>'
                b'<text placement="attribution">web.whatsapp.com</text>'
                b"</binding></visual></toast>"
            )
            ali_xml = (
                b'<toast launch="https://air.1688.com/"><visual><binding template="ToastGeneric">'
                b'<text>Foshan Factory</text><text>CAD drawing attached</text>'
                b'<text placement="attribution">air.1688.com</text>'
                b"</binding></visual></toast>"
            )
            noise_xml = (
                '<toast launch="https://instagram.com/"><visual><binding template="ToastGeneric">'
                '<text>Instagram</text><text>你有未读通知。</text>'
                '<text placement="attribution">instagram.com</text>'
                "</binding></visual></toast>"
            ).encode("utf-8")

            self._create_mock_wpn_db(
                wpn_db,
                [
                    (1, ft1, wa_xml, "Ego.Browser.App"),
                    (2, ft2, ali_xml, "Chrome"),
                    (3, ft_noise, noise_xml, "Chrome"),
                ],
            )

            # Hold an active WAL writer transaction open on wpndatabase.db while NotificationBus reads it!
            writer_conn = sqlite3.connect(str(wpn_db), timeout=5.0, isolation_level=None)
            writer_conn.execute("BEGIN IMMEDIATE;")
            try:
                boot_box = [1700000000]
                store = HandsStateStore(home_dir=tmp_p / "shadow_home")
                bus = NotificationBus(
                    store=store,
                    wpn_db_path=wpn_db,
                    boot_epoch_fn=lambda: boot_box[0],
                )

                # Consumer 1 polls -> gets 2 business events (noise filtered!), ZERO lock errors!
                p1 = bus.poll_events("foreign-trade", now_utc=t0)
                self.assertTrue(p1["ok"])
                self.assertEqual(p1["ingest"]["lock_errors"], 0)
                self.assertEqual(p1["count"], 2)
                self.assertEqual([e["channel"] for e in p1["events"]], ["whatsapp", "1688_wangwang"])
                self.assertFalse(p1["gap_detected"])

                # Simulate Consumer 1 crashing BEFORE calling ack_events -> next poll replays SAME 2 events!
                p1_replay = bus.poll_events("foreign-trade", now_utc=t0 + dt.timedelta(seconds=15))
                self.assertEqual(p1_replay["count"], 2)
                self.assertEqual(
                    [e["event_id"] for e in p1_replay["events"]],
                    [e["event_id"] for e in p1["events"]],
                )

                # Consumer 1 persists & ACKs first event only -> second event still replays!
                ev_ids = [e["event_id"] for e in p1["events"]]
                ack_partial = bus.ack_events("foreign-trade", [ev_ids[0]], now_utc=t0 + dt.timedelta(seconds=16))
                self.assertEqual(ack_partial["acked_new"], 1)
                p1_rem = bus.poll_events("foreign-trade", now_utc=t0 + dt.timedelta(seconds=20))
                self.assertEqual([e["event_id"] for e in p1_rem["events"]], [ev_ids[1]])

                # Consumer 1 ACKs remaining -> 0 pending!
                bus.ack_events("foreign-trade", [ev_ids[1]], now_utc=t0 + dt.timedelta(seconds=21))
                p1_empty = bus.poll_events("foreign-trade", now_utc=t0 + dt.timedelta(seconds=25))
                self.assertEqual(p1_empty["count"], 0)

                # Consumer 2 (second-project) independently receives both events!
                p2 = bus.poll_events("second-project", now_utc=t0 + dt.timedelta(seconds=26))
                self.assertEqual(p2["count"], 2)

                # Simulate OS reboot -> gap_detected=True + backfill_recommended=True!
                boot_box[0] = 1700050000
                p_reboot = bus.poll_events("foreign-trade", now_utc=t0 + dt.timedelta(seconds=40))
                self.assertTrue(p_reboot["gap_detected"])
                self.assertTrue(p_reboot["backfill_recommended"])
                self.assertIn("os_reboot_detected", p_reboot["gap_reasons"])

                # Clearing gap via ack resets flag; simulate poll interval exceeded (> 1800s) -> gap_detected=True!
                bus.ack_events("foreign-trade", [], clear_gap=True, now_utc=t0 + dt.timedelta(seconds=45))
                p_stale = bus.poll_events("foreign-trade", now_utc=t0 + dt.timedelta(seconds=2500))
                self.assertTrue(p_stale["gap_detected"])
                self.assertIn("poll_interval_exceeded", p_stale["gap_reasons"])
            finally:
                writer_conn.execute("ROLLBACK;")
                writer_conn.close()

            # Simulate wpndatabase history reset/truncation -> gap_detected=True!
            wpn_db.unlink()
            for suf in ("-wal", "-shm"):
                p = Path(f"{wpn_db}{suf}")
                if p.exists():
                    p.unlink()
            ft_older = utc_to_filetime(t0 - dt.timedelta(hours=2))
            self._create_mock_wpn_db(wpn_db, [(99, ft_older, wa_xml, "Ego.Browser.App")])
            p_trunc = bus.poll_events("second-project", now_utc=t0 + dt.timedelta(seconds=50))
            self.assertTrue(p_trunc["gap_detected"])
            self.assertIn("wpndatabase_reset_or_recreated", p_trunc["gap_reasons"])

    def test_ahands_home_env_and_cli_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_env = os.environ.get("AHANDS_HOME")
            os.environ["AHANDS_HOME"] = tmp
            try:
                self.assertEqual(hands_home_dir(), Path(tmp))
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli.main(["lease", "acquire", "--surface", "surface:test:1", "--project-id", "p1", "--json"])
                self.assertEqual(rc, 0)
                out = json.loads(buf.getvalue())
                self.assertTrue(out["ok"])
                tid = out["ticket"]["ticket_id"]

                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = cli.main(["lease", "release", "--ticket-id", tid, "--json"])
                self.assertEqual(rc2, 0)
                self.assertTrue(json.loads(buf2.getvalue())["surface_released"])
            finally:
                if old_env is None:
                    os.environ.pop("AHANDS_HOME", None)
                else:
                    os.environ["AHANDS_HOME"] = old_env

    def test_malformed_toast_xml_tolerance(self) -> None:
        parsed = parse_toast_xml(b'<toast launch="https://web.whatsapp.com/"><text>Alice</text><text>Hi\x00there')
        self.assertEqual(parsed["launch_origin"], "web.whatsapp.com")
        self.assertEqual(parsed["title"], "Alice")

    def test_shadow_bus_zero_winerror33_under_byte_range_lock_vs_raw_copy(self) -> None:
        """Compare shadow SQLite online backup vs bare shutil.copy2 when -shm has a Windows byte-range lock."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            wpn_db = tmp_p / "wpndatabase.db"
            t0 = dt.datetime(2026, 12, 30, 10, 0, 0, tzinfo=dt.timezone.utc)
            ft1 = utc_to_filetime(t0 - dt.timedelta(seconds=20))
            wa_xml = (
                b'<toast launch="https://web.whatsapp.com/"><visual><binding template="ToastGeneric">'
                b'<text>Buyer Z</text><text>Need 100 pcs quote</text>'
                b'<text placement="attribution">web.whatsapp.com</text>'
                b"</binding></visual></toast>"
            )
            self._create_mock_wpn_db(wpn_db, [(10, ft1, wa_xml, "egolite")])

            # Hold an active WAL reader/writer connection so -wal and -shm exist
            holder = sqlite3.connect(str(wpn_db), timeout=5.0)
            holder.execute("SELECT COUNT(*) FROM Notification").fetchall()

            shm_file = Path(f"{wpn_db}-shm")
            locked_fh = None
            raw_copy_hit_lock_err = False
            try:
                if sys.platform == "win32" and shm_file.is_file():
                    import msvcrt

                    locked_fh = open(shm_file, "r+b")
                    msvcrt.locking(locked_fh.fileno(), msvcrt.LK_NBLCK, 128)
                    # Demonstrate raw shutil.copy2 on locked -shm triggers WinError 33!
                    import shutil

                    try:
                        shutil.copy2(shm_file, tmp_p / "raw_copy.shm")
                    except OSError:
                        raw_copy_hit_lock_err = True

                # Shadow NotificationBus uses SQLite online backup -> 0 lock errors & captures event!
                store = HandsStateStore(home_dir=tmp_p / "shadow_lock_home")
                bus = NotificationBus(store=store, wpn_db_path=wpn_db)
                res = bus.poll_events("foreign-trade", now_utc=t0)
                self.assertTrue(res["ok"])
                self.assertEqual(res["ingest"]["lock_errors"], 0)
                self.assertEqual(res["count"], 1)
                self.assertEqual(res["events"][0]["channel"], "whatsapp")
                if sys.platform == "win32" and locked_fh is not None:
                    self.assertTrue(raw_copy_hit_lock_err)
            finally:
                if locked_fh is not None:
                    try:
                        import msvcrt

                        locked_fh.seek(0)
                        msvcrt.locking(locked_fh.fileno(), msvcrt.LK_UNLCK, 128)
                    except OSError:
                        pass
                    locked_fh.close()
                holder.close()

    def test_human_handoff_resume_reverification_and_quarantine_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HandsStateStore(home_dir=Path(tmp))
            _seed_wa_account(store, allow_unattended=True)
            probe_ok = [False]
            fencer = SurfaceFencer(
                store,
                create_time_fn=lambda pid: 1000 + pid,
                quiesce_probe_fn=lambda sk, g, s: {
                    "ok": probe_ok[0],
                    "quiescent": probe_ok[0],
                    "residual_mutation_detected": not probe_ok[0],
                },
                memory_probe_fn=_green_mem,
            )
            acq = fencer.acquire_surface(
                "surface:ego:work",
                project_id="foreign-trade",
                allowed_effect="write",
                owner_pid=101,
                owner_create_time_100ns=1101,
            )
            store.register_managed_resource(
                resource_kind="browser_window",
                provider="chrome:Default",
                hwnd=7007,
                lease_id=acq["lease"]["lease_id"],
                generation=1,
                ownership="hands_work_window",
            )
            ho = store.handoff_surface_to_human(
                acq["ticket"]["ticket_id"],
                account_key="account:whatsapp:pengbridge",
                page_url="https://web.whatsapp.com/",
                hwnd=7007,
                reason="qr_scan",
            )
            self.assertTrue(ho["ok"])
            self.assertEqual(ho["surface"]["surface_state"], "handed_off_to_human")

            # Competing task blocked while handed off
            comp = fencer.acquire_surface("surface:ego:work", project_id="p2", owner_pid=202, owner_create_time_100ns=1202)
            self.assertFalse(comp["ok"])
            self.assertEqual(comp["error_code"], "surface_handed_off_to_human")

            # Resume rejects wrong HWND and wrong identity
            bad_hwnd = store.resume_surface_from_human(
                "surface:ego:work",
                observed_hwnd=9999,
                observed_identity="pengbridge",
                observed_url="https://web.whatsapp.com/",
                project_id="foreign-trade",
                holder_host="cli",
                owner_pid=101,
                owner_create_time_100ns=1101,
            )
            self.assertFalse(bad_hwnd["ok"])
            self.assertEqual(bad_hwnd["error_code"], "handoff_hwnd_mismatch")

            bad_id = store.resume_surface_from_human(
                "surface:ego:work",
                observed_hwnd=7007,
                observed_identity="wrong_personal_acct",
                observed_url="https://web.whatsapp.com/",
                project_id="foreign-trade",
                holder_host="cli",
                owner_pid=101,
                owner_create_time_100ns=1101,
            )
            self.assertFalse(bad_id["ok"])
            self.assertEqual(bad_id["error_code"], "handoff_identity_mismatch")

            # Resume succeeds on matching HWND + identity + URL and increments generation -> 2
            ok_res = store.resume_surface_from_human(
                "surface:ego:work",
                observed_hwnd=7007,
                observed_identity="pengbridge (+86-work)",
                observed_url="https://web.whatsapp.com/",
                project_id="foreign-trade",
                holder_host="cli",
                owner_pid=101,
                owner_create_time_100ns=1101,
            )
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["lease"]["generation"], 2)

            # Quarantine recovery refuses while unhealthy, then succeeds when healthy
            store.mark_surface_quarantined("surface:ego:work", reason="probe_timeout")
            self.assertFalse(fencer.attempt_quarantine_recovery("surface:ego:work")["ok"])
            probe_ok[0] = True
            self.assertTrue(fencer.attempt_quarantine_recovery("surface:ego:work")["ok"])
            self.assertEqual(store.get_surface_lease("surface:ego:work")["surface_state"], "ready")

    def test_stdio_mcp_subprocess_roundtrip_isolated_ahands_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["AHANDS_HOME"] = tmp
            cli_path = _SCRIPTS_DIR / "agent_hands_cli.py"
            reqs = "\n".join(
                [
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {
                                "name": "hands_events",
                                "arguments": {"op": "poll", "consumer_id": "mcp-test"},
                            },
                        }
                    ),
                ]
            ) + "\n"
            proc = subprocess.run(
                [sys.executable, str(cli_path), "mcp", "--home", tmp],
                input=reqs,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            lines = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "agent-hands")
            self.assertEqual(len(lines[1]["result"]["tools"]), 5)
            payload = json.loads(lines[2]["result"]["content"][0]["text"])
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["consumer_id"], "mcp-test")


class TestH3WhatsAppAdapterMouseTakeoverAndV1RollbackGuard(unittest.TestCase):
    """Unit coverage for H3 live-pilot additions: mouse takeover guard, WhatsApp triple-verify, and v1 rollback immunity."""

    def test_explicit_assist_mouse_takeover_halts_dispatch(self) -> None:
        from agent_hands_pkg.win_health import ExplicitAssistTakeoverGuard

        pos = [(500, 400)]
        tick = [10000]
        guard = ExplicitAssistTakeoverGuard(
            target_hwnd=12345,
            tolerance_px=12,
            cursor_fn=lambda: pos[0],
            last_input_fn=lambda: tick[0],
            foreground_fn=lambda: 12345,
        )
        # Stationary -> allowed
        self.assertFalse(guard.check_takeover()["takeover_detected"])
        # Small jitter within tolerance -> still allowed
        pos[0] = (505, 404)
        self.assertFalse(guard.check_takeover()["takeover_detected"])
        # Genuine mouse move >= 12px -> immediate halt
        pos[0] = (540, 430)
        tick[0] = 10150
        chk = guard.check_takeover()
        self.assertTrue(chk["takeover_detected"])
        self.assertEqual(chk["error_code"], "human_mouse_takeover_detected")
        self.assertTrue(guard.halted)
        # Once halted, stays halted
        pos[0] = (500, 400)
        self.assertTrue(guard.check_takeover()["takeover_detected"])

    def test_whatsapp_triple_verify_identity_recipient_and_draft_hash(self) -> None:
        from agent_hands_pkg.commit_gate import compute_text_sha256
        from agent_hands_pkg.whatsapp_ego_adapter import (
            WhatsAppEgoAdapter,
            identity_matches_hint,
            normalize_wa_identity,
            recipient_matches_anchor,
        )

        self.assertEqual(normalize_wa_identity('"8613032859610:4@c.us"'), "8613032859610")
        self.assertTrue(identity_matches_hint("8613032859610", "+86 130 3285 9610"))
        self.assertFalse(identity_matches_hint("8613032859610", "+1 555 000 9999"))
        self.assertTrue(
            recipient_matches_anchor(
                "@jackpengjj1 (自己) 给自己发消息",
                ["@jackpengjj1", "(自己)"],
                "输入要向“@jackpengjj1”发送的消息",
                "@jackpengjj1",
            )
        )
        self.assertTrue(
            recipient_matches_anchor(
                "@jackpengjj1 (自己) 给自己发消息",
                ["@jackpengjj1", "(自己)"],
                "",
                "self:@jackpengjj1",
            )
        )

        approved = "FOB Shenzhen USD 62/set for 30 sets."
        sha = compute_text_sha256(approved)
        base_dom = {
            "logged_in": True,
            "qr_visible": False,
            "last_wid_md": '"8613032859610:4@c.us"',
            "header_text": "@jackpengjj1 (自己) 给自己发消息",
            "header_spans": ["@jackpengjj1", "(自己)"],
            "composer_aria": "输入要向“@jackpengjj1”发送的消息",
            "composer_text": approved,
        }
        ok_res = WhatsAppEgoAdapter.build_triple_verify_result(
            base_dom,
            expected_identity_hint="8613032859610",
            target_ref="@jackpengjj1",
            expected_content_sha256=sha,
        )
        self.assertTrue(ok_res["ok"])

        # Wrong account
        wrong_id = WhatsAppEgoAdapter.build_triple_verify_result(
            base_dom,
            expected_identity_hint="15550009999",
            target_ref="@jackpengjj1",
            expected_content_sha256=sha,
        )
        self.assertFalse(wrong_id["ok"])
        self.assertFalse(wrong_id["logged_in_identity_ok"])

        # QR / not logged in
        qr_res = WhatsAppEgoAdapter.build_triple_verify_result(
            {**base_dom, "logged_in": False, "qr_visible": True},
            expected_identity_hint="8613032859610",
            target_ref="@jackpengjj1",
            expected_content_sha256=sha,
        )
        self.assertFalse(qr_res["ok"])
        self.assertEqual(qr_res["error_code"], "not_logged_in_or_qr_required")

        # Recipient switched
        switched = WhatsAppEgoAdapter.build_triple_verify_result(
            {**base_dom, "header_text": "Other Buyer Co", "header_spans": ["Other Buyer Co"], "composer_aria": ""},
            expected_identity_hint="8613032859610",
            target_ref="@jackpengjj1",
            expected_content_sha256=sha,
        )
        self.assertFalse(switched["ok"])
        self.assertFalse(switched["recipient_anchor_ok"])

        # Draft tampered by 1 character
        tampered = WhatsAppEgoAdapter.build_triple_verify_result(
            {**base_dom, "composer_text": "FOB Shenzhen USD 26/set for 30 sets."},
            expected_identity_hint="8613032859610",
            target_ref="@jackpengjj1",
            expected_content_sha256=sha,
        )
        self.assertFalse(tampered["ok"])
        self.assertFalse(tampered["draft_content_hash_ok"])

    def test_pending_reconcile_strips_v1_approval_and_restores_cleanly(self) -> None:
        from agent_hands_pkg.commit_gate import (
            mark_queue_item_pending_reconcile,
            restore_queue_item_after_human_not_performed,
        )

        orig = {
            "lead_id": "R-999",
            "channel": "whatsapp",
            "status": "approved",
            "approved_by": "boss",
            "approved_at": "2026-12-30T10:00:00Z",
        }
        hardened = mark_queue_item_pending_reconcile(
            orig,
            action_id="act_123",
            idempotency_key="ft:R-999:wa:d0:1",
        )
        self.assertEqual(hardened["status"], "pending_reconcile")
        self.assertNotIn("approved_by", hardened)
        self.assertNotIn("approved_at", hardened)
        self.assertEqual(hardened["v2_prev_approved_by"], "boss")
        self.assertEqual(hardened["v2_action_id"], "act_123")

        # Simulate unmodified v1 approval predicate: MUST evaluate False!
        v1_approved_ok = bool(hardened.get("approved_by") and hardened.get("approved_at")) or (
            str(hardened.get("status") or "").strip().lower() == "approved"
        )
        self.assertFalse(v1_approved_ok)

        restored = restore_queue_item_after_human_not_performed(hardened, operator="boss")
        self.assertEqual(restored["status"], "approved")
        self.assertEqual(restored["approved_by"], "boss")
        self.assertEqual(restored["approved_at"], "2026-12-30T10:00:00Z")


class TestH4H5HostSyncAndCrossProjectReuse(unittest.TestCase):
    def test_sync_hosts_four_hosts_idempotent_backup_and_restore(self) -> None:
        from agent_hands_pkg.detect import detect_host_mcps
        from agent_hands_pkg.host_sync import backup_v1_state, restore_v1_backup, sync_hosts

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            uhome = root / "home"
            hhome = root / "hands_home"
            repo = root / "sample_repo"
            bdir = root / "v1_backup"

            # Seed realistic 4-host configs + v1 hands config
            (hhome).mkdir(parents=True, exist_ok=True)
            (hhome / "config.json").write_text(json.dumps({"version": 1, "os": "windows"}), encoding="utf-8")

            agy_mcp = uhome / ".gemini" / "config" / "mcp_config.json"
            agy_mcp.parent.mkdir(parents=True, exist_ok=True)
            agy_mcp.write_text(json.dumps({"mcpServers": {"web-gateway": {"command": "wg", "args": ["mcp"]}}}), encoding="utf-8")

            claude_json = uhome / ".claude.json"
            claude_json.write_text(json.dumps({"userTheme": "dark", "mcpServers": {"web-gateway": {"type": "stdio", "command": "wg", "args": ["mcp"]}}}), encoding="utf-8")

            codex_toml = uhome / ".codex" / "config.toml"
            codex_toml.parent.mkdir(parents=True, exist_ok=True)
            codex_toml.write_text('model = "group/gpt-6.3-astra"\n\n[mcp_servers.cua-driver]\ncommand = "cua"\nargs = ["mcp"]\n', encoding="utf-8")

            for prof in ("headless", "web", "desktop"):
                yp = uhome / ".dsh" / "profiles" / prof / "cordis.patch.yml"
                yp.parent.mkdir(parents=True, exist_ok=True)
                yp.write_text(
                    "- insert:\n"
                    "    - id: mcp-web-gateway\n"
                    '      name: "@deepseek-ai/dsh-mcp-client"\n'
                    "      config:\n"
                    "        transport: stdio\n"
                    "        serverName: web-gateway\n"
                    '        command: "wg"\n'
                    "        args:\n"
                    '          - "mcp"\n',
                    encoding="utf-8",
                )

            # Existing agov hook must be preserved alongside agent-hands PreToolUse hook
            (repo / ".agents").mkdir(parents=True, exist_ok=True)
            (repo / ".agents" / "hooks.json").write_text(
                json.dumps({"agov-capability-guard": {"PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": "agov hook agy PreToolUse"}]}]}}),
                encoding="utf-8",
            )

            # 1) Dry-run modifies zero files
            dry = sync_hosts(
                user_home=uhome,
                hands_home=hhome,
                repo_root=repo,
                binary_path="/usr/local/bin/agent-hands",
                include_repo_hooks=True,
                dry_run=True,
            )
            self.assertTrue(dry["ok"])
            self.assertFalse(detect_host_mcps(user_home=uhome)["antigravity"]["mcps"]["agent-hands"])

            # 2) Backup v1 + apply sync-hosts across all 4 hosts
            res1 = sync_hosts(
                user_home=uhome,
                hands_home=hhome,
                repo_root=repo,
                binary_path="/usr/local/bin/agent-hands",
                backup_dir=bdir,
                include_repo_hooks=True,
                dry_run=False,
            )
            self.assertTrue(res1["ok"])
            self.assertTrue(res1["backup"]["ok"])
            self.assertGreaterEqual(res1["backup"]["backed_up_count"], 7)

            # All 4 hosts now report agent-hands MCP mounted
            mcps = detect_host_mcps(user_home=uhome)
            for hkey in ("antigravity", "claude", "codex", "dsh"):
                self.assertTrue(mcps[hkey]["mcps"]["agent-hands"], f"{hkey} missing agent-hands MCP")
            # Claude user settings preserved
            cl_after = json.loads(claude_json.read_text(encoding="utf-8"))
            self.assertEqual(cl_after["userTheme"], "dark")
            # Repo hooks preserve agov AND add agent-hands
            agy_hooks = json.loads((repo / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("agov-capability-guard", agy_hooks)
            self.assertIn("agent-hands-commit-guard", agy_hooks)
            self.assertTrue((repo / ".claude" / "settings.json").is_file())
            self.assertTrue((repo / ".codex" / "hooks.json").is_file())

            # 3) Second run is 100% idempotent (zero changes)
            res2 = sync_hosts(
                user_home=uhome,
                hands_home=hhome,
                repo_root=repo,
                binary_path="/usr/local/bin/agent-hands",
                include_repo_hooks=True,
                dry_run=False,
            )
            self.assertTrue(res2["ok"])
            for hname, hres in res2["hosts"].items():
                self.assertFalse(hres["changed"], f"{hname} was not idempotent")
            self.assertEqual(res2["repo_hooks"]["written"], [])

            # 4) Restore v1 backup reverts 4-host configs cleanly while preserving v2 state.db
            store = HandsStateStore(home_dir=hhome)
            self.assertTrue(store.db_path.is_file())
            rest = restore_v1_backup(bdir, dry_run=False)
            self.assertTrue(rest["ok"])
            self.assertTrue(rest["state_db_preserved"])
            self.assertTrue(store.db_path.is_file())
            mcps_after = detect_host_mcps(user_home=uhome)
            for hkey in ("antigravity", "claude", "codex", "dsh"):
                self.assertFalse(mcps_after[hkey]["mcps"]["agent-hands"], f"{hkey} not reverted by restore")

    def test_second_project_cross_repo_reuse_and_isolated_event_cursors(self) -> None:
        """H5 acceptance: an independent second project shares state.db & events_bus with zero foreign-trade coupling."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hhome = root / "ahands_shared"
            wpn = root / "wpndatabase.db"
            conn_w = sqlite3.connect(str(wpn))
            try:
                conn_w.execute("CREATE TABLE NotificationHandler (RecordId INTEGER PRIMARY KEY, PrimaryId TEXT)")
                conn_w.execute("CREATE TABLE Notification (Id INTEGER PRIMARY KEY, Type TEXT, HandlerId INTEGER, ArrivalTime INTEGER, Payload BLOB)")
                conn_w.execute("INSERT INTO NotificationHandler VALUES (1, 'egolite.browser'), (2, 'chrome.desktop')")
                conn_w.execute(
                    "INSERT INTO Notification VALUES (1, 'toast', 1, ?, ?)",
                    (134100000000000000, b"<toast><text>Buyer Alpha</text><text>Sent quote inquiry</text><text placement='attribution'>web.whatsapp.com</text></toast>"),
                )
                conn_w.execute(
                    "INSERT INTO Notification VALUES (2, 'toast', 2, ?, ?)",
                    (134100000100000000, b"<toast><text>Ops Alert</text><text>Supplier replied</text><text placement='attribution'>air.1688.com</text></toast>"),
                )
                conn_w.commit()
            finally:
                conn_w.close()
            store = HandsStateStore(home_dir=hhome)
            fencer = SurfaceFencer(store)
            bus = NotificationBus(store=store, wpn_db_path=wpn)

            # Project A (foreign-trade) polls & ACKs only event 1
            p_a1 = bus.poll_events("foreign-trade", include_recent_minutes=60 * 24 * 365 * 20)
            self.assertEqual(len(p_a1["events"]), 2)
            bus.ack_events("foreign-trade", [p_a1["events"][0]["event_id"]])

            # Independent Project B (demo-second-project) sees BOTH events independently without touching foreign-trade
            p_b1 = bus.poll_events("demo-second-project", include_recent_minutes=60 * 24 * 365 * 20)
            self.assertEqual(len(p_b1["events"]), 2)
            bus.ack_events("demo-second-project", [e["event_id"] for e in p_b1["events"]])
            p_b2 = bus.poll_events("demo-second-project")
            self.assertEqual(p_b2["events"], [])

            # Project A still sees its un-ACKed event 2
            p_a2 = bus.poll_events("foreign-trade")
            self.assertEqual(len(p_a2["events"]), 1)

            # Project B acquires an anonymous read-only surface concurrently while Project A holds account IM surface
            l_a = fencer.acquire_surface("surface:ego:space1", project_id="foreign-trade", holder_host="agy", allowed_effect="write")
            l_b = fencer.acquire_surface("surface:public:headless", project_id="demo-second-project", holder_host="claude", allowed_effect="read")
            self.assertTrue(l_a["ok"])
            self.assertTrue(l_b["ok"])
            tk_a = l_a["ticket"]["ticket_id"]
            tk_b = l_b["ticket"]["ticket_id"]
            self.assertNotEqual(tk_a, tk_b)
            self.assertEqual(l_a["lease"]["surface_key"], "surface:ego:work")
            self.assertEqual(l_b["lease"]["surface_key"], "surface:public:headless")
            self.assertTrue(fencer.release_ticket_with_cleanup(tk_b)["ok"])
            self.assertTrue(fencer.release_ticket_with_cleanup(tk_a)["ok"])


class TestV211ProductionClosureFixes(unittest.TestCase):
    """v2.1.1 acceptance tests: launcher CommitFree+ledger, production fencer, PreToolUse env/DB pickup, surface key normalization, 3-stage WA adapter."""

    def test_surface_key_normalization_prevents_split_brain_ego_locks(self) -> None:
        from agent_hands_pkg import normalize_surface_key

        self.assertEqual(normalize_surface_key("surface:ego:space1"), "surface:ego:work")
        self.assertEqual(normalize_surface_key("surface:ego-lite:work"), "surface:ego:work")
        self.assertEqual(normalize_surface_key("surface:ego-lite:space:1"), "surface:ego:work")
        self.assertEqual(normalize_surface_key("surface:headless:anonymous"), "surface:headless:anonymous")

        with tempfile.TemporaryDirectory() as td:
            store = HandsStateStore(home_dir=Path(td))
            fencer = SurfaceFencer(store, memory_probe_fn=_green_mem)
            t0 = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.timezone.utc)
            acq1 = fencer.acquire_surface("surface:ego:space1", project_id="p1", allowed_effect="write", now_utc=t0)
            self.assertTrue(acq1["ok"])
            self.assertEqual(acq1["lease"]["surface_key"], "surface:ego:work")

            # Competing caller using legacy alias surface:ego-lite:work MUST be blocked on the same canonical lock!
            acq2 = fencer.acquire_surface("surface:ego-lite:work", project_id="p2", allowed_effect="read", now_utc=t0 + dt.timedelta(seconds=5))
            self.assertFalse(acq2["ok"])
            self.assertEqual(acq2["error_code"], "deferred_busy")
            self.assertEqual(acq2["surface_key"], "surface:ego:work")

            # Router also emits canonical surface:ego:work for ego-lite accounts
            cfg = default_config(os_name="windows")
            cfg["account_im"]["provider"] = "ego-lite"
            rt = resolve_identity_route("account:whatsapp:pengbridge", effect="write", mode="unattended", config=cfg, store=store, memory_probe_fn=_green_mem)
            self.assertEqual(rt["surface_key"], "surface:ego:work")

    def test_open_warm_commit_free_red_reject_and_default_managed_ledger_with_close_protection(self) -> None:
        from agent_hands_pkg.launcher import open_warm_window

        gib = 1024 ** 3
        red_mem = lambda: {"supported": True, "source": "mock", "commit_limit_bytes": 32 * gib, "commit_free_bytes": int(1.2 * gib), "commit_used_bytes": int(30.8 * gib), "phys_total_bytes": 16 * gib, "phys_avail_bytes": 2 * gib}
        cfg = default_config(os_name="windows")
        cfg["system_browsers"]["chrome"] = r"C:\Mock\chrome.exe"
        cfg["warm_profiles"] = {"browser": "chrome", "allowed": ["Default"], "default_dir": "Default", "forbidden": [], "max_tabs_per_gate_window": 3}

        with tempfile.TemporaryDirectory() as td:
            hdir = Path(td)
            # 1) Red CommitFree (<2 GiB) rejects open_warm_window with deferred_low_commit
            with self.assertRaises(RuntimeError) as ctx:
                open_warm_window(
                    ["https://example.com"],
                    profile_dir="Default",
                    config=cfg,
                    home_dir=hdir,
                    os_name="windows",
                    runner_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr=""),
                    path_exists=lambda _: True,
                    memory_probe_fn=red_mem,
                )
            self.assertIn("deferred_low_commit", str(ctx.exception))

            # 2) Green CommitFree registers new_hwnds in managed_resources; bare CLI close-window rejects personal HWND & allows managed HWND
            seq = [[1001], [1001, 2222]]
            res_open = open_warm_window(
                ["https://example.com"],
                profile_dir="Default",
                config=cfg,
                home_dir=hdir,
                background=False,
                os_name="windows",
                runner_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr=""),
                path_exists=lambda _: True,
                win_list_fn=lambda: seq.pop(0) if seq else [1001, 2222],
                win_fg_fn=lambda: 1001,
                memory_probe_fn=_green_mem,
            )
            self.assertTrue(res_open["ok"])
            self.assertEqual(res_open["new_window_ids"], [2222])
            self.assertEqual(len(res_open.get("managed_resource_ids") or []), 1)

            # Personal HWND 1001 is rejected by bare CLI close-window (no --require-managed needed!)
            buf_p = io.StringIO()
            with redirect_stdout(buf_p):
                rc_p = cli.main(["close-window", "--home", str(hdir), "--window-id", "1001", "--dry-run", "--json"])
            self.assertEqual(rc_p, 2)
            # --require-managed compat flag still accepted without CLI error
            buf_compat = io.StringIO()
            with redirect_stdout(buf_compat):
                rc_c = cli.main(["close-window", "--home", str(hdir), "--window-id", "2222", "--require-managed", "--dry-run", "--json"])
            self.assertEqual(rc_c, 0)
            self.assertTrue(json.loads(buf_compat.getvalue())["ok"])

    def test_production_fencer_reaps_ego_temp_tab_and_quarantines_on_probe_failure(self) -> None:
        from agent_hands_pkg.fencing import create_production_fencer

        with tempfile.TemporaryDirectory() as td:
            hdir = Path(td)
            store = HandsStateStore(home_dir=hdir)
            t0 = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.timezone.utc)
            closed_tabs: list[str] = []
            probe_should_fail = {"fail": False}

            fencer = create_production_fencer(
                store,
                home_dir=hdir,
                ego_close_tab_fn=lambda rec: closed_tabs.append(rec["tab_ref"]) or {"ok": True, "closed_verified": True},
                ego_probe_fn=lambda sk, g, s: (
                    {"ok": False, "quiescent": False, "error": "ego_quiesce_probe_timeout"}
                    if probe_should_fail["fail"]
                    else {"ok": True, "quiescent": True, "residual_mutation_detected": False}
                ),
                memory_probe_fn=_green_mem,
            )
            acq1 = fencer.acquire_surface("surface:ego:work", project_id="ft", allowed_effect="write", ttl_seconds=10, now_utc=t0)
            self.assertTrue(acq1["ok"])
            store.register_managed_resource(
                resource_kind="ego_temp_tab",
                provider="ego-lite",
                workspace_id="1",
                tab_ref="ahands-wa-tmp-1",
                lease_id=acq1["lease"]["lease_id"],
                generation=1,
                ownership="hands_ephemeral",
                now_utc=t0,
            )

            # Expire and reclaim with healthy probe -> ego_temp_tab reaped & gen=2 granted
            acq2 = fencer.acquire_surface("surface:ego:work", project_id="ft", allowed_effect="write", ttl_seconds=10, now_utc=t0 + dt.timedelta(seconds=20))
            self.assertTrue(acq2["ok"])
            self.assertEqual(acq2["lease"]["generation"], 2)
            self.assertEqual(closed_tabs, ["ahands-wa-tmp-1"])

            # Now simulate listTaskSpaces() quiesce probe timeout -> MUST quarantine surface!
            probe_should_fail["fail"] = True
            acq3 = fencer.acquire_surface("surface:ego:work", project_id="ft", allowed_effect="read", ttl_seconds=10, now_utc=t0 + dt.timedelta(seconds=40))
            self.assertFalse(acq3["ok"])
            self.assertEqual(acq3["error_code"], "surface_quarantined")
            self.assertEqual(store.get_surface_lease("surface:ego:work")["surface_state"], "quarantined")

    def test_pre_tool_use_hook_auto_picks_up_env_ticket_and_live_db_lease(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hdir = Path(td)
            store = HandsStateStore(home_dir=hdir)
            fencer = SurfaceFencer(store, memory_probe_fn=_green_mem)
            acq = fencer.acquire_surface("surface:ego:work", project_id="ft", allowed_effect="write", ttl_seconds=300)
            self.assertTrue(acq["ok"])
            tk = acq["ticket"]["ticket_id"]

            # 1) Payload WITHOUT ticket_id, WITH AHANDS_TICKET env -> blocked
            r_env = evaluate_pre_tool_use_guard(
                tool_name="cua-driver:computer",
                tool_input={"action": "key", "key": "Enter"},
                store=store,
                ticket_id="",
                env={"AHANDS_TICKET": tk},
            )
            self.assertEqual(r_env["decision"], "block")

            # 2) Payload WITHOUT ticket_id AND empty env -> falls back to active live-PID write lease in state.db -> blocked!
            r_db = evaluate_pre_tool_use_guard(
                tool_name="run_command",
                tool_input={"CommandLine": 'ego-browser nodejs -e "await page.keyboard.press(\'Enter\')"'},
                store=store,
                ticket_id="",
                env={},
            )
            self.assertEqual(r_db["decision"], "block")

            # 3) CLI `hook pre-tool-use` emits host-compatible hookSpecificOutput + Exit 2 on block, Exit 0 on allow
            payload_blk = json.dumps({"tool_name": "cua-driver:computer", "tool_input": {"action": "click", "target": "Send"}})
            buf_blk = io.StringIO()
            err_blk = io.StringIO()
            with redirect_stdout(buf_blk), mock.patch.object(sys, "stderr", err_blk):
                rc_blk = cli.main(["hook", "pre-tool-use", "--home", str(hdir), "--payload-json", payload_blk])
            self.assertEqual(rc_blk, 2)
            out_blk = json.loads(buf_blk.getvalue())
            self.assertEqual(out_blk["decision"], "block")
            self.assertEqual(out_blk["hookSpecificOutput"]["permissionDecision"], "deny")

            payload_ok = json.dumps({"tool_name": "cua-driver:browser", "tool_input": {"action": "snapshot"}})
            buf_ok = io.StringIO()
            with redirect_stdout(buf_ok):
                rc_ok = cli.main(["hook", "pre-tool-use", "--home", str(hdir), "--payload-json", payload_ok])
            self.assertEqual(rc_ok, 0)
            self.assertEqual(json.loads(buf_ok.getvalue())["decision"], "allow")

    def test_account_bind_cli_enables_graduated_unattended_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hdir = Path(td)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main([
                    "account", "bind",
                    "--home", str(hdir),
                    "--account", "account:whatsapp:pengbridge",
                    "--provider", "ego-lite",
                    "--container-ref", "space:1",
                    "--driver", "ego-browser",
                    "--surface-key", "surface:ego:space1",
                    "--identity-hint", "8613032859610",
                    "--verified-identity", "8613032859610",
                    "--allowed-domain", "web.whatsapp.com",
                    "--allow-unattended-write",
                    "--json",
                ])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["surface_key"], "surface:ego:work")
            self.assertTrue(out["allow_unattended_write"])
            self.assertEqual(out["allowed_domains"], ["web.whatsapp.com"])

    def test_whatsapp_adapter_three_stage_prefill_does_not_click_send(self) -> None:
        from agent_hands_pkg.whatsapp_ego_adapter import WhatsAppEgoAdapter

        with tempfile.TemporaryDirectory() as td:
            adapter = WhatsAppEgoAdapter(home_dir=Path(td), space_id=1)
            actions_seen: list[str] = []

            def fake_flow(**kw):
                actions_seen.append(kw["action"])
                if kw["action"] == "verify_only":
                    return {
                        "ok": True,
                        "tab_marker": kw.get("tag_marker", "mk1"),
                        "tab_label": "tab-temp-1",
                        "pre_evidence_ref": str(Path(td) / "pre.png"),
                        "pre_dom": {
                            "logged_in": True,
                            "qr_visible": False,
                            "domain": "web.whatsapp.com",
                            "last_wid_md": '"8613032859610:4@c.us"',
                            "header_text": "+447700900888",
                            "header_spans": ["+447700900888"],
                            "composer_aria": "Type a message",
                            "composer_text": kw["draft_text"],
                        },
                    }
                if kw["action"] == "reconcile_readonly":
                    return {"ok": True, "found_sent_evidence": True, "evidence_ref": str(Path(td) / "rec.png")}
                return {"ok": True, "closed_verified": True}

            adapter.run_live_session_flow = fake_flow  # type: ignore[method-assign]
            pre = adapter.prefill_and_verify(
                target_ref="+447700900888",
                body_text="Hello from PengBridge",
                expected_identity_hint="8613032859610",
                expected_content_sha256=compute_text_sha256("Hello from PengBridge"),
                tag="test_wa_1",
            )
            self.assertTrue(pre["ok"])
            self.assertEqual(actions_seen, ["verify_only"])
            self.assertTrue(pre["tab_kept_open"])
            self.assertEqual(pre["tab_label"], "tab-temp-1")

            rec = adapter.reconcile_readonly(target_ref="+447700900888", body_text="Hello from PengBridge", tag="test_wa_1")
            self.assertTrue(rec["found_sent_evidence"])
            self.assertEqual(actions_seen[-1], "reconcile_readonly")


if __name__ == "__main__":
    unittest.main()

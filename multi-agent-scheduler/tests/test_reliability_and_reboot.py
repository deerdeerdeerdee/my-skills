"""Systemic reliability tests: reboot PID reuse, dead-owner reaping, atomic slot dedup, oneshot expiry/retry, noise filtering."""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import tempfile
import unittest

from agent_scheduler.adapters.base import first_meaningful_error
from agent_scheduler.store import SchedulerStore


class ReliabilityAndRebootTests(unittest.TestCase):
    def test_reboot_boot_id_change_reaps_even_when_pid_reused(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SchedulerStore(td)
            t0 = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)
            my_pid = os.getpid()  # Alive PID simulating OS PID reuse after reboot!

            # Pre-reboot lock and running run under old boot_id
            self.assertTrue(store.acquire_lock("res:browser", "run-pre", ttl_seconds=1800, now_utc=t0, owner_pid=my_pid, boot_id="boot-old"))
            rid = store.create_run(repo_id="r1", task_id="t1", trigger_kind="cron", owner_pid=my_pid, boot_id="boot-old", now_utc=t0)
            srid = store.create_step_run(run_id=rid, step_id="s1", kind="agent", now_utc=t0)

            # After reboot (new boot_id), even though my_pid is alive, old lock & run MUST be reaped immediately
            reaped = store.reconcile_dead_owners(now_utc=t0 + dt.timedelta(minutes=1), boot_id="boot-new", pid_alive_fn=lambda p: True)
            self.assertEqual(reaped["locks_reaped"], 1)
            self.assertEqual(reaped["runs_aborted"], 1)

            # Lock can now be acquired immediately without waiting for 30-min TTL
            self.assertTrue(store.acquire_lock("res:browser", "run-post", ttl_seconds=60, now_utc=t0 + dt.timedelta(minutes=1), boot_id="boot-new"))
            inspected = store.inspect_run(rid)
            self.assertEqual(inspected["status"], "aborted")
            self.assertIn("host rebooted", inspected["summary"])
            self.assertEqual(inspected["steps"][0]["status"], "aborted")

    def test_dead_pid_same_boot_and_oneshot_retry_vs_abort_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SchedulerStore(td)
            t0 = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)

            # 1. Expired pending oneshot -> marked expired
            store.add_oneshot(
                job_id="j-exp", repo_id="r1", title="Expired", run_at_utc="2026-12-26T12:00:00Z",
                expires_at_utc="2026-12-26T12:30:00Z", payload={"cmd": "echo 1"}, now_utc=t0,
            )
            # 2. Interrupt-safe retryable oneshot vs default abort oneshot
            store.add_oneshot(
                job_id="j-retry", repo_id="r1", title="Idempotent", run_at_utc="2026-12-26T12:00:00Z",
                on_interrupt="retry", payload={"cmd": "echo 2"}, now_utc=t0,
            )
            store.add_oneshot(
                job_id="j-abort", repo_id="r1", title="SideEffect", run_at_utc="2026-12-26T12:00:00Z",
                on_interrupt="abort", payload={"cmd": "echo 3"}, now_utc=t0,
            )
            store.claim_due_oneshots(now_utc=t0, owner_pid=999999, boot_id="boot-1")

            # Simulate crash of PID 999999 at t0 + 1h
            # First add another pending expired job to test pending->expired
            store.add_oneshot(
                job_id="j-stale", repo_id="r1", title="Stale", run_at_utc="2026-12-26T12:05:00Z",
                expires_at_utc="2026-12-26T12:20:00Z", payload={"cmd": "echo 4"}, now_utc=t0,
            )
            reaped = store.reconcile_dead_owners(
                now_utc=t0 + dt.timedelta(hours=1),
                boot_id="boot-1",
                pid_alive_fn=lambda p: p != 999999,
            )
            self.assertEqual(reaped["oneshots_expired"], 1)
            self.assertEqual(reaped["oneshots_requeued"], 1)
            self.assertEqual(reaped["oneshots_aborted"], 2)  # j-exp (was running+abort) & j-abort

            jobs = {j["job_id"]: j for j in store.list_oneshots(repo_id="r1", include_finished=True)}
            self.assertEqual(jobs["j-stale"]["status"], "expired")
            self.assertEqual(jobs["j-abort"]["status"], "aborted")
            self.assertEqual(jobs["j-retry"]["status"], "pending")
            self.assertEqual(jobs["j-retry"]["retry_count"], 1)

    def test_atomic_slot_unique_constraint_prevents_double_fire(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SchedulerStore(td)
            store.create_run(repo_id="r1", task_id="t1", trigger_kind="cron", slot_key="2026-12-26T12:00Z")
            with self.assertRaises(sqlite3.IntegrityError):
                store.create_run(repo_id="r1", task_id="t1", trigger_kind="cron", slot_key="2026-12-26T12:00Z")
            # Empty slot_key (manual/exec runs) MUST still allow unlimited runs
            store.create_run(repo_id="r1", task_id="t1", trigger_kind="manual", slot_key="")
            store.create_run(repo_id="r1", task_id="t1", trigger_kind="manual", slot_key="")

    def test_noise_filtered_error_extraction_skips_update_banners(self) -> None:
        noisy_stderr = (
            "cua-driver v0.86.0 is available (you have v0.82.0).\n"
            "Update with: cua-driver update\n"
            "Release notes: https://example.com\n"
            "Warning: -c/--config for model_reasoning_effort is deprecated.\n"
            "Error: HTTP 429 rate limit exceeded\n"
        )
        msg = first_meaningful_error(noisy_stderr, "", "fallback")
        self.assertEqual(msg, "Error: HTTP 429 rate limit exceeded")


if __name__ == "__main__":
    unittest.main()

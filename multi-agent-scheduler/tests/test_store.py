"""Unit tests for the single SQLite WAL ledger, locks, oneshots, and retention pruning."""
from __future__ import annotations

import datetime as dt
import tempfile
import unittest

from agent_scheduler.store import SchedulerStore


class StoreTests(unittest.TestCase):
    def test_runs_steps_attempts_and_streak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SchedulerStore(td)
            t0 = dt.datetime(2026, 12, 26, 10, 0, tzinfo=dt.timezone.utc)
            rid = store.create_run(repo_id="r1", task_id="t1", trigger_kind="cron", slot_key="2026-12-26T10:00Z", now_utc=t0)
            self.assertTrue(store.has_slot_run("r1", "t1", "2026-12-26T10:00Z"))
            srid = store.create_step_run(run_id=rid, step_id="collect", kind="agent", tier_used="bulk", now_utc=t0)
            store.record_attempt(
                step_run_id=srid, seq=1, agent="dsh", model="m1", effort="high",
                exit_code=1, error_kind="timeout", raw_error="timed out after 60s", session_id="s1", elapsed_seconds=60.0,
                input_tokens=1200, output_tokens=300, cache_read_tokens=4500, est_cost_usd=0.0045, now_utc=t0,
            )
            store.finish_step_run(srid, status="failed", error_summary="dsh/m1: timed out", elapsed_seconds=60.0, now_utc=t0)
            store.finish_run(rid, status="failed", summary="dsh/m1: timed out", elapsed_seconds=60.0, now_utc=t0)

            inspected = store.inspect_run(rid)
            self.assertIsNotNone(inspected)
            att0 = inspected["steps"][0]["attempts"][0]
            self.assertEqual(att0["raw_error"], "timed out after 60s")
            self.assertEqual(att0["input_tokens"], 1200)
            self.assertEqual(att0["output_tokens"], 300)
            self.assertEqual(att0["cache_read_tokens"], 4500)
            self.assertAlmostEqual(att0["est_cost_usd"], 0.0045, places=6)
            self.assertEqual(inspected["usage"]["input_tokens"], 1200)
            self.assertAlmostEqual(inspected["usage"]["est_cost_usd"], 0.0045, places=6)
            self.assertEqual(store.recent_consecutive_failures("r1", "t1"), 1)

    def test_locks_and_oneshots_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SchedulerStore(td)
            t0 = dt.datetime(2026, 1, 1, 0, 0, tzinfo=dt.timezone.utc)
            self.assertTrue(store.acquire_lock("res:browser", "run-a", ttl_seconds=60, now_utc=t0))
            self.assertFalse(store.acquire_lock("res:browser", "run-b", ttl_seconds=60, now_utc=t0))
            store.release_lock("res:browser", "run-a")
            self.assertTrue(store.acquire_lock("res:browser", "run-b", ttl_seconds=60, now_utc=t0))

            store.add_oneshot(job_id="j1", repo_id="r1", title="Delayed", run_at_utc="2026-01-01T00:05:00Z", payload={"cmd": "echo hi"}, now_utc=t0)
            self.assertEqual(store.claim_due_oneshots(now_utc=t0), [])
            due = store.claim_due_oneshots(now_utc=t0 + dt.timedelta(minutes=5))
            self.assertEqual(len(due), 1)
            store.update_oneshot_status("j1", "succeeded", run_id="run-x", now_utc=t0 + dt.timedelta(minutes=6))

            rid = store.create_run(repo_id="r1", task_id="old", trigger_kind="manual", now_utc=t0)
            store.finish_run(rid, status="succeeded", now_utc=t0)
            pruned = store.prune(db_retention_days=30, now_utc=t0 + dt.timedelta(days=45))
            self.assertEqual(pruned["runs_deleted"], 1)
            self.assertEqual(pruned["oneshots_deleted"], 1)


if __name__ == "__main__":
    unittest.main()

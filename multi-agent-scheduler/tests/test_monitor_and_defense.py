"""Unit tests for the 3-signal stream monitor, circuit breakers, version fingerprints, and pagination."""
from __future__ import annotations

import datetime as dt
import tempfile
import unittest

from agent_scheduler.monitor import StreamEvent, StreamMonitor, short_args_hash
from agent_scheduler.store import SchedulerStore


class MonitorAndDefenseTests(unittest.TestCase):
    def test_stream_monitor_distinguishes_healthy_slow_vs_stall_vs_loop(self) -> None:
        now = [100.0]
        mon = StreamMonitor(idle_timeout_seconds=120.0, loop_repeat_threshold=4, loop_error_threshold=6, clock=lambda: now[0])

        # Healthy slow task: diverse tool calls every 60s for 10 minutes must NOT abort
        for step in range(1, 11):
            now[0] += 60.0
            mon.feed(StreamEvent(kind="tool_call", step=step, tool="fetch", args_hash=short_args_hash({"url": f"https://ex.com/{step}"})))
            mon.feed(StreamEvent(kind="tool_result", step=step, is_error=False))
            self.assertEqual(mon.check_abort(), ("", ""))

        # Silence for 130s triggers stalled
        now[0] += 130.0
        reason, detail = mon.check_abort()
        self.assertEqual(reason, "stalled")
        self.assertIn("zero output", detail)

        # Identical tool+args 4x consecutively triggers loop_detected
        mon2 = StreamMonitor(idle_timeout_seconds=120.0, loop_repeat_threshold=4, loop_error_threshold=6, clock=lambda: now[0])
        h = short_args_hash({"cmd": "same"})
        for i in range(4):
            mon2.feed(StreamEvent(kind="tool_call", step=i + 1, tool="run_code", args_hash=h))
        r2, d2 = mon2.check_abort()
        self.assertEqual(r2, "loop_detected")
        self.assertIn("repeated 'run_code'", d2)

        # Consecutive 6 tool errors triggers loop_detected
        mon3 = StreamMonitor(idle_timeout_seconds=120.0, loop_repeat_threshold=4, loop_error_threshold=6, clock=lambda: now[0])
        for i in range(6):
            mon3.feed(StreamEvent(kind="tool_call", step=i + 1, tool="run_code", args_hash=short_args_hash(i)))
            mon3.feed(StreamEvent(kind="tool_result", step=i + 1, is_error=True))
        r3, d3 = mon3.check_abort()
        self.assertEqual(r3, "loop_detected")
        self.assertIn("consecutive tool errors", d3)

    def test_store_pagination_breakers_and_version_fingerprints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SchedulerStore(td)
            t0 = dt.datetime(2026, 12, 27, 10, 0, tzinfo=dt.timezone.utc)
            for i in range(7):
                rid = store.create_run(repo_id="r1", task_id=f"t{i % 2}", trigger_kind="cron", now_utc=t0 + dt.timedelta(minutes=i))
                store.finish_run(rid, status="succeeded" if i % 2 == 0 else "failed", summary=f"run-{i}", elapsed_seconds=10.0, now_utc=t0 + dt.timedelta(minutes=i, seconds=10))

            p1 = store.list_runs_paginated(repo_id="r1", page=1, page_size=5)
            self.assertEqual(p1["total"], 7)
            self.assertEqual(p1["total_pages"], 2)
            self.assertEqual(len(p1["items"]), 5)
            p2 = store.list_runs_paginated(repo_id="r1", page=2, page_size=5)
            self.assertEqual(len(p2["items"]), 2)

            # Circuit breaker opens on 2nd auth_or_quota failure and resets cleanly
            store.record_breaker_failure("dsh", "m1", "auth_or_quota", "429", now_utc=t0)
            self.assertIsNone(store.is_breaker_open("dsh", "m1", now_utc=t0))
            store.record_breaker_failure("dsh", "m1", "auth_or_quota", "429", now_utc=t0)
            self.assertIsNotNone(store.is_breaker_open("dsh", "m1", now_utc=t0))
            self.assertEqual(store.reset_breaker("dsh:m1"), 1)
            self.assertIsNone(store.is_breaker_open("dsh", "m1", now_utc=t0))

            # Version fingerprint detects upgrade
            self.assertFalse(store.record_agent_version("dsh", "0.3.9", "/bin/dsh", now_utc=t0))
            self.assertTrue(store.record_agent_version("dsh", "0.4.0-rc.1", "/bin/dsh", now_utc=t0))
            self.assertEqual(store.list_agent_versions()["dsh"]["version"], "0.4.0-rc.1")


if __name__ == "__main__":
    unittest.main()

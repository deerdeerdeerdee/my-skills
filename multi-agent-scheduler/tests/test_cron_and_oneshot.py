"""Unit tests for deterministic IANA timezone cron matching, delay parsing, and tick deduplication."""
from __future__ import annotations

import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path

from agent_scheduler.cron import cron_matches, parse_schedule_time, run_tick
from agent_scheduler.schema import default_machine_config, default_repo_config, save_machine_config, save_repo_config
from agent_scheduler.store import SchedulerStore


class CronAndOneshotTests(unittest.TestCase):
    def test_cron_matches_and_parse_schedule_time(self) -> None:
        t = dt.datetime(2026, 12, 27, 9, 30)  # Sunday (dow=0/7)
        self.assertTrue(cron_matches("30 9 * * 0", t))
        self.assertTrue(cron_matches("30 9 * * 7", t))
        self.assertTrue(cron_matches("*/15 8-10 * * *", t))
        self.assertFalse(cron_matches("30 9 * * 1-5", t))

        now = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(parse_schedule_time(delay="2h", now_utc=now), "2026-12-26T14:00:00Z")
        self.assertEqual(parse_schedule_time(run_at="2026-12-27 08:00", timezone_name="Asia/Shanghai", now_utc=now), "2026-12-27T00:00:00Z")

    def test_tick_dedupes_slot_and_executes_due_oneshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, repo = Path(td) / "home", Path(td) / "repo"
            repo.mkdir()
            m = default_machine_config()
            m["repos"]["demo"] = {"path": str(repo), "enabled": True}
            save_machine_config(m, home)

            r = default_repo_config("demo", timezone="Asia/Shanghai")
            r["tasks"].append(
                {
                    "id": "ping",
                    "schedule": "30 9 * * *",
                    "timezone": "Asia/Shanghai",
                    "steps": [{"id": "s1", "kind": "shell", "cmd": f'"{sys.executable}" -c "print(123)"'}],
                }
            )
            save_repo_config(repo, r)

            store = SchedulerStore(home)
            now = dt.datetime(2026, 12, 27, 1, 32, tzinfo=dt.timezone.utc)  # 09:32 Asia/Shanghai -> within 5m window of 09:30
            store.add_oneshot(job_id="o1", repo_id="demo", title="One", run_at_utc="2026-12-27T01:30:00Z", payload={"cmd": f'"{sys.executable}" -c "print(456)"'}, now_utc=now)

            res1 = run_tick(home_dir=home, window_minutes=5, now_utc=now)
            self.assertEqual(res1["triggered_count"], 2)
            # Second tick inside same slot window must NOT duplicate cron or oneshot
            res2 = run_tick(home_dir=home, window_minutes=5, now_utc=now + dt.timedelta(minutes=1))
            self.assertEqual(res2["triggered_count"], 0)


if __name__ == "__main__":
    unittest.main()

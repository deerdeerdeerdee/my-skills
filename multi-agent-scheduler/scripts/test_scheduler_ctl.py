# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "tzdata>=2024.1",
# ]
# ///
"""Unit tests for portable multi-agent-scheduler."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scheduler_ctl as ctl  # noqa: E402


class TestMultiAgentScheduler(unittest.TestCase):
    def test_cron_dst_and_slot_idempotency(self) -> None:
        # Summer EDT (UTC-4): 2026-07-15 13:00 UTC == 09:00 America/New_York (Wed)
        expr = "CRON_TZ=America/New_York 0 9 * * 1-5"
        self.assertEqual(ctl.latest_due_slot(expr, dt.datetime(2026, 7, 15, 13, 5, tzinfo=dt.timezone.utc)), "2026-07-15T13:00Z")
        # Winter EST (UTC-5): 2026-12-02 14:00 UTC == 09:00 America/New_York (Wed)
        self.assertEqual(ctl.latest_due_slot(expr, dt.datetime(2026, 12, 2, 14, 4, tzinfo=dt.timezone.utc)), "2026-12-02T14:00Z")

    def test_sandwich_precheck_and_slot_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            init = ctl.init_workspace(repo_root=repo, operator_tz="Asia/Shanghai")
            sdir = Path(init["state_dir"])

            ctl.add_task(
                task_id="queue-skip",
                name="Queue Skip Task",
                cron="CRON_TZ=UTC 0 * * * *",
                prompt_text="Should never run agent",
                precheck_cmd=f'"{sys.executable}" -c "print(\'{{\\"skip\\": true, \\"reason\\": \\"empty queue\\"}}\')"',
                repo_root=repo,
                state_dir=sdir,
            )

            called = []

            def fake_runner(cmd, stdin_text, cwd, timeout_s):
                called.append(cmd[0])
                return subprocess.CompletedProcess(cmd, 0, "ok", "")

            t0 = dt.datetime(2026, 12, 1, 9, 3, tzinfo=dt.timezone.utc)
            res1 = ctl.run_tick(repo_root=repo, state_dir=sdir, now_utc=t0, runner_fn=fake_runner)
            self.assertEqual(called, [])
            self.assertEqual(res1["triggered"][0]["status"], "skipped_precheck")
            self.assertTrue(res1["triggered"][0]["zero_token"])

            # Re-running within same slot window is skipped cleanly via SQLite lease
            res2 = ctl.execute_task(task_id="queue-skip", repo_root=repo, state_dir=sdir, slot_key="2026-12-01T09:00Z", runner_fn=fake_runner)
            self.assertEqual(res2["status"], "already_claimed")

    def test_quota_failover_and_human_inbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            sdir = Path(ctl.init_workspace(repo_root=repo)["state_dir"])
            ctl.add_task(
                task_id="daily-sync",
                name="Daily Sync",
                cron="CRON_TZ=Asia/Shanghai 30 9 * * *",
                prompt_text="Sync state and report blockers.",
                repo_root=repo,
                state_dir=sdir,
            )

            seen_runners: list[str] = []
            dsh_output = {"text": "NEEDS_HUMAN_INPUT: Confirm landing hero copy layout"}

            def fake_runner(cmd, stdin_text, cwd, timeout_s):
                rname = cmd[0]
                seen_runners.append(rname)
                if rname == "agy":
                    return subprocess.CompletedProcess(cmd, 1, "", "429 RESOURCE_EXHAUSTED: quota exceeded")
                return subprocess.CompletedProcess(cmd, 0, dsh_output["text"], "")

            t1 = dt.datetime(2026, 12, 1, 1, 32, tzinfo=dt.timezone.utc)  # 09:32 Asia/Shanghai
            tick1 = ctl.run_tick(repo_root=repo, state_dir=sdir, now_utc=t1, runner_fn=fake_runner)
            item = tick1["triggered"][0]
            self.assertEqual(seen_runners, ["agy", "dsh"])
            self.assertEqual(item["status"], "needs_human_input")
            self.assertEqual(item["runner"], "dsh")

            inbox_text = (sdir / "inbox" / "REVIEW_INBOX.md").read_text(encoding="utf-8")
            self.assertIn("Confirm landing hero copy layout", inbox_text)
            rev_id = item["review_item"]["item_id"]

            # Next run skips cooled-down agy and resolves review cleanly
            seen_runners.clear()
            dsh_output["text"] = "Completed sync without blockers"
            res2 = ctl.execute_task(
                task_id="daily-sync",
                repo_root=repo,
                state_dir=sdir,
                slot_key="2026-12-01T02:00Z",
                now_utc=t1 + dt.timedelta(minutes=2),
                runner_fn=fake_runner,
            )
            self.assertEqual(seen_runners, ["dsh"])
            self.assertEqual(res2["status"], "succeeded")
            self.assertTrue(ctl.resolve_review_item(sdir, rev_id)["resolved"])
            self.assertIn("No pending human review items.", (sdir / "inbox" / "REVIEW_INBOX.md").read_text(encoding="utf-8"))

    def test_retire_and_cross_os_install_decommission(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "project-x"
            repo.mkdir()
            (repo / ".env").write_text("API_KEY=secret-do-not-leak\nBOT_TOKEN=xyz\n", encoding="utf-8")
            home = root / "home"
            backup_dir = root / "backups"
            sdir = Path(ctl.init_workspace(repo_root=repo)["state_dir"])

            ctl.add_task(task_id="legacy-job", name="Legacy", cron="CRON_TZ=UTC 0 1 * * *", prompt_text="legacy", repo_root=repo, state_dir=sdir)
            ctl.acquire_slot_lease(sdir, task_id="legacy-job", slot_key="2026-12-01T01:00Z", trigger_source="manual", operator_tz="UTC")

            # Mocked Windows, Linux, and macOS install/uninstall cycles
            win_active = {"on": False}

            def fake_win(cmd, **_kwargs):
                sub = cmd[1].lower()
                if sub == "/create":
                    win_active["on"] = True
                    return subprocess.CompletedProcess(cmd, 0, "SUCCESS", "")
                if sub == "/delete":
                    win_active["on"] = False
                    return subprocess.CompletedProcess(cmd, 0, "SUCCESS", "")
                return subprocess.CompletedProcess(cmd, 0 if win_active["on"] else 1, "", "")

            self.assertTrue(ctl.install_scheduler(repo_root=repo, state_dir=sdir, platform="windows", cmd_runner=fake_win)["ok"])
            self.assertTrue(win_active["on"])
            dec = ctl.decommission_host(repo_root=repo, state_dir=sdir, backup_dest=str(backup_dir), platform="windows", cmd_runner=fake_win)
            self.assertTrue(dec["ok"])
            self.assertFalse(win_active["on"])
            self.assertEqual(dec["env_key_names"], ["API_KEY", "BOT_TOKEN"])
            self.assertTrue(Path(dec["backup_zip"]).is_file())

            # Mocked Linux crontab
            cron_buf = {"txt": ""}

            def fake_cron(cmd, stdin_text=None):
                if cmd[1] == "-l":
                    return subprocess.CompletedProcess(cmd, 0, cron_buf["txt"], "")
                cron_buf["txt"] = stdin_text or ""
                return subprocess.CompletedProcess(cmd, 0, "", "")

            self.assertTrue(ctl.install_scheduler(repo_root=repo, state_dir=sdir, platform="linux", cmd_runner=fake_cron)["ok"])
            self.assertIn("AGENT_SCHEDULER_", cron_buf["txt"])
            self.assertTrue(ctl.uninstall_scheduler(repo_root=repo, state_dir=sdir, platform="linux", cmd_runner=fake_cron)["ok"])
            self.assertNotIn("AGENT_SCHEDULER_", cron_buf["txt"])

            # Mocked macOS launchctl
            def fake_mac(cmd, **_kwargs):
                return subprocess.CompletedProcess(cmd, 0, "", "")

            mac_inst = ctl.install_scheduler(repo_root=repo, state_dir=sdir, platform="macos", home_dir=home, cmd_runner=fake_mac)
            self.assertTrue(mac_inst["ok"])
            plist_file = home / "Library" / "LaunchAgents" / f"{mac_inst['identifier']}.plist"
            self.assertTrue(plist_file.is_file())
            self.assertTrue(ctl.uninstall_scheduler(repo_root=repo, state_dir=sdir, platform="macos", home_dir=home, cmd_runner=fake_mac)["ok"])
            self.assertFalse(plist_file.exists())

            # Retire keeps slot_leases history and removes prompt when --purge-files is set
            ret = ctl.retire_task("legacy-job", reason="obsolete", purge_files=True, state_dir=sdir)
            self.assertTrue(ret["ok"])
            self.assertTrue(ret["history_retained"])
            self.assertFalse((sdir / "prompts" / "legacy-job.md").exists())
            reg = json.loads((sdir / "registry.json").read_text(encoding="utf-8"))
            self.assertEqual(reg["automations"], [])
            self.assertEqual(len(reg["retired_automations"]), 1)

    def test_export_plugin_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "plugin-out"
            res = ctl.export_plugin(dest)
            self.assertTrue(res["ok"])
            manifest = json.loads((dest / "plugin.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["name"], "multi-agent-scheduler")
            self.assertTrue((dest / "rules" / "AGENTS.md").is_file())
            self.assertTrue((dest / "skills" / "multi-agent-scheduler" / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()

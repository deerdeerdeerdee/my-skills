# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "tzdata>=2024.1",
#   "pyyaml>=6.0",
# ]
# ///
"""Unit tests for portable multi-agent-scheduler."""
from __future__ import annotations

import contextlib
import copy
import datetime as dt
import io
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scheduler_ctl as ctl  # noqa: E402
from agent_scheduler_pkg import config_store, quality_gate, repo_adapter, runner_engine, web_console  # noqa: E402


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
            self.assertEqual(res["version"], "1.2.0")
            self.assertTrue(res["config_json_untouched"])
            manifest = json.loads((dest / "plugin.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["name"], "multi-agent-scheduler")
            self.assertEqual(manifest["version"], "1.2.0")
            self.assertTrue((dest / "rules" / "AGENTS.md").is_file())
            self.assertTrue((dest / "skills" / "multi-agent-scheduler" / "SKILL.md").is_file())

    def test_runner_profiles_and_output_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            last_msg = root / "codex_last.txt"
            overlay = root / "overlay.yaml"
            overlay.write_text('[{"id": "agent-default-model", "config": {}}]', encoding="utf-8")

            agy_cmd, agy_stdin, _ = ctl.build_runner_invocation(
                "agy",
                "agy",
                "say hi",
                repo,
                profile_cfg={"mode": "accept-edits", "skip_permissions": True},
            )
            self.assertIn("--mode", agy_cmd)
            self.assertIn("accept-edits", agy_cmd)
            self.assertIn("--dangerously-skip-permissions", agy_cmd)
            self.assertEqual(json.loads(agy_stdin), {"event": "user", "message": {"content": "say hi"}})

            codex_cmd, codex_stdin, _ = ctl.build_runner_invocation(
                "codex",
                "codex",
                "run check",
                repo,
                profile_cfg={
                    "model": "gpt-custom",
                    "reasoning_effort": "high",
                    "approve_for_me": True,
                },
                output_last_path=last_msg,
            )
            self.assertIn("-m", codex_cmd)
            self.assertIn("gpt-custom", codex_cmd)
            self.assertIn('model_reasoning_effort="high"', codex_cmd)
            self.assertNotIn("-s", codex_cmd)
            self.assertIn("--dangerously-bypass-approvals-and-sandbox", codex_cmd)
            self.assertNotIn("--approve-for-me", codex_cmd)
            self.assertIn("mcp_servers.node_repl.enabled=false", codex_cmd)
            self.assertEqual(codex_stdin, "run check")

            codex_cmd_afm, _, _ = ctl.build_runner_invocation(
                "codex",
                "codex",
                "run check",
                repo,
                profile_cfg={
                    "model": "gpt-custom",
                    "reasoning_effort": "medium",
                    "bypass_sandbox": False,
                    "disable_node_repl": False,
                    "approve_for_me": True,
                },
            )
            self.assertIn("--approve-for-me", codex_cmd_afm)
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", codex_cmd_afm)
            self.assertNotIn("mcp_servers.node_repl.enabled=false", codex_cmd_afm)

            claude_cmd, _, _ = ctl.build_runner_invocation(
                "claude",
                "claude",
                "summarize",
                repo,
                profile_cfg={
                    "model": "sonnet-custom",
                    "effort": "max",
                    "permission_mode": "bypassPermissions",
                    "allowed_tools": "Read,Write",
                },
            )
            self.assertIn("--model", claude_cmd)
            self.assertIn("sonnet-custom", claude_cmd)
            self.assertIn("--effort", claude_cmd)
            self.assertIn("max", claude_cmd)
            self.assertIn("--permission-mode", claude_cmd)
            self.assertIn("bypassPermissions", claude_cmd)
            self.assertIn("--allowedTools", claude_cmd)

            dsh_cmd, _, _ = ctl.build_runner_invocation(
                "dsh",
                "dsh",
                "run task",
                repo,
                overlay_path=overlay,
            )
            self.assertIn("--patch", dsh_cmd)
            self.assertIn(str(overlay.resolve()), dsh_cmd)

            dsh_parsed = ctl._parse_runner_output(
                "dsh",
                subprocess.CompletedProcess(["dsh"], 0, '{"type":"final","response":"{\\"status\\":\\"ok\\"}"}\n', ""),
            )
            self.assertTrue(dsh_parsed["ok"])
            self.assertIn("status", dsh_parsed["response_text"])

            agy_parsed = ctl._parse_runner_output(
                "agy",
                subprocess.CompletedProcess(
                    ["agy"],
                    0,
                    '{"event":"init","conversation_id":"conv-1"}\n'
                    '{"event":"result","result":{"status":"SUCCESS","response":"all good"}}\n',
                    "",
                ),
            )
            self.assertTrue(agy_parsed["ok"])
            self.assertEqual(agy_parsed["response_text"], "all good")
            self.assertEqual(agy_parsed["session_id"], "conv-1")

            claude_err = ctl._parse_runner_output(
                "claude",
                subprocess.CompletedProcess(["claude"], 0, '{"result":"quota exhausted","is_error":true}', ""),
            )
            self.assertFalse(claude_err["ok"])
            self.assertIn("quota exhausted", claude_err["error"])

    def test_dsh_dynamic_discovery_yaml_off_max_and_official_toggle(self) -> None:
        import yaml

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            state = root / "state"
            dsh_home = root / "dsh_home"
            repo.mkdir()
            (dsh_home / "profiles" / "headless").mkdir(parents=True)
            (dsh_home / "profiles" / "desktop").mkdir(parents=True)

            headless_entries = [
                {
                    "id": "llm-pi-ai",
                    "config": {
                        "providers": {
                            "provider-a": {
                                "displayName": "Provider A",
                                "api": "openai-responses",
                                "baseURL": "https://provider-a.example/v1",
                                "apiKeyEnv": "PROVIDER_A_KEY",
                                "models": [
                                    {
                                        "id": "deepseek-v4.1-flash",
                                        "name": "DeepSeek Flash",
                                        "reasoningEfforts": {
                                            False: None,
                                            "low": "low",
                                            "medium": "medium",
                                            "high": "high",
                                        },
                                    }
                                ],
                            }
                        }
                    },
                }
            ]
            desktop_entries = [
                {
                    "id": "llm-pi-ai",
                    "config": {
                        "providers": {
                            "provider-a": {
                                "displayName": "Provider A",
                                "api": "openai-responses",
                                "baseURL": "https://provider-a.example/v1",
                                "apiKeyEnv": "PROVIDER_A_KEY",
                                "models": [
                                    {
                                        "id": "deepseek-v4.1-flash",
                                        "name": "DeepSeek Flash",
                                        "reasoningEfforts": {
                                            False: None,
                                            "low": "low",
                                            "medium": "medium",
                                            "high": "high",
                                            "max": "max",
                                        },
                                    }
                                ],
                            },
                            "desktop-relay": {
                                "displayName": "Desktop Relay",
                                "api": "anthropic-messages",
                                "baseURL": "https://relay.example/v1",
                                "apiKeyEnv": "RELAY_KEY",
                                "models": [
                                    {
                                        "id": "claude-custom",
                                        "name": "Claude Custom",
                                        "reasoningEfforts": {"high": "high"},
                                    }
                                ],
                            },
                        }
                    },
                }
            ]
            (dsh_home / "profiles" / "headless" / "cordis.patch.yml").write_text(
                yaml.safe_dump(headless_entries, sort_keys=False), encoding="utf-8"
            )
            (dsh_home / "profiles" / "desktop" / "cordis.patch.yml").write_text(
                yaml.safe_dump(desktop_entries, sort_keys=False), encoding="utf-8"
            )
            (dsh_home / ".credentials.yaml").write_text(
                "version: 1\nrecords:\n  PROVIDER_A_KEY: placeholder-key-a\n  RELAY_KEY: placeholder-key-b\n  DEEPSEEK_API_KEY: placeholder-ds-official\n",
                encoding="utf-8",
            )

            ctl.init_workspace(repo_root=repo, state_dir=state)
            discovered = ctl.discover_dsh_providers(dsh_home=dsh_home)
            self.assertIn("provider-a", discovered)
            self.assertIn("desktop-relay", discovered)
            self.assertIn("deepseek-official", discovered)

            routes = ctl.resolve_dsh_routes(
                {"auto_discover_providers": True, "routes": []},
                dsh_home=dsh_home,
            )
            route_providers = [item["provider"] for item in routes]
            self.assertIn("provider-a", route_providers)
            self.assertIn("desktop-relay", route_providers)

            patch_path, eff_used = ctl._build_dsh_overlay_patch(
                state,
                profile="headless",
                provider="provider-a",
                model="deepseek-v4.1-flash",
                reasoning_effort="max",
                fallback_reasoning_effort="high",
                dsh_home=dsh_home,
            )
            self.assertEqual(eff_used, "max")
            raw_patch = patch_path.read_text(encoding="utf-8")
            self.assertNotIn("false:", raw_patch.lower())
            overlay_entries = json.loads(raw_patch)
            pi_entry = next(e for e in overlay_entries if e.get("id") == "llm-pi-ai")
            effort_map = (
                pi_entry["config"]["providers"]["provider-a"]["models"][0]["reasoningEfforts"]
            )
            self.assertIn("off", effort_map)
            self.assertIsNone(effort_map["off"])
            self.assertEqual(effort_map["max"], "max")

            official_res = ctl.configure_dsh_routes(
                state,
                enable_official=True,
                official_model="deepseek-flash",
                official_effort="max",
                official_priority="first",
                dsh_home=dsh_home,
            )
            self.assertTrue(official_res["ok"])
            self.assertEqual(official_res["effective_routes"][0]["provider"], "deepseek-official")

            official_patch_path, off_eff = ctl._build_dsh_overlay_patch(
                state,
                profile="headless",
                provider="deepseek-official",
                model="deepseek-flash",
                reasoning_effort="max",
                dsh_home=dsh_home,
            )
            self.assertEqual(off_eff, "max")
            official_entries = json.loads(official_patch_path.read_text(encoding="utf-8"))
            entry_ids = {e.get("id") for e in official_entries}
            self.assertIn("llm-deepseek", entry_ids)
            self.assertIn("agent-default-model", entry_ids)

            calls: list[list[str]] = []

            def effort_fallback_runner(cmd, stdin_text, cwd, timeout_seconds):
                calls.append(cmd)
                if len(calls) == 1:
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        '{"type":"error","message":"UNSUPPORTED_REASONING_EFFORT: max not supported"}',
                        "",
                    )
                return subprocess.CompletedProcess(cmd, 0, '{"type":"final","response":"fallback-ok"}', "")

            dsh_res = ctl._execute_dsh_with_routes(
                binary="dsh",
                prompt="hello",
                repo_root=repo,
                state_dir=state,
                timeout_s=60,
                prof={
                    "auto_discover_providers": False,
                    "fallback_reasoning_effort": "high",
                    "routes": [
                        {
                            "provider": "provider-a",
                            "model": "deepseek-v4.1-flash",
                            "effort": "max",
                            "enabled": True,
                        }
                    ],
                },
                exec_fn=effort_fallback_runner,
                dsh_home=dsh_home,
            )
            self.assertTrue(dsh_res["ok"])
            self.assertEqual(dsh_res["effort_used"], "high")
            self.assertEqual(dsh_res["response_text"], "fallback-ok")
            self.assertEqual(len(calls), 2)

    def test_async_tick_smoke_test_and_reset_health(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            state = root / "state"
            repo.mkdir()
            ctl.init_workspace(repo_root=repo, state_dir=state)
            ctl.add_task(
                task_id="demo_async",
                name="Demo Async Task",
                cron="*/5 * * * *",
                prompt_text="reply ok",
                timeout_seconds=60,
                repo_root=repo,
                state_dir=state,
            )

            spawned: list[dict[str, object]] = []

            def fake_spawner(*, task_id, slot_key, repo_root, state_dir):
                spawned.append({"task_id": task_id, "slot_key": slot_key})
                return 43210

            tick_now = dt.datetime(2026, 12, 1, 10, 5, tzinfo=dt.timezone.utc)
            res1 = ctl.run_tick(
                repo_root=repo,
                state_dir=state,
                now_utc=tick_now,
                dispatch_async=True,
                spawner_fn=fake_spawner,
            )
            self.assertEqual(len(spawned), 1)
            self.assertEqual(res1["triggered"][0]["status"], "dispatched_async")
            self.assertEqual(res1["triggered"][0]["pid"], 43210)

            pre_exec = ctl.peek_slot_status(
                state,
                task_id="demo_async",
                slot_key=str(spawned[0]["slot_key"]),
                now_utc=tick_now,
            )
            self.assertFalse(pre_exec["claimed"])

            # Simulate worker finishing the slot with an immediate clean runner
            exec_res = ctl.execute_task(
                task_id="demo_async",
                repo_root=repo,
                state_dir=state,
                slot_key=str(spawned[0]["slot_key"]),
                now_utc=tick_now,
                runner_override="claude",
                runner_fn=lambda cmd, stdin_text, cwd, timeout_seconds: subprocess.CompletedProcess(
                    cmd, 0, '{"result":"done","is_error":false}', ""
                ),
            )
            self.assertEqual(exec_res["status"], "succeeded")

            post_exec = ctl.peek_slot_status(
                state,
                task_id="demo_async",
                slot_key=str(spawned[0]["slot_key"]),
                now_utc=tick_now,
            )
            self.assertTrue(post_exec["claimed"])
            self.assertEqual(post_exec["status"], "succeeded")

            res2 = ctl.run_tick(
                repo_root=repo,
                state_dir=state,
                now_utc=tick_now,
                dispatch_async=True,
                spawner_fn=fake_spawner,
            )
            self.assertEqual(len(spawned), 1)
            self.assertEqual(res2["triggered"][0]["status"], "already_succeeded")

            ctl.record_runner_result(state, runner="claude", ok=False, error="quota", quota_hit=True, cooldown_minutes=30, now_utc=tick_now)
            health_before = ctl.get_runner_health(state, now_utc=tick_now)
            self.assertTrue(health_before["claude"]["in_cooldown"])
            cleared = ctl.reset_runner_health(state, "claude")
            self.assertEqual(cleared, 1)
            health_after = ctl.get_runner_health(state, now_utc=tick_now)
            self.assertFalse(health_after["claude"]["in_cooldown"])

            with mock.patch.object(ctl.shutil, "which", return_value="claude"):
                smoke = ctl.smoke_test_runner(
                    "claude",
                    repo_root=repo,
                    state_dir=state,
                    runner_fn=lambda cmd, stdin_text, cwd, timeout_seconds: subprocess.CompletedProcess(
                        cmd,
                        0,
                        '{"result":"{\\"ok\\":true,\\"runner\\":\\"claude\\"}","is_error":false}',
                        "",
                    ),
                )
            self.assertTrue(smoke["ok"])

    def test_windows_silent_pythonw_bypasses_cui_shim_and_suppresses_child_windows(self) -> None:
        def _make_minimal_pe(subsystem: int) -> bytes:
            buf = bytearray(0x200)
            buf[0:2] = b"MZ"
            pe_off = 0x80
            struct.pack_into("<I", buf, 0x3C, pe_off)
            buf[pe_off : pe_off + 4] = b"PE\x00\x00"
            opt_off = pe_off + 24
            struct.pack_into("<H", buf, opt_off, 0x20B)
            struct.pack_into("<H", buf, opt_off + 68, subsystem)
            return bytes(buf)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            state = root / "state"
            fake_venv = root / "ephemeral-venv"
            fake_base = root / "uv-base"
            (fake_venv / "Scripts").mkdir(parents=True, exist_ok=True)
            fake_base.mkdir(parents=True, exist_ok=True)
            repo.mkdir(parents=True, exist_ok=True)

            fake_py = fake_venv / "Scripts" / "python.exe"
            fake_py.write_bytes(_make_minimal_pe(3))
            cui_pyw = fake_venv / "Scripts" / "pythonw.exe"
            cui_pyw.write_bytes(_make_minimal_pe(3))
            gui_pyw = fake_base / "pythonw.exe"
            gui_pyw.write_bytes(_make_minimal_pe(2))
            (fake_venv / "pyvenv.cfg").write_text(f"home = {fake_base}\n", encoding="utf-8")
            empty_exe = root / "empty.exe"
            empty_exe.write_bytes(b"")

            self.assertIs(ctl.is_windows_gui_pe(cui_pyw), False)
            self.assertIs(ctl.is_windows_gui_pe(gui_pyw), True)
            self.assertIsNone(ctl.is_windows_gui_pe(empty_exe))

            ctl.init_workspace(repo_root=repo, state_dir=state)
            seen_schtasks: list[list[str]] = []

            def fake_schtasks(cmd, **_kwargs):
                seen_schtasks.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, "SUCCESS", "")

            with mock.patch.object(ctl.sys, "executable", str(fake_py)), \
                 mock.patch.object(ctl.sys, "base_prefix", str(fake_base)), \
                 mock.patch.object(ctl.sys, "platform", "win32"), \
                 mock.patch.object(ctl.shutil, "which", return_value=None):
                resolved = ctl.resolve_windows_pythonw(repo_root=repo)
                self.assertEqual(Path(resolved), gui_pyw)

                inst = ctl.install_scheduler(
                    repo_root=repo,
                    state_dir=state,
                    interval_minutes=5,
                    platform="windows",
                    cmd_runner=fake_schtasks,
                )
                self.assertTrue(inst["ok"], inst)
                self.assertEqual(Path(inst["tick_python"]), gui_pyw)
                self.assertIs(inst["tick_python_gui"], True)
                self.assertIn(f'"{gui_pyw}"', seen_schtasks[-1][-1])

                wrapper_txt = (state / "bin" / "tick-hidden.pyw").read_text(encoding="utf-8")
                self.assertIn("CREATE_NO_WINDOW", wrapper_txt)
                self.assertIn("STARTF_USESHOWWINDOW", wrapper_txt)

                doc = ctl.build_doctor_report(repo_root=repo, state_dir=state, platform="windows")
                self.assertEqual(Path(doc["tick_python"]), gui_pyw)
                self.assertIs(doc["tick_python_gui"], True)

                precheck_calls: list[dict] = []

                def fake_run(cmd, **kwargs):
                    precheck_calls.append({"cmd": cmd, "kwargs": dict(kwargs)})
                    return subprocess.CompletedProcess(cmd, 10, "skip", "")

                with mock.patch.object(ctl.subprocess, "run", side_effect=fake_run):
                    should_run, _ = ctl._run_precheck("echo check", repo)
                self.assertFalse(should_run)
                self.assertTrue(int(precheck_calls[0]["kwargs"]["creationflags"]) & 0x08000000)

                spawn_calls: list[dict] = []

                def fake_popen(cmd, **kwargs):
                    spawn_calls.append({"cmd": list(cmd), "kwargs": dict(kwargs)})
                    return mock.MagicMock(pid=54321)

                with mock.patch.object(ctl.subprocess, "Popen", side_effect=fake_popen):
                    pid = ctl._spawn_detached_task(
                        task_id="job-1",
                        slot_key="2026-12-01T12:00Z",
                        repo_root=repo,
                        state_dir=state,
                    )
                self.assertEqual(pid, 54321)
                p_flags = int(spawn_calls[0]["kwargs"]["creationflags"])
                self.assertTrue(p_flags & 0x08000000)  # CREATE_NO_WINDOW
                self.assertFalse(p_flags & 0x00000008)  # DETACHED_PROCESS must not be combined

    def test_priority_override_queue_lifecycle_prompt_injection_and_inbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            state = repo / ".agent-scheduler"
            repo.mkdir()
            ctl.init_workspace(repo_root=repo, state_dir=state)
            ctl.add_task(
                task_id="outbox-sync",
                name="Outbox Sync",
                cron="CRON_TZ=UTC 0 9 * * 1-5",
                prompt_text="Process routine queue.",
                precheck_cmd=(
                    f'"{sys.executable}" -c "import os, sys; '
                    "sys.exit(0 if int(os.environ.get('SCHEDULER_PRIORITY_COUNT', '0')) > 0 else 10)\""
                ),
                repo_root=repo,
                state_dir=state,
            )

            now = dt.datetime(2026, 12, 2, 9, 0, tzinfo=dt.timezone.utc)
            due_add = ctl.enqueue_priority_item(
                state,
                task_id="outbox-sync",
                item_id="prio-due-1",
                title="Resend verified contact",
                payload={"target": "alice@example.org", "mode": "override"},
                approved_by="Alice",
                now_utc=now,
            )
            self.assertTrue(due_add["ok"])
            future_add = ctl.enqueue_priority_item(
                state,
                task_id="outbox-sync",
                item_id="prio-future-1",
                title="Delayed hold item",
                not_before_utc="2026-12-03T09:00:00Z",
                now_utc=now,
            )
            self.assertTrue(future_add["ok"])

            self.assertEqual(len(ctl.list_priority_items(state, task_id="outbox-sync", due_only=True, now_utc=now)), 1)
            inbox_txt = (state / "inbox" / "REVIEW_INBOX.md").read_text(encoding="utf-8")
            self.assertIn("Pending priority items: 2", inbox_txt)
            self.assertIn("Resend verified contact", inbox_txt)
            doc = ctl.build_doctor_report(repo_root=repo, state_dir=state)
            self.assertEqual(doc["pending_priority_items"], 2)

            seen_prompts: list[str] = []

            def ok_runner(cmd: list[str], stdin_text: str, _cwd: Path, _timeout: int) -> subprocess.CompletedProcess[str]:
                seen_prompts.append(stdin_text)
                return subprocess.CompletedProcess(cmd, 0, stdout="Done override", stderr="")

            with mock.patch.object(ctl, "resolve_runner_binary", return_value="dsh"):
                res = ctl.execute_task(
                    task_id="outbox-sync",
                    repo_root=repo,
                    state_dir=state,
                    slot_key="2026-12-02T09:00Z",
                    now_utc=now,
                    runner_fn=ok_runner,
                )
            self.assertEqual(res["status"], "succeeded", res)
            self.assertEqual(len(seen_prompts), 1)
            self.assertIn("[PRIORITY OVERRIDE QUEUE]", seen_prompts[0])
            self.assertIn("prio-due-1", seen_prompts[0])
            self.assertIn("alice@example.org", seen_prompts[0])
            self.assertNotIn("prio-future-1", seen_prompts[0])

            done = ctl.update_priority_item_status(state, "prio-due-1", status="done", note="sent", now_utc=now)
            self.assertTrue(done["ok"])
            self.assertEqual(done["item"]["status"], "done")
            self.assertEqual(len(ctl.list_priority_items(state, task_id="outbox-sync", due_only=True, now_utc=now)), 0)

    def test_desktop_app_probe_autolaunch_and_zero_token_handoff(self) -> None:
        seen_cmds: list[list[str] | str] = []

        def immediate_ok(cmd: list[str] | str, _timeout: int) -> subprocess.CompletedProcess[str]:
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(["ego-browser"], 0, stdout="ego-ready:2\n", stderr="")

        res_ok = ctl.ensure_desktop_app_ready(
            desktop_app="ego-lite",
            probe_fn=immediate_ok,
            launcher_fn=lambda _p: None,
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(res_ok["ok"])
        self.assertFalse(res_ok["launched"])
        self.assertIsInstance(seen_cmds[0], list)
        self.assertNotIn("--timeout-ms", seen_cmds[0])
        self.assertIn("listTaskSpaces()", seen_cmds[0][-1])

        calls = {"n": 0}
        launches: list[str | Path] = []

        def recover_probe(cmd: list[str] | str, _timeout: int) -> subprocess.CompletedProcess[str]:
            calls["n"] += 1
            if calls["n"] == 1:
                return subprocess.CompletedProcess(["ego-browser"], 1, stdout="", stderr="offline")
            return subprocess.CompletedProcess(["ego-browser"], 0, stdout="ego-ready:1\n", stderr="")

        res_launch = ctl.ensure_desktop_app_ready(
            desktop_app="ego-lite",
            env={"EGO_LITE_EXE": sys.executable},
            probe_fn=recover_probe,
            launcher_fn=lambda p: launches.append(p),
            sleep_fn=lambda _s: None,
            wait_seconds=4,
        )
        self.assertTrue(res_launch["ok"], res_launch)
        self.assertTrue(res_launch["launched"])
        self.assertEqual(len(launches), 1)

        gui_popen: list[dict] = []
        with mock.patch.object(ctl.subprocess, "Popen", side_effect=lambda cmd, **kw: gui_popen.append({"cmd": cmd, "kwargs": dict(kw)}) or mock.MagicMock(pid=999)):
            ctl._launch_desktop_detached(launch_target=Path(sys.executable), use_shell=False, cwd=None)
        if ctl.sys.platform == "win32":
            cflags = int(gui_popen[0]["kwargs"]["creationflags"])
            self.assertTrue(cflags & 0x00000008)  # DETACHED_PROCESS
            self.assertTrue(cflags & 0x00000200)  # CREATE_NEW_PROCESS_GROUP
            self.assertFalse(cflags & 0x08000000)  # Never CREATE_NO_WINDOW on GUI browsers

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            state = repo / ".agent-scheduler"
            repo.mkdir()
            ctl.init_workspace(repo_root=repo, state_dir=state)
            added = ctl.add_task(
                task_id="browser-job",
                name="Browser Job",
                cron="CRON_TZ=UTC 30 * * * *",
                prompt_text="Run browser automation.",
                desktop_probe_cmd="custom-probe --check",
                desktop_launch_cmd="custom-app --gui",
                desktop_wait_seconds=4,
                repo_root=repo,
                state_dir=state,
            )
            self.assertEqual(added["task"]["desktop_probe_cmd"], "custom-probe --check")
            self.assertEqual(added["task"]["desktop_launch_cmd"], "custom-app --gui")

            llm_called: list[bool] = []
            now = dt.datetime(2026, 12, 2, 9, 30, tzinfo=dt.timezone.utc)
            res_fail = ctl.execute_task(
                task_id="browser-job",
                repo_root=repo,
                state_dir=state,
                slot_key="2026-12-02T09:30Z",
                now_utc=now,
                runner_fn=lambda *_a, **_k: llm_called.append(True) or subprocess.CompletedProcess([], 0, "", ""),
                desktop_probe_fn=lambda cmd, _t: subprocess.CompletedProcess([str(cmd)], 1, stdout="", stderr="not running"),
                desktop_launcher_fn=lambda _p: None,
                sleep_fn=lambda _s: None,
            )
            self.assertTrue(res_fail["ok"])
            self.assertEqual(res_fail["status"], "needs_human_input")
            self.assertTrue(res_fail["zero_token"])
            self.assertEqual(llm_called, [])
            inbox_txt = (state / "inbox" / "REVIEW_INBOX.md").read_text(encoding="utf-8")
            self.assertIn("Desktop app not ready", inbox_txt)

    def test_v2_config_validation_snapshots_rollback_and_codex_disabled(self) -> None:
        cfg = config_store.default_global_config()
        self.assertEqual(config_store.validate_global_config(cfg), [])
        self.assertEqual(cfg["mode"], "single_primary")
        self.assertEqual(cfg["single_primary_profile"], "all-agy")
        for pname, pdata in cfg["profiles"].items():
            for tgt in pdata["targets"]:
                if tgt["agent"] == "codex":
                    self.assertFalse(tgt.get("enabled", True), f"codex must be disabled by default in {pname}")

        bad_cfg = dict(cfg, mode="invalid_mode")
        self.assertTrue(config_store.validate_global_config(bad_cfg))

        with tempfile.TemporaryDirectory() as tmp:
            gdir = Path(tmp) / "global"
            config_store.save_global_config(gdir, cfg, actor="test", reason="init", create_snapshot=False)
            res1 = config_store.set_global_mode(gdir, "canary_split", actor="test")
            self.assertTrue(res1["ok"])
            self.assertTrue(res1["snapshot_id"])
            res2 = config_store.set_global_mode(gdir, "full_tiered_split", actor="test")
            self.assertTrue(res2["ok"])

            snaps = config_store.list_config_snapshots(gdir)
            self.assertGreaterEqual(len(snaps), 2)
            rb = config_store.rollback_global_config(gdir, res2["snapshot_id"], actor="test")
            self.assertTrue(rb["ok"])
            loaded = config_store.load_global_config(gdir)
            self.assertEqual(loaded["mode"], "canary_split")

    def test_v2_modes_single_primary_canary_and_full_tiered_precedence(self) -> None:
        cfg = config_store.default_global_config()
        cfg["profiles"]["browser-pro"] = copy.deepcopy(cfg["profiles"]["all-agy"])
        cfg["profiles"]["fast-copy"] = copy.deepcopy(cfg["profiles"]["deep-work"])
        cfg["task_routes"] = {
            "ft": {
                "sweep": {"profile": "deep-work", "escalation_profile": "escalation-pro"},
                "social": {"profile": "browser-pro", "escalation_profile": "escalation-pro"},
            }
        }
        cfg["canary_tasks"] = {"ft": ["sweep"]}

        # 1. single_primary -> both route to all-agy
        cfg["mode"] = "single_primary"
        r1 = config_store.resolve_effective_profile(cfg, repo_slug="ft", task_id="sweep")
        r2 = config_store.resolve_effective_profile(cfg, repo_slug="ft", task_id="social")
        self.assertEqual(r1["profile_name"], "all-agy")
        self.assertEqual(r2["profile_name"], "all-agy")
        self.assertEqual(r1["routing_reason"], "mode:single_primary")

        # 2. canary_split -> sweep uses deep-work, social stays all-agy
        cfg["mode"] = "canary_split"
        c1 = config_store.resolve_effective_profile(cfg, repo_slug="ft", task_id="sweep")
        c2 = config_store.resolve_effective_profile(cfg, repo_slug="ft", task_id="social")
        self.assertEqual(c1["profile_name"], "deep-work")
        self.assertEqual(c1["routing_reason"], "mode:canary_selected")
        self.assertEqual(c2["profile_name"], "all-agy")

        # 3. full_tiered_split -> each uses configured profile unless circuit-broken or forced
        cfg["mode"] = "full_tiered_split"
        f2 = config_store.resolve_effective_profile(cfg, repo_slug="ft", task_id="social")
        self.assertEqual(f2["profile_name"], "browser-pro")
        broken = config_store.resolve_effective_profile(cfg, repo_slug="ft", task_id="sweep", circuit_broken=True)
        self.assertEqual(broken["profile_name"], "all-agy")
        self.assertEqual(broken["routing_reason"], "circuit_breaker_primary")
        forced = config_store.resolve_effective_profile(
            cfg, repo_slug="ft", task_id="sweep", circuit_broken=True, force_profile="fast-copy"
        )
        self.assertEqual(forced["profile_name"], "fast-copy")

    def test_v2_multi_target_failover_balance_403_and_503_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gdir = Path(tmp) / "global"
            repo = Path(tmp) / "repo"
            repo.mkdir()
            sdir = repo / ".agent-scheduler"
            sdir.mkdir()
            cfg = config_store.default_global_config()
            config_store.save_global_config(gdir, cfg, create_snapshot=False)
            now = dt.datetime(2026, 12, 8, 6, 0, tzinfo=dt.timezone.utc)

            calls: list[str] = []

            def fake_invoke(spec: dict) -> dict:
                pkey = spec["provider_key"]
                calls.append(pkey)
                if pkey == "dsh:xcodexs02x":
                    return {"ok": False, "error": "dsh: AUTH: API error (403): INSUFFICIENT_BALANCE"}
                if pkey == "dsh:qimux03x":
                    return {"ok": False, "error": "dsh: SERVER: API error (503): Service temporarily unavailable"}
                if pkey == "dsh:codekey":
                    return {"ok": True, "response_text": "codekey ok", "provider_used": "codekey"}
                return {"ok": False, "error": "unexpected"}

            res = runner_engine.execute_profile_targets(
                global_dir=gdir,
                global_cfg=cfg,
                profile_name="deep-work",
                prompt="test prompt",
                repo_root=repo,
                state_dir=sdir,
                invoke_target_fn=fake_invoke,
                now_utc=now,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["provider_used"], "codekey")
            self.assertEqual(calls, ["dsh:xcodexs02x", "dsh:qimux03x", "dsh:codekey"])

            health = runner_engine.get_provider_health(gdir, now_utc=now + dt.timedelta(minutes=5))
            self.assertEqual(health["dsh:xcodexs02x"]["status"], "disabled_balance")
            self.assertTrue(health["dsh:qimux03x"]["in_cooldown"])
            self.assertEqual(health["dsh:codekey"]["status"], "healthy")

            # Subsequent call skips disabled_balance + cooldown directly to codekey
            calls.clear()
            res2 = runner_engine.execute_profile_targets(
                global_dir=gdir,
                global_cfg=cfg,
                profile_name="deep-work",
                prompt="test prompt 2",
                repo_root=repo,
                state_dir=sdir,
                invoke_target_fn=fake_invoke,
                now_utc=now + dt.timedelta(minutes=5),
            )
            self.assertTrue(res2["ok"])
            self.assertEqual(calls, ["dsh:codekey"])
            self.assertEqual(runner_engine.reset_provider_health(gdir), 3)

    def test_v2_provider_concurrency_semaphore_spills_and_recovers_expired_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gdir = Path(tmp) / "global"
            repo = Path(tmp) / "repo"
            repo.mkdir()
            sdir = repo / ".agent-scheduler"
            sdir.mkdir()
            cfg = config_store.default_global_config()
            config_store.save_global_config(gdir, cfg, create_snapshot=False)
            now = dt.datetime(2026, 12, 8, 6, 0, tzinfo=dt.timezone.utc)

            # Expired slot should be pruned automatically
            stale = runner_engine.try_acquire_provider_slot(
                gdir, "dsh:xcodexs02x", 2, owner="old", ttl_seconds=10, now_utc=now - dt.timedelta(seconds=20)
            )
            self.assertIsNotNone(stale)
            s1 = runner_engine.try_acquire_provider_slot(gdir, "dsh:xcodexs02x", 2, owner="w1", ttl_seconds=120, now_utc=now)
            s2 = runner_engine.try_acquire_provider_slot(gdir, "dsh:xcodexs02x", 2, owner="w2", ttl_seconds=120, now_utc=now)
            s3 = runner_engine.try_acquire_provider_slot(gdir, "dsh:xcodexs02x", 2, owner="w3", ttl_seconds=120, now_utc=now)
            self.assertIsNotNone(s1)
            self.assertIsNotNone(s2)
            self.assertIsNone(s3)

            seen: list[str] = []
            res = runner_engine.execute_profile_targets(
                global_dir=gdir,
                global_cfg=cfg,
                profile_name="deep-work",
                prompt="parallel shard",
                repo_root=repo,
                state_dir=sdir,
                invoke_target_fn=lambda sp: seen.append(sp["provider_key"]) or {"ok": True, "response_text": "done"},
                now_utc=now,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(seen, ["dsh:qimux03x"])
            self.assertTrue(any(a.get("skipped") == "at_max_concurrency" for a in res["attempts"]))

            runner_engine.release_provider_slot(gdir, s1)
            runner_engine.release_provider_slot(gdir, s2)
            self.assertEqual(runner_engine.list_active_provider_slots(gdir, now_utc=now), [])

    def test_v2_run_subprocess_tree_kills_process_tree_on_timeout(self) -> None:
        killed_pids: list[int] = []
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            t0 = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                runner_engine.run_subprocess_tree(
                    [sys.executable, "-c", "import time; time.sleep(15)"],
                    "",
                    cwd,
                    0.4,
                    kill_tree_fn=lambda pid: killed_pids.append(pid),
                )
            self.assertEqual(len(killed_pids), 1)
            self.assertLess(time.monotonic() - t0, 4.0)

            # Verify default OS tree killer returns promptly without hanging
            t1 = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                runner_engine.run_subprocess_tree(
                    [sys.executable, "-c", "import time; time.sleep(15)"],
                    "",
                    cwd,
                    0.4,
                )
            self.assertLess(time.monotonic() - t1, 5.0)

    def test_v2_quality_gate_l1_l2_escalation_circuit_breaker_and_l3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gdir = Path(tmp) / "global"
            repo = Path(tmp) / "repo"
            repo.mkdir()
            sdir = repo / ".agent-scheduler"
            sdir.mkdir()
            cfg = config_store.default_global_config()
            cfg["mode"] = "full_tiered_split"
            config_store.save_global_config(gdir, cfg, create_snapshot=False)
            now = dt.datetime(2026, 12, 8, 7, 0, tzinfo=dt.timezone.utc)

            # Case A: L1 fails on deep-work (initial + 1 retry), escalates to escalation-pro (agy) and passes
            l1_calls = {"n": 0}
            invoked_profiles: list[str] = []

            def fake_invoker_a(spec: dict) -> dict:
                invoked_profiles.append(spec["provider_key"])
                return {"ok": True, "response_text": "escalated output"}

            def fake_l1_a() -> dict:
                l1_calls["n"] += 1
                if l1_calls["n"] <= 2:
                    return {"ok": False, "score": 40, "hard_fails": ["missing evidence"], "anomaly_flags": []}
                return {"ok": True, "score": 98, "hard_fails": [], "anomaly_flags": []}

            routing_a = config_store.resolve_effective_profile(
                cfg, repo_slug="ft", task_id="qual", task_entry={"default_profile": "deep-work"}
            )
            res_a = quality_gate.run_with_quality_gate(
                global_dir=gdir,
                global_cfg=cfg,
                repo_slug="ft",
                task_id="qual",
                slot_key="2026-12-08T07:00Z",
                routing_info=routing_a,
                prompt="rate prospects",
                repo_root=repo,
                state_dir=sdir,
                verify_fn=fake_l1_a,
                invoke_target_fn=fake_invoker_a,
                now_utc=now,
            )
            self.assertTrue(res_a["ok"])
            self.assertTrue(res_a["retried_same_profile"])
            self.assertTrue(res_a["escalated"])
            self.assertEqual(res_a["profile_used"], "escalation-pro")
            self.assertEqual(res_a["breaker"]["consecutive_failures"], 1)
            self.assertFalse(res_a["breaker"]["circuit_broken"])

            # Case B: L2 anomaly review returns ESCALATE_RERUN, trips circuit breaker on 2nd non-primary escalation
            l2_l1_calls = {"n": 0}

            def fake_invoker_b(spec: dict) -> dict:
                if "[L2 READ-ONLY QUALITY AUDIT]" in spec["prompt"]:
                    return {"ok": True, "response_text": '{"verdict": "ESCALATE_RERUN", "reason": "all S-tier identical"}'}
                return {"ok": True, "response_text": "run output"}

            def fake_l1_b() -> dict:
                l2_l1_calls["n"] += 1
                if l2_l1_calls["n"] == 1:
                    return {"ok": True, "score": 95, "hard_fails": [], "anomaly_flags": ["all_s_tier_no_reject"]}
                return {"ok": True, "score": 99, "hard_fails": [], "anomaly_flags": []}

            res_b = quality_gate.run_with_quality_gate(
                global_dir=gdir,
                global_cfg=cfg,
                repo_slug="ft",
                task_id="qual",
                slot_key="2026-12-08T08:00Z",
                routing_info=routing_a,
                prompt="rate prospects",
                repo_root=repo,
                state_dir=sdir,
                verify_fn=fake_l1_b,
                invoke_target_fn=fake_invoker_b,
                now_utc=now + dt.timedelta(hours=1),
            )
            self.assertTrue(res_b["l2_invoked"])
            self.assertEqual(res_b["l2_verdict"], "ESCALATE_RERUN")
            self.assertTrue(res_b["escalated"])
            self.assertTrue(res_b["breaker"]["circuit_broken"])
            self.assertTrue(res_b["breaker"]["newly_tripped"])

            # Next resolution enforces primary profile because breaker tripped
            br = runner_engine.get_task_breaker(gdir, "ft", "qual")
            self.assertTrue(br["circuit_broken"])
            forced_primary = config_store.resolve_effective_profile(
                cfg,
                repo_slug="ft",
                task_id="qual",
                task_entry={"default_profile": "deep-work"},
                circuit_broken=br["circuit_broken"],
            )
            self.assertEqual(forced_primary["profile_name"], "all-agy")

            # L3 spot audit & scorecard
            spot = quality_gate.record_l3_spot_audit(
                gdir,
                audit_run_id=res_a["audit_run_id"],
                repo_slug="ft",
                task_id="qual",
                profile_used="escalation-pro",
                reviewer_profile="all-agy",
                score=4,
                notes="good recovery",
                now_utc=now,
            )
            self.assertTrue(spot["ok"])
            card = quality_gate.build_profile_scorecard(gdir, repo_slug="ft", days=7, now_utc=now + dt.timedelta(hours=2))
            self.assertEqual(len(card["open_circuit_breakers"]), 1)
            self.assertTrue(any(p["l3_spot_count"] == 1 for p in card["by_profile"]))

    def test_v2_cli_end_to_end_isolated_global_dir_and_execute_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project-demo"
            root.mkdir()
            sdir = root / ".agent-scheduler"
            gdir = Path(tmp) / "global-home"

            def _run_cli(args: list[str]) -> dict:
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = ctl.main(["--root", str(root), "--state-dir", str(sdir), "--global-dir", str(gdir), *args])
                out = json.loads(buf.getvalue())
                self.assertEqual(rc, 0, out)
                self.assertTrue(out.get("ok"), out)
                return out

            _run_cli(["init"])
            _run_cli(
                [
                    "add",
                    "--id",
                    "sweep-demo",
                    "--name",
                    "Sweep Demo",
                    "--cron",
                    "CRON_TZ=UTC 0 * * * *",
                    "--prompt",
                    "Inspect demo page and output JSON.",
                    "--default-profile",
                    "deep-work",
                    "--verify-cmd",
                    'python -c "import json; print(json.dumps({\'ok\': True, \'score\': 99, \'hard_fails\': [], \'anomaly_flags\': []}))"',
                ]
            )
            reg_out = _run_cli(["repo", "register", str(root), "--slug", "demo"])
            self.assertEqual(reg_out["slug"], "demo")
            _run_cli(["task-route", "set", "sweep-demo", "--repo", "demo", "--profile", "deep-work"])
            _run_cli(["task-route", "canary-add", "sweep-demo", "--repo", "demo"])
            _run_cli(["mode", "set", "canary_split"])
            _run_cli(["provider", "set-order", "qimux03x,xcodexs02x"])
            _run_cli(["provider", "set-concurrency", "qimux03x", "3"])
            _run_cli(["profile", "toggle-target", "deep-work", "claude-fallback", "--enabled", "false"])

            seen_cmds: list[list[str]] = []
            res_exec = ctl.execute_task(
                task_id="sweep-demo",
                repo_root=root,
                state_dir=sdir,
                slot_key="2026-12-08T10:00Z",
                global_dir=gdir,
                repo_slug="demo",
                runner_fn=lambda cmd, stdin, cwd, to: seen_cmds.append(cmd) or subprocess.CompletedProcess(cmd, 0, "done", ""),
                verify_fn=lambda: {"ok": True, "score": 99, "hard_fails": [], "anomaly_flags": []},
            )
            self.assertTrue(res_exec["ok"], res_exec)
            self.assertEqual(res_exec["runner"], "dsh")
            self.assertEqual(res_exec["provider_used"], "qimux03x")
            self.assertEqual(seen_cmds[0][0], "dsh")

            runs_out = _run_cli(["audit", "runs", "--repo", "demo"])
            self.assertEqual(runs_out["count"], 1)
            snaps = _run_cli(["audit", "snapshots"])
            self.assertGreaterEqual(snaps["count"], 4)
            rb = _run_cli(["audit", "rollback"])
            self.assertTrue(rb["ok"])

    def test_v2_repo_adapter_standard_and_pengbridge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gdir = root / "global"
            cfg = config_store.default_global_config()
            cfg["mode"] = "canary_split"
            config_store.save_global_config(gdir, cfg, create_snapshot=False)

            # 1. Synthetic pengbridge repo
            pb = root / "ft-repo"
            (pb / "scripts" / "automations" / "prompts").mkdir(parents=True)
            (pb / ".soho-state").mkdir(parents=True)
            (pb / "scripts" / "automation_gateway.py").write_text("# stub\n", encoding="utf-8")
            (pb / "scripts" / "automations" / "prompts" / "sweep.md").write_text("sweep prompt\n", encoding="utf-8")
            (pb / "scripts" / "automations" / "registry.json").write_text(
                json.dumps(
                    {
                        "automations": [
                            {
                                "id": "pengbridge-prospect-sweep",
                                "display_name": "Sweep",
                                "tier": "green_auto",
                                "cron": "CRON_TZ=Asia/Shanghai 10 9 * * 1-6",
                                "prompt_file": "scripts/automations/prompts/sweep.md",
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (pb / ".soho-state" / "automation-config.json").write_text(
                json.dumps({"paused_all": False, "disabled_tasks": []}), encoding="utf-8"
            )
            db = sqlite3.connect(pb / ".soho-state" / "outreach.db")
            db.execute(
                "CREATE TABLE automation_runs (run_id TEXT, task_id TEXT, status TEXT, runner TEXT, started_at_utc TEXT, zero_token INTEGER, summary TEXT)"
            )
            db.execute(
                "INSERT INTO automation_runs VALUES ('r1', 'pengbridge-prospect-sweep', 'succeeded', 'agy', '2026-12-08T01:10:00Z', 0, 'ok')"
            )
            db.commit()
            db.close()

            reg_pb = config_store.register_repo(gdir, pb, slug="ft", adapter="pengbridge")["repo"]
            snap = repo_adapter.inspect_repo(reg_pb, config_store.load_global_config(gdir), gdir)
            self.assertEqual(len(snap["tasks"]), 1)
            self.assertEqual(snap["tasks"][0]["last_run"]["runner"], "agy")
            self.assertTrue(snap["tasks"][0]["enabled"])

            repo_adapter.toggle_repo_task(reg_pb, "pengbridge-prospect-sweep", False)
            repo_adapter.set_repo_paused(reg_pb, True)
            repo_adapter.edit_repo_task(reg_pb, "pengbridge-prospect-sweep", cron="CRON_TZ=Asia/Shanghai 15 9 * * 1-6", display_name="Sweep v2")
            repo_adapter.add_repo_task(
                reg_pb,
                task_id="extra-job",
                display_name="Extra Job",
                cron="CRON_TZ=UTC 0 * * * *",
                prompt_text="Check extra.",
            )
            snap2 = repo_adapter.inspect_repo(reg_pb, config_store.load_global_config(gdir), gdir)
            self.assertTrue(snap2["paused_all"])
            self.assertEqual(len(snap2["tasks"]), 2)
            by_id = {t["id"]: t for t in snap2["tasks"]}
            self.assertFalse(by_id["pengbridge-prospect-sweep"]["enabled"])
            self.assertEqual(by_id["pengbridge-prospect-sweep"]["display_name"], "Sweep v2")

            seen_cmd: list[list[str]] = []
            trig = repo_adapter.trigger_repo_task(
                reg_pb,
                "pengbridge-prospect-sweep",
                dry_run=True,
                force_profile="deep-work",
                run_fn=lambda cmd, _cwd, _to: seen_cmd.append(cmd) or subprocess.CompletedProcess(cmd, 0, "dry ok", ""),
            )
            self.assertTrue(trig["ok"])
            self.assertIn("--dry-run", seen_cmd[0])
            self.assertIn("--force-profile", seen_cmd[0])

            ret = repo_adapter.retire_repo_task(reg_pb, "extra-job", reason="cleanup")
            self.assertTrue(ret["ok"])

            # 2. Standard repo layout
            std = root / "std-repo"
            std.mkdir()
            ctl.init_workspace(repo_root=std, state_dir=std / ".agent-scheduler")
            ctl.add_task(
                task_id="std-check",
                name="Std Check",
                cron="CRON_TZ=UTC 0 * * * *",
                prompt_text="Check std.",
                repo_root=std,
                state_dir=std / ".agent-scheduler",
            )
            reg_std = config_store.register_repo(gdir, std, slug="std", adapter="standard")["repo"]
            trig_std = repo_adapter.trigger_repo_task(reg_std, "std-check", dry_run=True, global_dir=gdir)
            self.assertTrue(trig_std["ok"])

    def test_v2_web_console_security_and_rest_apis(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gdir = root / "global"
            repo = root / "demo-repo"
            repo.mkdir()
            ctl.init_workspace(repo_root=repo, state_dir=repo / ".agent-scheduler")
            ctl.add_task(
                task_id="demo-job",
                name="Demo Job",
                cron="CRON_TZ=UTC 0 * * * *",
                prompt_text="Run demo job.",
                repo_root=repo,
                state_dir=repo / ".agent-scheduler",
            )

            smoke_calls: list[tuple[str, str]] = []
            server, _ctx, base_url = web_console.create_console_server(
                gdir,
                host="127.0.0.1",
                port=0,
                strict_port=True,
                token="secret-test-tok",
                smoke_fn=lambda r, p, _c: smoke_calls.append((r, p)) or {"ok": True, "runner": r, "provider": p, "elapsed_sec": 0.1},
                discover_dsh_fn=lambda: {"xcodexs02x": {"display_name": "灵犀渡"}},
                discover_models_fn=lambda _d, _f: {
                    "agy": ["gemini-4-neon"],
                    "dsh": ["deepseek-v4.1-flash"],
                    "claude": ["opus"],
                    "codex": ["gpt-6.1-sol"],
                },
                dsh_home=root / "empty-dsh",
            )
            port = server.server_address[1]
            origin = f"http://127.0.0.1:{port}"
            th = threading.Thread(target=server.serve_forever, daemon=True)
            th.start()

            def _req(method: str, path: str, body: dict | None = None, *, tok: str = "secret-test-tok") -> tuple[int, str]:
                headers = {}
                data = None
                if tok:
                    headers["X-Scheduler-Token"] = tok
                if body is not None:
                    headers["Content-Type"] = "application/json"
                    data = json.dumps(body).encode("utf-8")
                req = urllib.request.Request(f"{origin}{path}", data=data, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, resp.read().decode("utf-8")
                except urllib.error.HTTPError as e:
                    return e.code, e.read().decode("utf-8")

            try:
                # Token gate checks
                s_gate, gate_html = _req("GET", "/", tok="")
                self.assertEqual(s_gate, 200)
                self.assertNotIn("secret-test-tok", gate_html)
                self.assertIn("访问令牌", gate_html)

                s_unauth, _ = _req("GET", "/api/state", tok="")
                self.assertEqual(s_unauth, 403)
                s_bad, _ = _req("POST", "/api/mode", {"mode": "canary_split"}, tok="wrong")
                self.assertEqual(s_bad, 403)

                s_ok, ui_html = _req("GET", "/?token=secret-test-tok", tok="")
                self.assertEqual(s_ok, 200)
                self.assertIn('<meta name="asched-token" content="secret-test-tok">', ui_html)

                # Register repo & inspect state
                st_code, raw_reg = _req("POST", "/api/repo/register", {"path": str(repo), "slug": "demo", "adapter": "standard"})
                self.assertEqual(st_code, 200, raw_reg)
                st_code, raw_st = _req("GET", "/api/state?repo=demo")
                self.assertEqual(st_code, 200)
                st = json.loads(raw_st)
                self.assertEqual(st["selected_repo"], "demo")
                self.assertEqual(st["repo_snapshot"]["tasks"][0]["id"], "demo-job")

                # Mode + route + toggle + edit + add + dry-run
                self.assertEqual(_req("POST", "/api/mode", {"mode": "canary_split", "primary_profile": "all-agy"})[0], 200)
                self.assertEqual(
                    _req("POST", "/api/task/route", {"repo": "demo", "task_id": "demo-job", "profile": "deep-work", "in_canary": True})[0],
                    200,
                )
                self.assertEqual(_req("POST", "/api/task/toggle", {"repo": "demo", "task_id": "demo-job", "enabled": False})[0], 200)
                self.assertEqual(_req("POST", "/api/task/toggle", {"repo": "demo", "task_id": "demo-job", "enabled": True})[0], 200)
                self.assertEqual(_req("POST", "/api/task/edit", {"repo": "demo", "task_id": "demo-job", "display_name": "Demo Updated"})[0], 200)
                self.assertEqual(
                    _req("POST", "/api/task/add", {"repo": "demo", "task_id": "demo-2", "display_name": "Demo 2", "cron": "CRON_TZ=UTC 5 * * * *", "prompt_text": "hi"})[0],
                    200,
                )
                sc_run, raw_run = _req("POST", "/api/task/run", {"repo": "demo", "task_id": "demo-job", "dry_run": True})
                self.assertEqual(sc_run, 200, raw_run)

                # Profile save, provider update, smoke test, spot audit, rollback
                sc_prof, _ = _req(
                    "POST",
                    "/api/profile/save",
                    {"name": "fast-copy", "targets": [{"id": "c1", "agent": "claude", "provider": "cc-switch", "model": "opus", "effort": "max", "enabled": True}]},
                )
                self.assertEqual(sc_prof, 200)
                sc_pool, _ = _req(
                    "POST",
                    "/api/provider/update",
                    {"pool": "dsh_default", "routes": [{"provider": "xcodexs02x", "enabled": True, "max_concurrency": 3, "priority": 1}]},
                )
                self.assertEqual(sc_pool, 200)
                sc_smk, raw_smk = _req("POST", "/api/provider/smoke", {})
                self.assertEqual(sc_smk, 200)
                self.assertTrue(json.loads(raw_smk)["all_ok"])
                self.assertTrue(smoke_calls)
                self.assertEqual(
                    _req("POST", "/api/audit/spot", {"repo": "demo", "audit_run_id": "aud-1", "task_id": "demo-job", "profile_used": "deep-work", "score": 5})[0],
                    200,
                )
                self.assertEqual(_req("POST", "/api/rollback", {})[0], 200)
                self.assertEqual(_req("POST", "/api/shutdown", {})[0], 200)
            finally:
                server.shutdown()
                server.server_close()
                th.join(timeout=3)

    def test_agy_model_normalization_and_empty_effort_guard(self) -> None:
        self.assertEqual(config_store.normalize_agy_model_name("gemini-4-neon-high", "low"), "gemini-4-neon")
        self.assertEqual(config_store.normalize_agy_model_name("gemini-4-neon-xhigh", "high"), "gemini-4-neon")
        self.assertEqual(config_store.normalize_agy_model_name("gemini-4-neon-high", ""), "gemini-4-neon-high")
        self.assertEqual(config_store.normalize_agy_model_name("", "high"), "")

        cmd_norm, _, _ = ctl.build_runner_invocation(
            "agy",
            "agy",
            "hi",
            Path("."),
            profile_cfg={"model": "gemini-4-neon-high", "effort": "low"},
        )
        self.assertIn("--model", cmd_norm)
        self.assertEqual(cmd_norm[cmd_norm.index("--model") + 1], "gemini-4-neon")
        self.assertIn("--effort", cmd_norm)
        self.assertEqual(cmd_norm[cmd_norm.index("--effort") + 1], "low")

        cmd_empty, _, _ = ctl.build_runner_invocation(
            "agy",
            "agy",
            "hi",
            Path("."),
            profile_cfg={"model": "", "effort": "high"},
        )
        self.assertNotIn("--model", cmd_empty)
        self.assertNotIn("--effort", cmd_empty)

        def_cfg = config_store.default_global_config()
        for pname, pdata in (def_cfg.get("profiles") or {}).items():
            for tgt in pdata.get("targets") or []:
                if tgt.get("agent") == "agy":
                    self.assertNotIn("gemini-4-neon-high", str(tgt.get("model") or ""), f"{pname} still has suffix")
                    self.assertEqual(tgt.get("model"), "gemini-4-neon")

    def test_dsh_profile_drift_and_align_preserves_yaml_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dsh_home = Path(tmp) / "dsh"
            for prof in ("desktop", "web", "headless"):
                (dsh_home / "profiles" / prof).mkdir(parents=True, exist_ok=True)

            desktop_yml = """- insert: extra-block
  items:
    - foo
- id: other-plugin
  config:
    off: null
    enabled: true
- id: llm-pi-ai
  config:
    providers:
      codekey-copy:
        displayName: "土豆-0.15x"
        api: openai-responses
        baseURL: https://example.com/v1
        apiKeyEnv: CODEKEY_COPY_KEY
        models:
          - id: deepseek-v4.1-flash
            name: DeepSeek V4.1 Flash
            reasoningEfforts:
              off: null
              low: low
              high: high
      extra-desktop-prov:
        displayName: "桌面新增"
        api: openai-responses
        baseURL: https://desk.example.com/v1
        apiKeyEnv: DESK_KEY
        models:
          - id: deepseek-v4.1-flash
            name: DeepSeek Flash
- id: tail-plugin
  config:
    off: null
"""
            web_or_headless_yml = """- id: other-plugin
  config:
    off: null
    kept: yes
- id: llm-pi-ai
  config:
    providers:
      codekey-copy:
        displayName: "土豆-0.07x"
        api: openai-responses
        baseURL: https://example.com/v1
        apiKeyEnv: CODEKEY_COPY_KEY
        models:
          - id: deepseek-v4.1-flash
            name: DeepSeek V4.1 Flash
- id: after-llm
  config:
    off: null
"""
            (dsh_home / "profiles" / "desktop" / "cordis.patch.yml").write_text(desktop_yml, encoding="utf-8")
            (dsh_home / "profiles" / "web" / "cordis.patch.yml").write_text(web_or_headless_yml, encoding="utf-8")
            (dsh_home / "profiles" / "headless" / "cordis.patch.yml").write_text(web_or_headless_yml, encoding="utf-8")

            disc = ctl.discover_dsh_providers(dsh_home=dsh_home)
            self.assertIn("extra-desktop-prov", disc)
            self.assertIn("desktop", disc["extra-desktop-prov"]["sources"])

            drift_before = ctl.inspect_dsh_profile_drift(dsh_home=dsh_home)
            self.assertFalse(drift_before["in_sync"])
            drifted_names = {d["provider"] for d in drift_before["drifted_providers"]}
            self.assertIn("codekey-copy", drifted_names)
            self.assertIn("extra-desktop-prov", drifted_names)

            res = ctl.align_dsh_profiles("desktop", dsh_home=dsh_home)
            self.assertTrue(res["ok"])
            self.assertEqual(set(res["updated_profiles"]), {"web", "headless"})
            self.assertEqual(len(res["backups"]), 2)
            for bak in res["backups"]:
                self.assertTrue(Path(bak).is_file())
            self.assertTrue(res["drift"]["in_sync"])

            for prof in ("web", "headless"):
                raw_after = (dsh_home / "profiles" / prof / "cordis.patch.yml").read_text(encoding="utf-8")
                self.assertIn("off: null", raw_after)
                self.assertIn("- id: other-plugin", raw_after)
                self.assertIn("- id: after-llm", raw_after)
                self.assertIn("extra-desktop-prov", raw_after)
                self.assertIn("土豆-0.15x", raw_after)

    def test_discover_available_models_strips_suffixes_and_reads_configs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            (fake_home / ".claude").mkdir(parents=True)
            (fake_home / ".codex").mkdir(parents=True)
            (fake_home / ".claude" / "settings.json").write_text(
                json.dumps({"model": "claude-opus-5-5"}), encoding="utf-8"
            )
            (fake_home / ".codex" / "config.toml").write_text(
                'model = "gpt-6.1-sol-custom"\nreasoning_effort = "high"\n', encoding="utf-8"
            )
            models = ctl.discover_available_models(
                dsh_discovered={"p1": {"models": [{"id": "custom-dsh-model"}]}},
                agy_models_fn=lambda: ["gemini-4-neon-high", "gemini-4-neon-low", "claude-opus-5-5-xhigh"],
                home_dir=fake_home,
            )
            self.assertEqual(models["agy"], ["gemini-4-neon", "claude-opus-5-5"])
            self.assertIn("custom-dsh-model", models["dsh"])
            self.assertEqual(models["claude"][0], "claude-opus-5-5")
            self.assertIn("opus", models["claude"])
            self.assertEqual(models["codex"][0], "gpt-6.1-sol-custom")

    def test_web_console_v21_smoke_probe_and_sync_align_apis(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gdir = root / "global"
            dsh_home = root / "dsh"
            for prof in ("desktop", "web", "headless"):
                (dsh_home / "profiles" / prof).mkdir(parents=True, exist_ok=True)
            (dsh_home / "profiles" / "desktop" / "cordis.patch.yml").write_text(
                "- id: llm-pi-ai\n  config:\n    providers:\n      codekey-copy:\n        displayName: \"土豆-0.15x\"\n        baseURL: https://d.example.com/v1\n        apiKeyEnv: K1\n        models:\n          - id: deepseek-v4.1-flash\n      desk-only:\n        displayName: \"桌面独占\"\n        baseURL: https://only.example.com/v1\n        apiKeyEnv: K2\n        models:\n          - id: deepseek-v4.1-flash\n",
                encoding="utf-8",
            )
            shared_web = "- id: llm-pi-ai\n  config:\n    providers:\n      codekey-copy:\n        displayName: \"土豆-0.07x\"\n        baseURL: https://d.example.com/v1\n        apiKeyEnv: K1\n        models:\n          - id: deepseek-v4.1-flash\n"
            (dsh_home / "profiles" / "web" / "cordis.patch.yml").write_text(shared_web, encoding="utf-8")
            (dsh_home / "profiles" / "headless" / "cordis.patch.yml").write_text(shared_web, encoding="utf-8")

            refresh_flags: list[bool] = []

            def _fake_models(_d, force: bool) -> dict[str, list[str]]:
                refresh_flags.append(force)
                return {
                    "agy": ["gemini-4-neon", "gemini-4-carbon"] if force else ["gemini-4-neon"],
                    "dsh": ["deepseek-v4.1-flash"],
                    "claude": ["opus"],
                    "codex": ["gpt-6.1-sol"],
                }

            server, _ctx, _base_url = web_console.create_console_server(
                gdir,
                host="127.0.0.1",
                port=0,
                strict_port=True,
                token="v21-test-tok",
                discover_models_fn=_fake_models,
                dsh_home=dsh_home,
            )
            port = server.server_address[1]
            origin = f"http://127.0.0.1:{port}"
            th = threading.Thread(target=server.serve_forever, daemon=True)
            th.start()

            def _req(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
                headers = {"X-Scheduler-Token": "v21-test-tok"}
                data = None
                if body is not None:
                    headers["Content-Type"] = "application/json"
                    data = json.dumps(body).encode("utf-8")
                req = urllib.request.Request(f"{origin}{path}", data=data, headers=headers, method=method)
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            try:
                sc_st, st = _req("GET", "/api/state")
                self.assertEqual(sc_st, 200)
                self.assertFalse(st["dsh_drift"]["in_sync"])
                self.assertIn("available_models", st)

                sc_mod, mod_res = _req("POST", "/api/models/refresh", {})
                self.assertEqual(sc_mod, 200)
                self.assertTrue(True in refresh_flags)
                self.assertIn("gemini-4-carbon", mod_res["available_models"]["agy"])

                sc_sync, sync_res = _req("POST", "/api/provider/sync-dsh", {})
                self.assertEqual(sc_sync, 200)
                self.assertIn("desk-only", sync_res["added"])

                sc_al, al_res = _req("POST", "/api/provider/align-dsh", {"source": "desktop"})
                self.assertEqual(sc_al, 200)
                self.assertTrue(al_res["ok"])
                self.assertTrue(al_res["dsh_drift"]["in_sync"])
                self.assertEqual(len(al_res["backups"]), 2)
            finally:
                server.shutdown()
                server.server_close()
                th.join(timeout=3)

            seen_calls: list[tuple[list[str], float]] = []

            def _fake_subproc(cmd: list[str], _stdin: str, _cwd: Path, timeout_s: float) -> subprocess.CompletedProcess[str]:
                seen_calls.append((list(cmd), float(timeout_s)))
                if Path(cmd[0]).name.startswith("agy") or cmd[0] == "fake-agy":
                    out = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "OK"}})
                else:
                    out = json.dumps({"result": "OK", "session_id": "s1"})
                return subprocess.CompletedProcess(cmd, 0, out, "")

            cfg_probe = config_store.default_global_config()
            cfg_probe["profiles"]["all-agy"]["targets"][0]["model"] = "gemini-4-neon-high"
            with mock.patch.object(ctl, "resolve_runner_binary", side_effect=lambda r: f"fake-{r}"), mock.patch.object(
                ctl, "_default_subprocess_runner", side_effect=_fake_subproc
            ):
                agy_res = web_console._default_smoke_probe("agy", "native", cfg_probe)
                cl_res = web_console._default_smoke_probe("claude", "cc-switch", cfg_probe)

            self.assertTrue(agy_res["ok"], agy_res)
            self.assertEqual(agy_res["model"], "gemini-4-hydrogen")
            self.assertTrue(cl_res["ok"], cl_res)
            self.assertEqual(cl_res["model"], "haiku")
            agy_cmd, agy_to = seen_calls[0]
            cl_cmd, cl_to = seen_calls[1]
            self.assertEqual(agy_to, 45.0)
            self.assertIn("--model", agy_cmd)
            self.assertEqual(agy_cmd[agy_cmd.index("--model") + 1], "gemini-4-hydrogen")
            self.assertIn("--effort", agy_cmd)
            self.assertEqual(agy_cmd[agy_cmd.index("--effort") + 1], "low")
            self.assertEqual(cl_to, 60.0)
            self.assertEqual(cl_cmd[cl_cmd.index("--model") + 1], "haiku")
            self.assertEqual(cl_cmd[cl_cmd.index("--effort") + 1], "low")
            self.assertEqual(cl_cmd[cl_cmd.index("--allowedTools") + 1], "Read")

    def test_agy_rolling_credits_uses_cooldown_while_dsh_403_disables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gdir = Path(tmp) / "global"
            t0 = dt.datetime(2026, 12, 8, 9, 0, tzinfo=dt.timezone.utc)

            r_agy = runner_engine.record_provider_outcome(
                gdir,
                "agy:native",
                ok=False,
                error_text="Your AI credits balance is too low to continue.",
                now_utc=t0,
            )
            self.assertEqual(r_agy["status"], "cooldown")
            self.assertEqual(r_agy["last_error_kind"], "rolling_quota")

            h30 = runner_engine.get_provider_health(gdir, now_utc=t0 + dt.timedelta(minutes=30))["agy:native"]
            self.assertTrue(h30["in_cooldown"])
            self.assertEqual(h30["effective_status"], "cooldown")

            h61 = runner_engine.get_provider_health(gdir, now_utc=t0 + dt.timedelta(minutes=61))["agy:native"]
            self.assertFalse(h61["in_cooldown"])
            self.assertEqual(h61["effective_status"], "healthy")

            r_agy_auth = runner_engine.record_provider_outcome(
                gdir,
                "agy:native",
                ok=False,
                error_text="API error (401): unauthorized",
                now_utc=t0 + dt.timedelta(minutes=62),
            )
            self.assertEqual(r_agy_auth["status"], "disabled_balance")

            r_dsh = runner_engine.record_provider_outcome(
                gdir,
                "dsh:codekey-copy",
                ok=False,
                error_text="Your AI credits balance is too low to continue.",
                now_utc=t0,
            )
            self.assertEqual(r_dsh["status"], "disabled_balance")

    def test_v3_migration_and_catalog_validation_with_suggestions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gdir = root / "global"
            gdir.mkdir(parents=True, exist_ok=True)
            dsh_home = root / "dsh_home"
            prof_dir = dsh_home / "profiles" / "desktop"
            prof_dir.mkdir(parents=True, exist_ok=True)
            (prof_dir / "cordis.patch.yml").write_text(
                yaml.safe_dump(
                    [
                        {
                            "id": "llm-pi-ai",
                            "config": {
                                "providers": {
                                    "magpie": {
                                        "displayName": "Magpie",
                                        "api": "openai-completions",
                                        "baseURL": "http://127.0.0.1:3425/v1",
                                        "apiKeyEnv": "MAGPIE_KEY",
                                        "models": [
                                            {"id": "auto/deepseek-v4.1-flash", "name": "Routing Group"},
                                            {
                                                "id": "workbuddy-ai/hy4flash-free",
                                                "name": "Hy4 Free",
                                                "reasoningEfforts": {"high": "high"},
                                            },
                                            {
                                                "id": "workbuddy-ai/deepseek-v4.1-flash",
                                                "name": "Direct Flash",
                                                "reasoningEfforts": {"low": "low", "medium": "medium", "high": "high", "max": "max"},
                                            },
                                        ],
                                    },
                                    "xcodexs02x": {
                                        "displayName": "xcodexs02x",
                                        "api": "openai-responses",
                                        "baseURL": "https://example.invalid/v1",
                                        "models": [{"id": "deepseek-v4.1-flash", "name": "DeepSeek Flash"}],
                                    },
                                }
                            },
                        }
                    ],
                    allow_unicode=True,
                ),
                encoding="utf-8",
            )

            legacy_v2 = {
                "schema_version": 2,
                "mode": "canary_split",
                "single_primary_profile": "all-agy",
                "default_escalation_profile": "escalation-pro",
                "provider_pools": {
                    "dsh_default": {
                        "agent": "dsh",
                        "display_name": "dsh pool",
                        "routes": [
                            {
                                "provider": "magpie",
                                "model": "deepseek-v4.1-flash",
                                "effort": "max",
                                "enabled": True,
                                "priority": 1,
                                "max_concurrency": 2,
                            },
                            {
                                "provider": "xcodexs02x",
                                "model": "deepseek-v4.1-flash",
                                "effort": "high",
                                "enabled": False,
                                "priority": 2,
                                "max_concurrency": 3,
                            },
                        ],
                    }
                },
                "profiles": {
                    "all-agy": {
                        "description": "Primary",
                        "targets": [
                            {
                                "id": "agy-primary",
                                "agent": "agy",
                                "model": "gemini-4-neon",
                                "effort": "high",
                                "mode": "accept-edits",
                            }
                        ],
                    },
                    "escalation-pro": {
                        "description": "Esc",
                        "targets": [
                            {
                                "id": "agy-esc",
                                "agent": "agy",
                                "model": "gemini-4-neon",
                                "effort": "high",
                                "mode": "accept-edits",
                            }
                        ],
                    },
                },
            }
            (gdir / "global.json").write_text(json.dumps(legacy_v2), encoding="utf-8")

            upgraded = config_store.load_global_config(gdir, create_if_missing=False)
            self.assertEqual(upgraded["schema_version"], 3)
            self.assertEqual(upgraded["mode"], "canary_split")
            agy_tgt = upgraded["profiles"]["all-agy"]["targets"][0]
            self.assertEqual(agy_tgt["route_mode"], "direct")
            self.assertEqual(agy_tgt["mode"], "accept-edits")
            self.assertFalse(upgraded["provider_settings"]["dsh:xcodexs02x"]["enabled"])
            self.assertEqual(upgraded["provider_settings"]["dsh:xcodexs02x"]["max_concurrency"], 3)

            cat = ctl.build_unified_catalog(gdir, dsh_home=dsh_home, probe_agy=False, home_dir=root)
            self.assertIn("magpie", cat["dsh"])
            bad_val = ctl.validate_endpoint_against_catalog(
                cat, "dsh", "magpie", "deepseek-v4.1-flash", "max"
            )
            self.assertFalse(bad_val["ok"])
            self.assertEqual(bad_val["suggestions"][0], "workbuddy-ai/deepseek-v4.1-flash")

            bad_eff = ctl.validate_endpoint_against_catalog(
                cat, "dsh", "magpie", "workbuddy-ai/hy4flash-free", "low"
            )
            self.assertFalse(bad_eff["ok"])
            self.assertEqual(bad_eff["valid_efforts"], ["high"])

            mig = config_store.migrate_legacy_pool_models(gdir, cat, prefer_direct=True)
            self.assertGreaterEqual(len(mig["changed_routes"]), 1)
            after_cfg = config_store.load_global_config(gdir)
            self.assertFalse(after_cfg["provider_pools"]["dsh_default"]["auto_discover"])
            mag_route = next(
                r for r in after_cfg["provider_pools"]["dsh_default"]["routes"] if r["provider"] == "magpie"
            )
            self.assertEqual(mag_route["model"], "workbuddy-ai/deepseek-v4.1-flash")

    def test_v3_pool_and_profile_crud_with_guards_and_effort_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gdir = Path(tmp) / "global"
            config_store.load_global_config(gdir, create_if_missing=True)
            config_store.create_pool(
                gdir,
                "dsh-coding",
                agent="dsh",
                display_name="Coding Pool",
                routes=[
                    {
                        "id": "rt_hy4",
                        "provider": "magpie",
                        "model": "workbuddy-ai/hy4flash-free",
                        "effort": "high",
                        "enabled": True,
                        "priority": 1,
                    },
                    {
                        "id": "rt_flash",
                        "provider": "magpie",
                        "model": "workbuddy-ai/deepseek-v4.1-flash",
                        "effort": "medium",
                        "enabled": True,
                        "priority": 2,
                    },
                ],
            )
            config_store.reorder_pool_routes(gdir, "dsh-coding", ["rt_flash", "rt_hy4"])
            config_store.create_profile(
                gdir,
                "coding-tier",
                description="Custom profile",
                targets=[
                    {"id": "step-pool", "agent": "dsh", "route_mode": "pool", "provider_pool": "dsh-coding", "effort": ""},
                    {
                        "id": "step-direct",
                        "agent": "agy",
                        "route_mode": "direct",
                        "provider": "native",
                        "model": "gemini-4-neon",
                        "effort": "high",
                    },
                ],
            )
            with self.assertRaises(ValueError):
                config_store.delete_pool(gdir, "dsh-coding")
            with self.assertRaises(ValueError):
                config_store.delete_profile(gdir, "all-agy")

            cfg = config_store.load_global_config(gdir)
            fake_catalog = {
                "dsh": {
                    "magpie": {
                        "models": [
                            {"id": "workbuddy-ai/deepseek-v4.1-flash", "efforts": ["low", "medium", "high", "max"]},
                            {"id": "workbuddy-ai/hy4flash-free", "efforts": ["high"]},
                        ]
                    }
                }
            }
            cands_inherit = runner_engine.resolve_pool_candidates(
                cfg, "dsh-coding", target_effort="", catalog=fake_catalog
            )
            self.assertEqual([(c["model"], c["effort"]) for c in cands_inherit], [
                ("workbuddy-ai/deepseek-v4.1-flash", "medium"),
                ("workbuddy-ai/hy4flash-free", "high"),
            ])
            cands_override = runner_engine.resolve_pool_candidates(
                cfg, "dsh-coding", target_effort="max", catalog=fake_catalog
            )
            self.assertEqual([(c["model"], c["effort"]) for c in cands_override], [
                ("workbuddy-ai/deepseek-v4.1-flash", "max"),
                ("workbuddy-ai/hy4flash-free", "high"),
            ])

            config_store.delete_profile(gdir, "coding-tier")
            del_pool = config_store.delete_pool(gdir, "dsh-coding")
            self.assertTrue(del_pool["ok"])

    def test_dual_level_health_isolation_and_partial_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gdir = Path(tmp) / "global"
            config_store.load_global_config(gdir, create_if_missing=True)
            config_store.create_pool(
                gdir,
                "magpie-mix",
                agent="dsh",
                routes=[
                    {"id": "r_bad", "provider": "magpie", "model": "bad-model-id", "effort": "high", "priority": 1},
                    {"id": "r_good", "provider": "magpie", "model": "workbuddy-ai/deepseek-v4.1-flash", "effort": "max", "priority": 2},
                ],
            )
            config_store.create_profile(
                gdir,
                "mix-prof",
                targets=[{"id": "t_mix", "agent": "dsh", "route_mode": "pool", "provider_pool": "magpie-mix", "effort": ""}],
            )
            cfg = config_store.load_global_config(gdir)
            seen: list[str] = []

            def fake_exec(target: dict[str, Any]) -> dict[str, Any]:
                seen.append(str(target.get("model")))
                if target.get("model") == "bad-model-id":
                    return {"ok": False, "error": 'UNKNOWN_MODEL: pi-ai provider "magpie" has no configured model "bad-model-id"'}
                return {"ok": True, "response_text": "good ok"}

            res = runner_engine.execute_profile_targets(
                global_dir=gdir,
                global_cfg=cfg,
                profile_name="mix-prof",
                prompt="hi",
                repo_root=Path(tmp),
                state_dir=Path(tmp),
                invoke_target_fn=fake_exec,
                discover_providers_fn=lambda: {
                    "magpie": {
                        "name": "Magpie",
                        "models": [{"id": "bad-model-id"}, {"id": "workbuddy-ai/deepseek-v4.1-flash"}],
                    }
                },
            )
            self.assertTrue(res["ok"])
            self.assertEqual(seen, ["bad-model-id", "workbuddy-ai/deepseek-v4.1-flash"])
            self.assertEqual(res["model_used"], "workbuddy-ai/deepseek-v4.1-flash")

            hmap = runner_engine.get_provider_health(gdir)
            self.assertIn("dsh:magpie::bad-model-id", hmap)
            self.assertNotEqual(hmap["dsh:magpie::bad-model-id"]["effective_status"], "healthy")
            summary = runner_engine.summarize_provider_health(hmap)
            self.assertEqual(summary["dsh:magpie"]["effective_status"], "healthy")
            self.assertEqual(summary["dsh:magpie"]["rollup_status"], "partial_cooldown")

            runner_engine.record_endpoint_outcome(
                gdir, "dsh", "magpie", "workbuddy-ai/deepseek-v4.1-flash", ok=False, error_text="API error (403): Insufficient account balance"
            )
            hmap2 = runner_engine.get_provider_health(gdir)
            self.assertEqual(hmap2["dsh:magpie"]["status"], "disabled_balance")

            cleared = runner_engine.reset_provider_health(gdir, "dsh:magpie")
            self.assertGreaterEqual(cleared, 2)

    def test_v22_cli_commands_and_dsh_providers_zero_side_effect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "empty-repo"
            repo_dir.mkdir(parents=True, exist_ok=True)
            gdir = root / "global"
            config_store.load_global_config(gdir, create_if_missing=True)

            with (
                mock.patch.object(ctl, "discover_dsh_providers", return_value={}),
                mock.patch.object(
                    ctl,
                    "inspect_dsh_profile_drift",
                    return_value={"profiles_found": [], "in_sync": True, "drifted_providers": [], "missing_in": {}},
                ),
                mock.patch.object(
                    ctl,
                    "discover_available_models",
                    return_value={"agy": ["gemini-4-neon"], "claude": ["opus"], "codex": [], "dsh": []},
                ),
            ):
                old_cwd = Path.cwd()
                try:
                    os.chdir(repo_dir)
                    buf0 = io.StringIO()
                    with contextlib.redirect_stdout(buf0):
                        rc = ctl.main(["dsh-providers", "--json"])
                    self.assertEqual(rc, 0)
                finally:
                    os.chdir(old_cwd)
                self.assertFalse((repo_dir / ".agent-scheduler").exists())

                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = ctl.main(["--global-dir", str(gdir), "status", "--json"])
                self.assertEqual(rc, 0)
                status_obj = json.loads(buf.getvalue())
                self.assertTrue(status_obj["ok"])
                self.assertEqual(status_obj["schema_version"], 3)

                buf2 = io.StringIO()
                with contextlib.redirect_stdout(buf2):
                    rc2 = ctl.main([
                        "--global-dir", str(gdir), "pool", "add-route", "dsh_default",
                        "--provider", "no-such-prov", "--model", "foo", "--json"
                    ])
                self.assertEqual(rc2, 1)
                err_obj = json.loads(buf2.getvalue())
                self.assertFalse(err_obj["ok"])
                self.assertIn("valid_providers", err_obj)

                buf3 = io.StringIO()
                with contextlib.redirect_stdout(buf3):
                    rc3 = ctl.main([
                        "--global-dir", str(gdir), "provider", "set", "dsh:qimux03x", "--concurrency", "4", "--json"
                    ])
                self.assertEqual(rc3, 0)
                set_obj = json.loads(buf3.getvalue())
                self.assertTrue(set_obj["ok"])
                self.assertEqual(set_obj["setting"]["max_concurrency"], 4)

    def test_v22_web_console_pool_profile_provider_settings_and_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gdir = root / "global"
            config_store.load_global_config(gdir, create_if_missing=True)
            dsh_home = root / "dsh_home"
            prof_dir = dsh_home / "profiles" / "desktop"
            prof_dir.mkdir(parents=True, exist_ok=True)
            (prof_dir / "cordis.patch.yml").write_text(
                yaml.safe_dump(
                    [
                        {
                            "id": "llm-pi-ai",
                            "config": {
                                "providers": {
                                    "magpie": {
                                        "displayName": "Magpie",
                                        "api": "openai-completions",
                                        "baseURL": "http://127.0.0.1:3425/v1",
                                        "apiKeyEnv": "MAGPIE_KEY",
                                        "models": [{"id": "workbuddy-ai/deepseek-v4.1-flash", "name": "Flash"}],
                                    }
                                }
                            },
                        }
                    ]
                ),
                encoding="utf-8",
            )

            smoke_seen: list[tuple[str, str, str]] = []

            def fake_smoke(ag: str, prov: str, _cfg: dict[str, Any], *, model: str = "", **_: Any) -> dict[str, Any]:
                smoke_seen.append((ag, prov, model))
                return {"ok": True, "runner": ag, "provider": prov, "model": model, "summary": "OK", "elapsed_sec": 0.4}

            with mock.patch.object(
                ctl,
                "discover_available_models",
                return_value={"agy": ["gemini-4-neon"], "claude": ["opus"], "codex": [], "dsh": ["workbuddy-ai/deepseek-v4.1-flash"]},
            ):
                server, ctx, url = web_console.create_console_server(
                    gdir,
                    port=0,
                    token="tok22",
                    smoke_fn=fake_smoke,
                    dsh_home=dsh_home,
                )
                t = threading.Thread(target=server.serve_forever, daemon=True)
                t.start()
                base = url.split("/?")[0]

                def req_json(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
                    data = None if body is None else json.dumps(body).encode("utf-8")
                    req = urllib.request.Request(
                        f"{base}{path}",
                        data=data,
                        method=method,
                        headers={"X-Scheduler-Token": "tok22", "Content-Type": "application/json"},
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as exc:
                        return exc.code, json.loads(exc.read().decode("utf-8"))

                try:
                    sc, state = req_json("GET", "/api/state")
                    self.assertEqual(sc, 200)
                    self.assertIn("catalog", state)
                    self.assertIn("provider_health_summary", state)

                    sc, p_cr = req_json("POST", "/api/pool/create", {"name": "dsh-test", "agent": "dsh", "display_name": "Test Pool"})
                    self.assertEqual(sc, 200)
                    self.assertTrue(p_cr["ok"])

                    sc, p_sv = req_json(
                        "POST",
                        "/api/pool/save",
                        {
                            "name": "dsh-test",
                            "routes": [
                                {"id": "r1", "provider": "magpie", "model": "workbuddy-ai/deepseek-v4.1-flash", "effort": "high", "enabled": True}
                            ],
                        },
                    )
                    self.assertEqual(sc, 200)
                    self.assertTrue(p_sv["ok"])

                    sc, pr_cr = req_json("POST", "/api/profile/create", {"name": "direct-dsh"})
                    self.assertEqual(sc, 200)
                    sc, pr_sv = req_json(
                        "POST",
                        "/api/profile/save",
                        {
                            "name": "direct-dsh",
                            "description": "Direct",
                            "targets": [
                                {"id": "d1", "agent": "dsh", "route_mode": "direct", "provider": "magpie", "model": "workbuddy-ai/deepseek-v4.1-flash", "effort": "max", "enabled": True}
                            ],
                        },
                    )
                    self.assertEqual(sc, 200)
                    self.assertTrue(pr_sv["ok"])

                    sc, ps_res = req_json(
                        "POST",
                        "/api/provider/settings",
                        {"provider_key": "dsh:magpie", "enabled": True, "max_concurrency": 3},
                    )
                    self.assertEqual(sc, 200)
                    self.assertIn("dsh:magpie", ps_res["updated"])

                    sc, smk = req_json("POST", "/api/provider/smoke", {"targets": ["dsh:magpie:workbuddy-ai/deepseek-v4.1-flash"]})
                    self.assertEqual(sc, 200)
                    self.assertEqual(smoke_seen, [("dsh", "magpie", "workbuddy-ai/deepseek-v4.1-flash")])
                    self.assertTrue(smk["all_ok"])
                    self.assertEqual(len(smk["results"]), 1)

                    sc, _ = req_json("POST", "/api/profile/delete", {"name": "direct-dsh"})
                    self.assertEqual(sc, 200)
                    sc, _ = req_json("POST", "/api/pool/delete", {"name": "dsh-test"})
                    self.assertEqual(sc, 200)
                finally:
                    server.shutdown()
                    server.server_close()

    def test_v221_agy_orchestrator_catalog_and_omits_effort_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gdir = root / "global"
            fake_home = root / "home"
            cli_dir = fake_home / ".gemini" / "antigravity-cli"
            cli_dir.mkdir(parents=True, exist_ok=True)
            (cli_dir / "settings.json").write_text(
                json.dumps(
                    {
                        "model": "Orchestrator (Neon)",
                        "orchestrator": {"planner": "Gemini 4 Neon (XHigh)", "executor": "Gemini 4 Hydrogen (XHigh)"},
                    }
                ),
                encoding="utf-8",
            )
            config_store.load_global_config(gdir, create_if_missing=True)
            fake_agy_lines = [
                "gemini-4-neon-low\tGemini 4 Neon (Low)",
                "gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)",
                "gemini-pro-orchestrator-neon\tOrchestrator (Neon)",
                "gemini-pro-orchestrator\tOrchestrator (Carbon)",
            ]
            with mock.patch.object(ctl, "discover_dsh_providers", return_value={}):
                cat = ctl.build_unified_catalog(
                    gdir,
                    probe_agy=False,
                    agy_models_fn=lambda: fake_agy_lines,
                    home_dir=fake_home,
                )
            native = cat["agy"]["native"]
            self.assertEqual(native["cli_settings"]["model"], "Orchestrator (Neon)")
            by_id = {m["id"]: m for m in native["models"]}
            self.assertIs(by_id["gemini-pro-orchestrator-neon"]["efforts"], False)
            self.assertEqual(by_id["gemini-pro-orchestrator-neon"]["name"], "Orchestrator (Neon)")
            self.assertEqual(by_id["gemini-4-neon"]["efforts"], ["low", "xhigh"])

            cmd_orch, _, _ = ctl.build_runner_invocation(
                "agy",
                "agy",
                "hello",
                root,
                60,
                profile_cfg={"mode": "accept-edits", "model": "gemini-pro-orchestrator-neon", "effort": "high"},
            )
            self.assertEqual(cmd_orch[cmd_orch.index("--model") + 1], "gemini-pro-orchestrator-neon")
            self.assertNotIn("--effort", cmd_orch)

            config_store.create_profile(
                gdir,
                "orch-test",
                targets=[
                    {
                        "id": "agy-orch",
                        "agent": "agy",
                        "route_mode": "direct",
                        "provider": "native",
                        "model": "gemini-pro-orchestrator-neon",
                        "effort": "high",
                        "enabled": True,
                    }
                ],
            )
            cfg = config_store.load_global_config(gdir)
            captured: list[dict[str, Any]] = []

            def fake_exec(spec: dict[str, Any]) -> dict[str, Any]:
                captured.append(spec)
                return {"ok": True, "response_text": "OK"}

            res = runner_engine.execute_profile_targets(
                global_dir=gdir,
                global_cfg=cfg,
                profile_name="orch-test",
                prompt="hi",
                repo_root=root,
                state_dir=root,
                invoke_target_fn=fake_exec,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(captured[0]["model"], "gemini-pro-orchestrator-neon")
            self.assertEqual(captured[0]["effort"], "")

    def test_v221_reset_health_preserves_manual_disabled_providers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gdir = root / "global"
            config_store.load_global_config(gdir, create_if_missing=True)
            config_store.set_provider_setting(gdir, "dsh:codekey-copy", enabled=False, disabled_reason="403_balance")
            runner_engine.set_provider_manual_status(gdir, "dsh:codekey-copy", enabled=False, reason="403_balance")
            runner_engine.record_endpoint_outcome(gdir, "dsh", "codekey", "deepseek-v4.1-flash", ok=False, error_text="API error (503)")

            server, _ctx, url = web_console.create_console_server(
                gdir,
                port=0,
                token="tok221",
                discover_dsh_fn=lambda: {},
                discover_models_fn=lambda _d, _r: {"agy": ["gemini-4-neon"], "claude": ["opus"], "codex": [], "dsh": []},
            )
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            base = url.split("/?")[0]
            try:
                req = urllib.request.Request(
                    f"{base}/api/provider/update",
                    data=json.dumps({"reset_all_health": True}).encode("utf-8"),
                    method="POST",
                    headers={"X-Scheduler-Token": "tok221", "Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
            finally:
                server.shutdown()
                server.server_close()

            h = runner_engine.get_provider_health(gdir)
            self.assertEqual(h["dsh:codekey"]["effective_status"], "healthy")
            self.assertEqual(h["dsh:codekey-copy"]["effective_status"], "disabled_manual")

    def test_v221_audit_pagination_and_storage_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gdir = root / "global"
            repo = root / "peng-repo"
            runs_dir = repo / ".soho-state" / "runs"
            runs_dir.mkdir(parents=True, exist_ok=True)
            config_store.register_repo(gdir, repo, slug="peng", adapter="pengbridge", state_rel=".soho-state")

            now = dt.datetime(2026, 12, 8, 12, 0, tzinfo=dt.timezone.utc)
            old_ts = now - dt.timedelta(days=75)
            for idx in range(25):
                ts = old_ts if idx < 5 else (now - dt.timedelta(minutes=idx))
                quality_gate.record_audit_run(
                    gdir,
                    repo_slug="peng",
                    task_id="task-alpha" if idx % 2 == 0 else "task-beta",
                    slot_key=f"s-{idx}",
                    routing_reason="mode:canary_selected",
                    profile_used="deep-work",
                    agent_used="dsh",
                    provider_used="magpie",
                    model_used="workbuddy-ai/deepseek-v4.1-flash",
                    effort_used="max",
                    elapsed_sec=1.2,
                    l1_passed=(idx != 7),
                    l1_score=0 if idx == 7 else 100,
                    l1_hard_fails=[],
                    l1_anomaly_flags=[],
                    retried_same_profile=False,
                    escalated=False,
                    escalation_profile="escalation-pro",
                    l2_invoked=False,
                    l2_verdict="",
                    l2_reason="",
                    final_status="failed" if idx == 7 else "succeeded",
                    summary="ok",
                    now_utc=ts,
                )

            for i in range(60):
                fp = runs_dir / f"r-{i:02d}.json"
                fp.write_text("{}", encoding="utf-8")
                mtime = (old_ts if i < 55 else now).timestamp()
                os.utime(fp, (mtime, mtime))

            self.assertEqual(quality_gate.count_audit_runs(gdir, repo_slug="peng"), 25)
            self.assertEqual(quality_gate.count_audit_runs(gdir, repo_slug="peng", status="failed"), 1)
            page2 = quality_gate.list_audit_runs(gdir, repo_slug="peng", q="alpha", limit=5, offset=5)
            self.assertEqual(len(page2), 5)

            dry = quality_gate.prune_storage(
                gdir, audit_days=60, config_audit_days=90, run_file_days=30, keep_min_runs_per_repo=50, dry_run=True, now_utc=now
            )
            self.assertEqual(dry["deleted_audit_runs"], 5)
            self.assertEqual(dry["deleted_run_files"], 10)
            self.assertEqual(len(list(runs_dir.glob("*.json"))), 60)

            real = quality_gate.prune_storage(
                gdir, audit_days=60, config_audit_days=90, run_file_days=30, keep_min_runs_per_repo=50, dry_run=False, now_utc=now
            )
            self.assertEqual(real["deleted_audit_runs"], 5)
            self.assertEqual(real["deleted_run_files"], 10)
            self.assertEqual(quality_gate.count_audit_runs(gdir, repo_slug="peng"), 20)
            self.assertEqual(len(list(runs_dir.glob("*.json"))), 50)

            first_daily = quality_gate.maybe_auto_prune_daily(gdir, now_utc=now)
            self.assertIsNotNone(first_daily)
            second_daily = quality_gate.maybe_auto_prune_daily(gdir, now_utc=now)
            self.assertIsNone(second_daily)

    def test_delete_non_system_profile_persists_and_default_profiles_minimal(self) -> None:
        def_cfg = config_store.default_global_config()
        self.assertEqual(set((def_cfg.get("profiles") or {}).keys()), {"all-agy", "deep-work", "escalation-pro"})

        with tempfile.TemporaryDirectory() as tmp:
            gdir = Path(tmp) / "global"
            cfg = config_store.load_global_config(gdir, create_if_missing=True)
            for legacy_name in ("browser-pro", "fast-copy", "codex-lab"):
                cfg["profiles"][legacy_name] = copy.deepcopy(cfg["profiles"]["deep-work"])
            config_store.save_global_config(gdir, cfg, actor="test", reason="seed_legacy", create_snapshot=False)

            for pname in ("browser-pro", "fast-copy", "codex-lab", "deep-work"):
                res = config_store.delete_profile(gdir, pname, actor="test")
                self.assertTrue(res["ok"])

            reloaded = config_store.load_global_config(gdir)
            self.assertEqual(set((reloaded.get("profiles") or {}).keys()), {"all-agy", "escalation-pro"})

            with self.assertRaises(ValueError):
                config_store.delete_profile(gdir, "all-agy", actor="test")
            with self.assertRaises(ValueError):
                config_store.delete_profile(gdir, "escalation-pro", actor="test")


class TestV23LifecycleAndOneshot(unittest.TestCase):
    def test_retire_cleans_ghost_refs_and_restore_roundtrip(self) -> None:
        from agent_scheduler_pkg import config_store, repo_adapter

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            gdir = Path(tmp) / "global"
            sdir = root / ".agent-scheduler"
            sdir.mkdir(parents=True)
            (sdir / "registry.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "operator_timezone": "Asia/Shanghai",
                        "automations": [
                            {"id": "task-a", "display_name": "Task A", "cron": "0 9 * * *"},
                            {"id": "task-b", "display_name": "Task B", "cron": "0 10 * * *"},
                        ],
                        "retired_automations": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (sdir / "config.json").write_text(
                json.dumps({"paused_all": False, "disabled_tasks": ["task-a"]}, ensure_ascii=False),
                encoding="utf-8",
            )
            config_store.register_repo(gdir, root, slug="demo", adapter="standard")
            config_store.set_canary_task(gdir, "demo", "task-a", in_canary=True, actor="test")
            config_store.set_task_route(gdir, "demo", "task-a", profile="deep-work", actor="test")

            meta = {"slug": "demo", "path": str(root), "adapter": "standard", "state_rel": ".agent-scheduler"}
            # Stale canary detected before retire
            snap_before = repo_adapter.inspect_repo(meta, config_store.load_global_config(gdir), gdir)
            self.assertIn("task-a", snap_before["stale_canary_ids"])

            # Retire cleans disabled_tasks, canary_tasks, and task_routes
            ret = repo_adapter.retire_repo_task(meta, "task-a", reason="pivot", global_dir=gdir, slug="demo")
            self.assertTrue(ret["ok"])
            self.assertTrue(ret["cleaned"]["disabled_tasks"])
            self.assertTrue(ret["cleaned"]["canary"])
            self.assertTrue(ret["cleaned"]["task_route"])

            gcfg = config_store.load_global_config(gdir)
            self.assertNotIn("task-a", (gcfg.get("canary_tasks") or {}).get("demo") or [])
            self.assertNotIn("task-a", (gcfg.get("task_routes") or {}).get("demo") or {})

            # Restore brings task-a back and enables it cleanly
            rest = repo_adapter.restore_repo_task(meta, "task-a", enable=True)
            self.assertTrue(rest["ok"])
            snap_after = repo_adapter.inspect_repo(meta, gcfg, gdir)
            t_a = next(t for t in snap_after["tasks"] if t["id"] == "task-a")
            self.assertTrue(t_a["enabled"])
            self.assertEqual(snap_after["retired"], [])

            # Bulk toggle disables both tasks atomically
            bt = repo_adapter.bulk_toggle_repo_tasks(meta, ["task-a", "task-b"], enabled=False)
            self.assertTrue(bt["ok"])
            self.assertEqual(set(bt["disabled_tasks"]), {"task-a", "task-b"})

    def test_oneshot_three_modes_and_web_api(self) -> None:
        import urllib.request
        from agent_scheduler_pkg import config_store, oneshot_store, web_console

        self.assertEqual(oneshot_store.parse_relative_delay("45m"), dt.timedelta(minutes=45))
        self.assertEqual(oneshot_store.parse_relative_delay("1d2h"), dt.timedelta(days=1, hours=2))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            gdir = Path(tmp) / "global"
            sdir = root / ".agent-scheduler"
            sdir.mkdir(parents=True)
            (sdir / "registry.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "operator_timezone": "Asia/Shanghai",
                        "automations": [{"id": "old-job", "display_name": "Old Job", "cron": "0 9 * * *"}],
                        "retired_automations": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (sdir / "config.json").write_text(json.dumps({"paused_all": False, "disabled_tasks": []}), encoding="utf-8")
            config_store.register_repo(gdir, root, slug="demo", adapter="standard")
            meta = {"slug": "demo", "path": str(root), "adapter": "standard", "state_rel": ".agent-scheduler"}

            srv, ctx, url = web_console.create_console_server(
                global_dir=gdir,
                port=0,
                discover_dsh_fn=lambda: {},
            )
            token = ctx.token
            url = url.split("?", 1)[0].rstrip("/")
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                def _post(ep: str, body: dict) -> dict:
                    req = urllib.request.Request(
                        f"{url}{ep}",
                        data=json.dumps(body).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-Scheduler-Token": token},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                def _get(ep: str) -> dict:
                    req = urllib.request.Request(f"{url}{ep}", headers={"X-Scheduler-Token": token})
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                # Schedule sunset via relative --in mode
                added = _post(
                    "/api/oneshot/add",
                    {
                        "repo": "demo",
                        "id": "sunset-old-job",
                        "title": "Sunset old job",
                        "kind": "disable_task",
                        "payload": {"task_id": "old-job"},
                        "trigger_mode": "in",
                        "run_in": "30m",
                    },
                )
                self.assertTrue(added["ok"])

                # Verify /api/state surfaces pending_sunset directly on task row and oneshot_jobs
                st = _get("/api/state?repo=demo")
                t_old = st["repo_snapshot"]["tasks"][0]
                self.assertIsNotNone(t_old["pending_sunset"])
                self.assertEqual(t_old["pending_sunset"]["job_id"], "sunset-old-job")

                # Execute due one-shot via tick helper -> disables old-job
                future_utc = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)
                ran = oneshot_store.process_due_standard_oneshot_jobs(meta, now_utc=future_utc)
                self.assertEqual(len(ran), 1)
                self.assertTrue(ran[0]["ok"])

                # Log endpoint & prune endpoint work cleanly
                log_res = _get("/api/oneshot/logs?repo=demo&id=sunset-old-job")
                self.assertTrue(log_res["ok"])
                pr = _post("/api/oneshot/prune", {"repo": "demo"})
                self.assertEqual(pr["removed"], 1)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_profile_rich_metadata_backfill_and_save(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gdir = Path(tmp) / "global"
            cfg = config_store.load_global_config(gdir, create_if_missing=True)
            dw = cfg["profiles"]["deep-work"]
            self.assertEqual(dw["display_name"], "体力活与一段巡检档")
            self.assertTrue(dw.get("best_for"))
            self.assertTrue(dw.get("avoid_for"))
            self.assertTrue(dw.get("cost_speed"))
            self.assertTrue(dw.get("prompt_style"))

            created = config_store.create_profile(
                gdir,
                "audit-custom",
                display_name="自定义审计档",
                description="用于跨模型核查",
                best_for="红队挑刺",
                avoid_for="粗扫抓页",
                cost_speed="中成本 · 强逻辑",
                prompt_style="结构化裁决 JSON",
            )
            self.assertTrue(created["ok"])
            reloaded = config_store.load_global_config(gdir)["profiles"]["audit-custom"]
            self.assertEqual(reloaded["display_name"], "自定义审计档")
            self.assertEqual(reloaded["best_for"], "红队挑刺")
            self.assertEqual(reloaded["avoid_for"], "粗扫抓页")
            self.assertEqual(reloaded["prompt_style"], "结构化裁决 JSON")

    def test_gateway_catalog_discovery_and_legacy_cc_switch_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            (fake_home / ".claude").mkdir(parents=True)
            (fake_home / ".codex").mkdir(parents=True)
            (fake_home / ".claude" / "settings.json").write_text(
                json.dumps(
                    {
                        "model": "group/claude-opus-5.5[1m]",
                        "env": {
                            "ANTHROPIC_BASE_URL": "http://127.0.0.1:3425",
                            "ANTHROPIC_DEFAULT_OPUS_MODEL": "group/claude-opus-5.5[1m]",
                            "ANTHROPIC_DEFAULT_SONNET_MODEL": "group/claude-sonnet-5.5[1m]",
                            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "group/claude-haiku-4.5",
                            "CLAUDE_CODE_MODEL_CAPABILITIES": (
                                "group/claude-opus-5.5=effort,xhigh_effort,max_effort;"
                                "group/gpt-6.2-sol=effort,xhigh_effort,max_effort;"
                                "auto/deepseek-v4.1-flash=effort,max_effort;"
                                "mythos-magpie-1505138152=effort,max_effort"
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )
            (fake_home / ".codex" / "config.toml").write_text(
                'model = "group/gpt-6.3-astra"\n'
                'openai_base_url = "http://127.0.0.1:3425/backend-api/codex"\n'
                'model_catalog_json = "magpie-desktop-models.json"\n',
                encoding="utf-8",
            )
            (fake_home / ".codex" / "magpie-desktop-models.json").write_text(
                json.dumps(
                    {
                        "models": [
                            {
                                "slug": "group/gpt-6.3-astra",
                                "display_name": "6.3 Astra · routing group",
                                "supported_reasoning_levels": [
                                    {"effort": "low"},
                                    {"effort": "medium"},
                                    {"effort": "high"},
                                    {"effort": "xhigh"},
                                    {"effort": "max"},
                                    {"effort": "ultra"},
                                ],
                            },
                            {
                                "slug": "group/gpt-6.2-sol",
                                "display_name": "6.2 Sol · routing group",
                                "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                            },
                            {"slug": "codex-auto-review", "display_name": "Codex Auto Review"},
                        ]
                    }
                ),
                encoding="utf-8",
            )

            gdir = Path(tmp) / "global"
            config_store.load_global_config(gdir, create_if_missing=True)
            cat = ctl.build_unified_catalog(gdir, dsh_discovered={}, probe_agy=False, home_dir=fake_home)
            self.assertIn("gateway", cat["claude"])
            self.assertIn("gateway", cat["codex"])
            self.assertIn("Magpie", cat["claude"]["gateway"]["display_name"])
            self.assertIn("Magpie", cat["codex"]["gateway"]["display_name"])

            claude_ids = [m["id"] for m in cat["claude"]["gateway"]["models"]]
            self.assertIn("opus", claude_ids)
            self.assertIn("sonnet", claude_ids)
            self.assertIn("group/gpt-6.2-sol", claude_ids)
            self.assertIn("auto/deepseek-v4.1-flash", claude_ids)
            self.assertNotIn("mythos-magpie-1505138152", claude_ids)

            codex_models = {m["id"]: m for m in cat["codex"]["gateway"]["models"]}
            self.assertIn("group/gpt-6.3-astra", codex_models)
            self.assertIn("group/gpt-6.2-sol", codex_models)
            self.assertNotIn("codex-auto-review", codex_models)
            self.assertEqual(codex_models["group/gpt-6.3-astra"]["display_name"] if "display_name" in codex_models["group/gpt-6.3-astra"] else codex_models["group/gpt-6.3-astra"]["name"], "6.3 Astra · routing group")
            self.assertEqual(codex_models["group/gpt-6.3-astra"]["efforts"], ["low", "medium", "high", "xhigh", "max"])

            # Both canonical 'gateway' and legacy 'cc-switch' validate cleanly
            v_new = ctl.validate_endpoint_against_catalog(cat, "codex", "gateway", "group/gpt-6.3-astra", "medium")
            self.assertTrue(v_new["ok"], v_new)
            v_old = ctl.validate_endpoint_against_catalog(cat, "claude", "cc-switch", "sonnet", "medium")
            self.assertTrue(v_old["ok"], v_old)
            self.assertEqual(config_store.normalize_provider_name("codex", "cc-switch"), "gateway")

    def test_console_ui_modern_overlay_and_scroll_contracts(self) -> None:
        html = web_console._read_console_template()
        self.assertIn('popover="auto"', html)
        self.assertIn("position-area:", html)
        self.assertIn("position-try-fallbacks:", html)
        self.assertIn("<dialog", html)
        self.assertIn('closedby="any"', html)
        self.assertIn("showModal()", html)
        self.assertIn("getBoundingClientRect()", html)
        self.assertIn("addEventListener('scroll'", html)
        self.assertIn("addEventListener('resize'", html)

    def test_system_level_prefix_cache_static_first_and_codex_disable_memories(self) -> None:
        # 1) L2 review prompt puts static instructions before dynamic payload
        p_a = quality_gate.build_l2_review_prompt(
            "task-a",
            input_summary="in-a",
            output_summary="out-a",
            anomaly_flags=["flag_a"],
            l1_result={"ok": True, "score": 85},
        )
        p_b = quality_gate.build_l2_review_prompt(
            "task-b",
            input_summary="in-b",
            output_summary="out-b",
            anomaly_flags=["flag_b"],
            l1_result={"ok": True, "score": 70},
        )
        self.assertTrue(p_a.startswith("[L2 READ-ONLY QUALITY AUDIT]"))
        static_a = p_a.split("\nTask: ", 1)[0]
        static_b = p_b.split("\nTask: ", 1)[0]
        self.assertEqual(static_a, static_b)

        # 2) Headless codex command disables personal interactive memories by default
        cmd, _, _ = ctl.build_runner_invocation(
            "codex",
            "codex",
            "hello",
            Path.cwd(),
            profile_cfg={"model": "group/codex-astra", "reasoning_effort": "medium"},
        )
        self.assertIn("--disable", cmd)
        self.assertEqual(cmd[cmd.index("--disable") + 1], "memories")

        # 3) execute_task puts static prompt body ahead of dynamic [TIME CONTEXT]
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            sdir = Path(ctl.init_workspace(repo_root=repo)["state_dir"])
            ctl.add_task(
                task_id="cache-demo",
                name="Cache Demo",
                cron="CRON_TZ=UTC 0 9 * * *",
                prompt_text="STATIC RULES BODY",
                repo_root=repo,
                state_dir=sdir,
            )
            seen_prompts: list[str] = []

            def fake_runner(cmd, stdin_text, cwd, timeout_s):
                seen_prompts.append(stdin_text)
                return subprocess.CompletedProcess(cmd, 0, stdout='{"status":"ok"}', stderr="")

            ctl.execute_task(
                task_id="cache-demo",
                repo_root=repo,
                state_dir=sdir,
                now_utc=dt.datetime(2026, 12, 23, 9, 0, tzinfo=dt.timezone.utc),
                runner_fn=fake_runner,
                use_global_routing=False,
            )
            self.assertEqual(len(seen_prompts), 1)
            self.assertLess(seen_prompts[0].index("STATIC RULES BODY"), seen_prompts[0].index("[TIME CONTEXT]"))

        # 4) Non-blocking cache & cost lint hints on add_task and build_doctor_report
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            sdir = Path(ctl.init_workspace(repo_root=repo)["state_dir"])
            noisy = ctl.add_task(
                task_id="prospect-sweep-demo",
                name="Sweep Demo",
                cron="CRON_TZ=UTC */15 * * * *",
                prompt_text="Read {{INPUT_PACKET_PATH}} now.\n" + ("x" * 13000),
                default_profile="deep-work",
                escalation_profile="escalation-pro",
                repo_root=repo,
                state_dir=sdir,
            )
            codes = {h["code"] for h in noisy["cost_cache_hints"]}
            self.assertEqual(
                codes,
                {
                    "dynamic_prefix_placeholder",
                    "high_freq_missing_precheck",
                    "oversized_prompt_body",
                    "heavy_escalation_on_sweep",
                },
            )
            clean = ctl.add_task(
                task_id="daily-summary",
                name="Daily Summary",
                cron="CRON_TZ=UTC 0 9 * * *",
                prompt_text="Static rules first.\n\nDetails follow cleanly.",
                precheck_cmd="python -c 'print(1)'",
                default_profile="deep-work",
                escalation_profile="all-agy",
                repo_root=repo,
                state_dir=sdir,
            )
            self.assertEqual(clean["cost_cache_hints"], [])
            doc = ctl.build_doctor_report(repo_root=repo, state_dir=sdir)
            self.assertGreaterEqual(len(doc["cost_cache_hints"]), 4)

    def test_inspect_repo_live_and_web_console_live_api(self) -> None:
        from agent_scheduler_pkg import repo_adapter, web_console

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            gdir = root / "global"
            gdir.mkdir()
            sdir = Path(ctl.init_workspace(repo_root=repo)["state_dir"])
            ctl.add_task(
                task_id="demo-radar",
                name="Demo Radar",
                cron="CRON_TZ=Asia/Shanghai 5,15,25,35,45,55 8-23 * * *",
                prompt_text="Static prompt body.",
                repo_root=repo,
                state_dir=sdir,
            )
            now_dt = dt.datetime(2026, 12, 24, 6, 40, 0, tzinfo=dt.timezone.utc)  # 14:40 BJ
            meta = {"slug": "demo", "path": str(repo), "adapter": "standard", "state_rel": ".agent-scheduler"}
            live = repo_adapter.inspect_repo_live(
                meta,
                {"profiles": {}},
                gdir,
                now_utc=now_dt,
                upcoming_hours=2.0,
            )
            self.assertTrue(live["ok"])
            self.assertEqual(len(live["upcoming"]), 1)
            self.assertEqual(live["upcoming"][0]["task_id"], "demo-radar")
            self.assertEqual(live["upcoming"][0]["in_sec"], 300)
            self.assertIn("demo-radar", live["next_by_task"])

            # Verify console_ui.html contains the live panel & auto-refresh hooks
            tpl = web_console._read_console_template()
            self.assertIn("live-monitor-card", tpl)
            self.assertIn("/api/live", tpl)
            self.assertIn("实时执行与排期倒计时", tpl)

            # Verify _bind_server skips an already-listening port even on Windows (e.g. wrangler on 8787)
            import socket
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
                blocker.bind(("127.0.0.1", 0))
                blocker.listen(1)
                busy_port = int(blocker.getsockname()[1])
                srv, _, url = web_console.create_console_server(
                    global_dir=gdir,
                    host="127.0.0.1",
                    port=busy_port,
                    strict_port=False,
                )
                try:
                    self.assertNotEqual(int(srv.server_address[1]), busy_port)
                    self.assertIn(f":{srv.server_address[1]}/", url)
                finally:
                    srv.server_close()

    def test_local_gateway_pooled_group_isolation_and_bounded_wait(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gdir = Path(td) / "global"
            gdir.mkdir()
            t0 = dt.datetime(2026, 12, 26, 6, 0, tzinfo=dt.timezone.utc)

            # Upstream 403/504 on a Magpie pooled group must NOT disable dsh:magpie globally
            r1 = runner_engine.record_endpoint_outcome(
                gdir,
                "dsh",
                "magpie",
                "group/deepseek-v4.1-flash",
                ok=False,
                error_text="API error (403): Insufficient account balance",
                now_utc=t0,
            )
            self.assertEqual(r1["provider_key"], "dsh:magpie::group/deepseek-v4.1-flash")
            self.assertEqual(r1["status"], "cooldown")

            hmap = runner_engine.get_provider_health(gdir, now_utc=t0 + dt.timedelta(minutes=2))
            self.assertNotIn("dsh:magpie", hmap)
            ok_sib, _ = runner_engine.check_endpoint_availability(hmap, "dsh", "magpie", "group/gpt-6.2-sol")
            self.assertTrue(ok_sib)
            ok_bad, why_bad = runner_engine.check_endpoint_availability(hmap, "dsh", "magpie", "group/deepseek-v4.1-flash")
            self.assertFalse(ok_bad)
            self.assertEqual(why_bad, "model:in_cooldown")

            # After short cooldown expires, group recovers automatically (never permanently disabled)
            hmap_later = runner_engine.get_provider_health(gdir, now_utc=t0 + dt.timedelta(minutes=12))
            ok_recovered, _ = runner_engine.check_endpoint_availability(hmap_later, "dsh", "magpie", "group/deepseek-v4.1-flash")
            self.assertTrue(ok_recovered)

            # ECONNREFUSED (local daemon down) DOES mark provider-wide cooldown
            r_down = runner_engine.record_endpoint_outcome(
                gdir,
                "dsh",
                "magpie",
                "group/deepseek-v4.1-flash",
                ok=False,
                error_text="WinError 10061: ECONNREFUSED 127.0.0.1:3425",
                now_utc=t0 + dt.timedelta(minutes=15),
            )
            self.assertEqual(r_down["provider_key"], "dsh:magpie")
            self.assertEqual(r_down["status"], "cooldown")

            # Bounded concurrency wait acquires slot cleanly once holder releases
            s1 = runner_engine.try_acquire_provider_slot(gdir, "dsh:magpie", 1, owner="holder", ttl_seconds=60)
            self.assertIsNotNone(s1)

            def _release_soon() -> None:
                time.sleep(0.35)
                runner_engine.release_provider_slot(gdir, s1)

            th = threading.Thread(target=_release_soon, daemon=True)
            th.start()
            with runner_engine.provider_slot_context(gdir, "dsh:magpie", 1, owner="waiter", ttl_seconds=60, wait_seconds=2.0) as s2:
                self.assertIsNotNone(s2)
            th.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()

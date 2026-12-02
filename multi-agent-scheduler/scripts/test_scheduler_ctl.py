# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "tzdata>=2024.1",
#   "pyyaml>=6.0",
# ]
# ///
"""Unit tests for portable multi-agent-scheduler."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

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
            self.assertIn("--approve-for-me", codex_cmd)
            self.assertEqual(codex_stdin, "run check")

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


if __name__ == "__main__":
    unittest.main()

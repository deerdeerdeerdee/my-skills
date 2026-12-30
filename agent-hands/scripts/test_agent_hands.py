"""Offline unit tests for agent-hands (zero real home or host state reads)."""
from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import agent_hands_cli as cli  # noqa: E402
from agent_hands_pkg.config import config_path, default_config, load_config, save_config  # noqa: E402
from agent_hands_pkg.detect import build_doctor_report, detect_host_mcps, detect_system_browsers  # noqa: E402
from agent_hands_pkg.launcher import close_warm_window, open_warm_window  # noqa: E402
from agent_hands_pkg.profiles import list_chrome_profiles, validate_profile_allowed  # noqa: E402
from agent_hands_pkg.router import resolve_route  # noqa: E402


class TestAgentHandsConfig(unittest.TestCase):
    def test_load_config_ci_safe_defaults(self) -> None:
        cfg = load_config(home_dir=None, include_home=False, os_name="linux")
        self.assertEqual(cfg["schema_version"], 1)
        self.assertEqual(cfg["os"], "linux")
        self.assertEqual(cfg["account_im"]["lock_scope"], "resource:account-im")
        self.assertTrue(cfg["desktop_gui"]["interactive_only"])

    def test_save_and_deep_merge_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp) / ".agent-hands"
            cfg = default_config(os_name="windows")
            cfg["warm_profiles"]["allowed"] = ["Default"]
            cfg["warm_profiles"]["default_dir"] = "Default"
            cfg["warm_profiles"]["forbidden"] = ["Profile 1"]
            out = save_config(cfg, home_dir=hdir)
            self.assertEqual(out, config_path(hdir))
            reloaded = load_config(home_dir=hdir, os_name="windows")
            self.assertEqual(reloaded["warm_profiles"]["allowed"], ["Default"])
            self.assertEqual(reloaded["human_gate"]["mode"], "on_demand_warm_chrome")


class TestAgentHandsProfiles(unittest.TestCase):
    def test_list_chrome_profiles_labels_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ls = Path(tmp) / "Local State"
            ls.write_text(
                json.dumps(
                    {
                        "profile": {
                            "info_cache": {
                                "Default": {"name": "Main", "user_name": "main@example.com"},
                                "Profile 1": {"name": "Alt", "user_name": "alt@example.com"},
                                "Profile 2": {"name": "Other", "user_name": "other@example.com"},
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            cfg = default_config()
            cfg["warm_profiles"] = {
                "allowed": ["Default"],
                "default_dir": "Default",
                "forbidden": ["Profile 1"],
            }
            rows = list_chrome_profiles(local_state_path=ls, config=cfg)
            by_dir = {r["dir"]: r for r in rows}
            self.assertEqual(by_dir["Default"]["policy"], "allowed")
            self.assertTrue(by_dir["Default"]["is_default"])
            self.assertEqual(by_dir["Profile 1"]["policy"], "forbidden")
            self.assertEqual(by_dir["Profile 2"]["policy"], "unclassified")

    def test_validate_profile_allowed_and_forbidden(self) -> None:
        cfg = default_config()
        cfg["warm_profiles"] = {
            "allowed": ["Default"],
            "default_dir": "Default",
            "forbidden": ["Profile 1"],
        }
        self.assertEqual(validate_profile_allowed("", cfg), "Default")
        self.assertEqual(validate_profile_allowed("Default", cfg), "Default")
        with self.assertRaises(PermissionError):
            validate_profile_allowed("Profile 1", cfg)
        with self.assertRaises(PermissionError):
            validate_profile_allowed("Profile 9", cfg)


class TestAgentHandsDetect(unittest.TestCase):
    def test_detect_system_browsers_cross_os(self) -> None:
        win_found = detect_system_browsers(
            os_name="windows",
            path_exists=lambda p: p.endswith("chrome.exe") and "Program Files\\" in p,
            which_fn=lambda _: None,
        )
        self.assertTrue(win_found["chrome"].endswith("chrome.exe"))

        mac_found = detect_system_browsers(
            os_name="macos",
            path_exists=lambda p: p.startswith("/Applications/Google Chrome.app"),
            which_fn=lambda _: None,
        )
        self.assertIn("Google Chrome.app", mac_found["chrome"])

        linux_found = detect_system_browsers(
            os_name="linux",
            path_exists=lambda p: p == "/usr/bin/chromium",
            which_fn=lambda _: None,
        )
        self.assertEqual(linux_found["chrome"], "/usr/bin/chromium")

    def test_detect_host_mcps_synthetic_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            uhome = Path(tmp)
            (uhome / ".codex").mkdir(parents=True)
            (uhome / ".codex" / "config.toml").write_text('[mcp_servers.cua-driver]\n[mcp_servers.web-gateway]\n', encoding="utf-8")
            (uhome / ".dsh" / "profiles" / "desktop").mkdir(parents=True)
            (uhome / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml").write_text("name: cua-driver\n", encoding="utf-8")
            hosts = detect_host_mcps(user_home=uhome)
            self.assertTrue(hosts["codex"]["mcps"]["cua-driver"])
            self.assertTrue(hosts["codex"]["mcps"]["web-gateway"])
            self.assertFalse(hosts["codex"]["mcps"]["contact-gateway"])
            self.assertTrue(hosts["dsh"]["mcps"]["cua-driver"])
            self.assertFalse(hosts["claude"]["host_detected"])

    def test_doctor_reports_missing_remediations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = default_config(os_name="windows")
            doc = build_doctor_report(
                cfg,
                os_name="windows",
                user_home=Path(tmp),
                which_fn=lambda _: None,
                path_exists=lambda _: False,
                local_state_path=Path(tmp) / "missing-local-state",
            )
            self.assertFalse(doc["ok"])
            items = {r["item"] for r in doc["remediation_commands"]}
            self.assertIn("system_browser", items)
            self.assertIn("warm_profile_policy", items)
            self.assertIn("agent-browser", items)
            self.assertIn("cua-driver", items)


class TestAgentHandsRouter(unittest.TestCase):
    def _cfg(self) -> dict:
        cfg = default_config(os_name="windows")
        cfg["system_browsers"]["chrome"] = "/mock/chrome"
        cfg["warm_profiles"] = {
            "browser": "chrome",
            "allowed": ["Default"],
            "default_dir": "Default",
            "forbidden": ["Profile 1"],
            "max_tabs_per_gate_window": 5,
        }
        cfg["account_im"]["provider"] = "ego-lite"
        cfg["account_im"]["fallback_provider"] = "chrome-profile"
        return cfg

    def test_public_batch_ready_and_degraded(self) -> None:
        r_ready = resolve_route(
            "cap:web-public-batch",
            mode="headless",
            config=self._cfg(),
            probe={"system_browsers": {"chrome": "/mock/chrome"}, "cli_tools": {"agent-browser": "/mock/ab"}},
        )
        self.assertEqual(r_ready["provider"], "agent-browser")
        self.assertEqual(r_ready["executable"], "/mock/chrome")
        self.assertFalse(r_ready["allow_foreground"])

        r_deg = resolve_route(
            "cap:web-public-batch",
            mode="headless",
            config=self._cfg(),
            probe={"system_browsers": {"chrome": "/mock/chrome"}, "cli_tools": {}},
        )
        self.assertEqual(r_deg["status"], "degraded")
        self.assertEqual(r_deg["provider"], "web-gateway")

    def test_trusted_warm_interactive_vs_headless(self) -> None:
        probe = {
            "system_browsers": {"chrome": "/mock/chrome"},
            "cli_tools": {"agent-browser": "/mock/ab", "cua-driver": "/mock/cua"},
        }
        r_int = resolve_route("cap:web-trusted-warm", mode="interactive", config=self._cfg(), probe=probe)
        self.assertEqual(r_int["provider"], "warm-chrome+cua-driver")
        self.assertEqual(r_int["profile_dir"], "Default")
        self.assertTrue(r_int["detached"])

        r_hl = resolve_route("cap:web-trusted-warm", mode="headless", config=self._cfg(), probe=probe)
        self.assertFalse(r_hl["allow_foreground"])
        self.assertFalse(r_hl["keep_tabs_on_block"])
        self.assertEqual(r_hl["on_captcha_policy"], "reroute_email_or_queue_ondemand")

        # Opt-in Tier-3 read-only warm Chrome fallback in headless mode
        cfg_opt = self._cfg()
        cfg_opt["warm_profiles"]["allow_headless_readonly_fallback"] = True
        cfg_opt["warm_profiles"]["headless_lock_scope"] = "resource:warm-chrome"
        cfg_opt["warm_profiles"]["auto_close_window"] = True
        r_opt = resolve_route("cap:web-trusted-warm", mode="headless", config=cfg_opt, probe=probe)
        self.assertEqual(r_opt["provider"], "warm-chrome+cua-driver")
        self.assertEqual(r_opt["profile_dir"], "Default")
        self.assertEqual(r_opt["lock_scope"], "resource:warm-chrome")
        self.assertTrue(r_opt["readonly_only"])
        self.assertFalse(r_opt["allow_foreground"])
        self.assertTrue(r_opt["launch_background"])
        self.assertEqual(r_opt["readonly_transport"], "uia_no_cdp")
        self.assertFalse(r_opt["cdp_attach_existing_profile"])
        self.assertEqual(r_opt["isolated_named_profile"], "agent-hands-warm")
        self.assertTrue(r_opt["auto_close_window"])
        contract = r_opt["operation_contract"]
        self.assertEqual(contract["window_binding"], "exact_pid_window_id_only")
        self.assertEqual(contract["read_mode"], "os_accessibility_uia_first")
        self.assertEqual(contract["input_delivery"], "background_only_never_escalate_foreground")
        self.assertFalse(contract["cdp_attach_everyday_profile"])
        self.assertEqual(contract["cdp_isolated_profile_mode"], "persistent_named_isolated")
        self.assertEqual(contract["routine_popups"], "auto_dismiss_cookie_gdpr_newsletter")
        for forbidden_tool in ("get_window_state", "browser_prepare", "list_windows", "page(get_text", "get_accessibility_tree"):
            self.assertNotIn(forbidden_tool, r_opt["notes"])
            self.assertNotIn(forbidden_tool, r_int["notes"])
        self.assertFalse(r_opt["keep_tabs_on_block"])
        self.assertEqual(r_opt["on_captcha_policy"], "close_window_and_queue_ondemand")

    def test_account_im_degrades_without_ego_lite(self) -> None:
        r_ego = resolve_route(
            "cap:web-account-im",
            mode="headless",
            config=self._cfg(),
            probe={"system_browsers": {"chrome": "/mock/chrome"}, "cli_tools": {"ego-browser": "/mock/ego"}},
        )
        self.assertEqual(r_ego["provider"], "ego-lite")
        self.assertEqual(r_ego["lock_scope"], "resource:account-im")
        self.assertTrue(r_ego["allow_agent_open_tabs"])
        self.assertEqual(r_ego["warm_background_fallback"], "cap:web-trusted-warm")
        self.assertFalse(r_ego["allow_public_webforms"])

        r_fb = resolve_route(
            "cap:web-account-im",
            mode="headless",
            config=self._cfg(),
            probe={"system_browsers": {"chrome": "/mock/chrome"}, "cli_tools": {}},
        )
        self.assertEqual(r_fb["status"], "degraded")
        self.assertEqual(r_fb["provider"], "chrome-profile")

    def test_desktop_active_assist_denied_in_headless(self) -> None:
        r = resolve_route("cap:desktop-active-assist", mode="headless", config=self._cfg(), probe={"cli_tools": {"cua-driver": "/mock/cua"}})
        self.assertFalse(r["allowed"])
        self.assertEqual(r["status"], "denied")

        r_int = resolve_route("cap:desktop-active-assist", mode="interactive", config=self._cfg(), probe={"cli_tools": {"cua-driver": "/mock/cua"}})
        self.assertTrue(r_int["allowed"])
        self.assertEqual(r_int["provider"], "cua-driver")

    def test_desktop_background_observe_allowed_non_foreground_in_headless(self) -> None:
        r_hl = resolve_route("cap:desktop-background-observe", mode="headless", config=self._cfg(), probe={"cli_tools": {"cua-driver": "/mock/cua"}})
        self.assertTrue(r_hl["allowed"])
        self.assertEqual(r_hl["status"], "ready")
        self.assertEqual(r_hl["provider"], "cua-driver")
        self.assertFalse(r_hl["allow_foreground"])
        self.assertTrue(r_hl["background_only"])
        self.assertFalse(r_hl["steal_focus"])
        self.assertEqual(r_hl["operation_contract"]["input_delivery"], "background_only_never_escalate_foreground")

        r_deg = resolve_route("cap:desktop-background-observe", mode="headless", config=self._cfg(), probe={"cli_tools": {}})
        self.assertTrue(r_deg["allowed"])
        self.assertEqual(r_deg["status"], "degraded")
        self.assertEqual(r_deg["provider"], "none")

    def test_human_gate_ondemand_queue_only_headless(self) -> None:
        r_hl = resolve_route("cap:human-gate-ondemand", mode="headless", config=self._cfg(), probe={})
        self.assertEqual(r_hl["provider"], "queue-only")
        self.assertFalse(r_hl["keep_tabs_on_block"])

        r_int = resolve_route(
            "cap:human-gate-ondemand",
            mode="interactive",
            config=self._cfg(),
            probe={"system_browsers": {"chrome": "/mock/chrome"}},
        )
        self.assertEqual(r_int["provider"], "warm-chrome-detached")
        self.assertTrue(r_int["detached"])


class TestAgentHandsLauncher(unittest.TestCase):
    def _cfg(self) -> dict:
        cfg = default_config(os_name="windows")
        cfg["system_browsers"]["chrome"] = r"C:\Mock\chrome.exe"
        cfg["warm_profiles"] = {
            "browser": "chrome",
            "allowed": ["Default"],
            "default_dir": "Default",
            "forbidden": ["Profile 1"],
            "max_tabs_per_gate_window": 3,
        }
        return cfg

    def test_rejects_forbidden_profile_and_bad_urls(self) -> None:
        with self.assertRaises(PermissionError):
            open_warm_window(["https://example.com"], profile_dir="Profile 1", config=self._cfg(), dry_run=True, path_exists=lambda _: True)
        with self.assertRaises(ValueError):
            open_warm_window(["file:///etc/passwd"], profile_dir="Default", config=self._cfg(), dry_run=True, path_exists=lambda _: True)
        with self.assertRaises(ValueError):
            open_warm_window(
                ["https://a.com", "https://b.com", "https://c.com", "https://d.com"],
                profile_dir="Default",
                config=self._cfg(),
                dry_run=True,
                path_exists=lambda _: True,
            )

    def test_windows_schtasks_launch_mocked(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="SUCCESS", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            res = open_warm_window(
                ["https://example.com"],
                profile_dir="Default",
                config=self._cfg(),
                home_dir=Path(tmp),
                dry_run=False,
                os_name="windows",
                runner_fn=fake_run,
                path_exists=lambda _: True,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["launcher"], "schtasks_escape")
            verbs = [c[1] for c in calls]
            self.assertEqual(verbs, ["/Create", "/Run", "/Delete"])
            cmd_files = list((Path(tmp) / "tmp").glob("AgentHandsWarm_*.cmd"))
            self.assertEqual(len(cmd_files), 1)
            self.assertIn("--new-window", cmd_files[0].read_text(encoding="utf-8"))

    def test_windows_schtasks_launch_background_lowers_only_new_hwnd(self) -> None:
        calls: list[list[str]] = []
        poll_seq = [[1001], [1001, 2002]]
        lowered_calls: list[tuple[list[int], int]] = []

        def fake_run(cmd, **_kwargs):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="SUCCESS", stderr="")

        def fake_list():
            return poll_seq.pop(0) if poll_seq else [1001, 2002]

        def fake_lower(hwnds, prev_fg):
            lowered_calls.append((list(hwnds), prev_fg))
            return {"lowered_window_ids": list(hwnds), "restored_foreground": True, "previous_foreground_hwnd": prev_fg}

        with tempfile.TemporaryDirectory() as tmp:
            res = open_warm_window(
                ["https://example.com"],
                profile_dir="Default",
                config=self._cfg(),
                home_dir=Path(tmp),
                dry_run=False,
                background=True,
                os_name="windows",
                runner_fn=fake_run,
                path_exists=lambda _: True,
                win_list_fn=fake_list,
                win_fg_fn=lambda: 9999,
                win_lower_fn=fake_lower,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["background"])
            self.assertEqual(res["new_window_ids"], [2002])
            self.assertEqual(lowered_calls, [([2002], 9999)])
            self.assertTrue(res["background_result"]["restored_foreground"])

    def test_posix_setsid_launch_mocked(self) -> None:
        captured: dict = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return mock.Mock(pid=43210)

        cfg = self._cfg()
        cfg["os"] = "linux"
        cfg["system_browsers"]["chrome"] = "/usr/bin/google-chrome"
        res = open_warm_window(
            ["https://example.com"],
            profile_dir="Default",
            config=cfg,
            dry_run=False,
            os_name="linux",
            popen_fn=fake_popen,
            path_exists=lambda _: True,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["launcher"], "posix_setsid")
        self.assertEqual(res["pid"], 43210)
        self.assertTrue(captured["kwargs"]["start_new_session"])

    def test_close_warm_window_dry_run_and_mocked_win32(self) -> None:
        with self.assertRaises(ValueError):
            close_warm_window(0, dry_run=True, os_name="windows", require_managed=False)
        # Default require_managed=True blocks unmanaged window when no store/ledger entry exists
        with self.assertRaises(PermissionError):
            close_warm_window(5965938, dry_run=True, os_name="windows")
        dr = close_warm_window(5965938, dry_run=True, os_name="windows", require_managed=False)
        self.assertTrue(dr["ok"])
        self.assertTrue(dr["dry_run"])
        self.assertEqual(dr["window_id"], 5965938)

        closed: list[int] = []

        def fake_close(hwnd: int) -> dict:
            closed.append(hwnd)
            return {"posted": True, "class_name": "Chrome_WidgetWin_1"}

        res = close_warm_window(5965938, dry_run=False, os_name="windows", win_close_fn=fake_close, require_managed=False)
        self.assertTrue(res["ok"])
        self.assertEqual(closed, [5965938])
        self.assertEqual(res["class_name"], "Chrome_WidgetWin_1")


class TestAgentHandsCLI(unittest.TestCase):
    def test_cli_init_route_and_open_warm_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp) / ".agent-hands"
            ls = Path(tmp) / "Local State"
            ls.write_text(json.dumps({"profile": {"info_cache": {"Default": {"name": "Main"}, "Profile 1": {"name": "Work"}}}}), encoding="utf-8")

            with (
                mock.patch("agent_hands_cli.list_chrome_profiles", return_value=[{"dir": "Default", "name": "Main", "user_name": "", "shortcut_name": "", "policy": "unclassified", "is_default": False}, {"dir": "Profile 1", "name": "Work", "user_name": "", "shortcut_name": "", "policy": "unclassified", "is_default": False}]),
                mock.patch("agent_hands_cli.detect_system_browsers", return_value={"chrome": "/mock/chrome", "edge": "", "firefox": ""}),
                mock.patch("agent_hands_cli.detect_cli_tools", return_value={"agent-browser": "/mock/ab", "ego-browser": "", "cua-driver": "/mock/cua", "playwright": ""}),
                mock.patch("agent_hands_pkg.launcher.Path.is_file", return_value=True),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli.main(["init", "--home", str(hdir), "--allow-profile", "Default", "--json"])
                self.assertEqual(rc, 0)
                init_out = json.loads(buf.getvalue())
                self.assertEqual(init_out["allowed_profiles"], ["Default"])
                self.assertEqual(init_out["forbidden_profiles"], ["Profile 1"])
                self.assertEqual(init_out["account_im_provider"], "chrome-profile")

                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = cli.main(["open-warm", "--home", str(hdir), "--profile", "Profile 1", "--urls", "https://example.com", "--dry-run", "--json"])
                self.assertEqual(rc2, 2)
                self.assertFalse(json.loads(buf2.getvalue())["ok"])

                buf3 = io.StringIO()
                with redirect_stdout(buf3):
                    rc3 = cli.main(["open-warm", "--home", str(hdir), "--profile", "Default", "--background", "--urls", "https://example.com", "--dry-run", "--json"])
                self.assertEqual(rc3, 0)
                out3 = json.loads(buf3.getvalue())
                self.assertTrue(out3["ok"])
                self.assertTrue(out3["background"])

                buf4 = io.StringIO()
                with redirect_stdout(buf4):
                    rc4 = cli.main(["set-warm-policy", "--home", str(hdir), "--allow-headless-readonly", "--auto-close", "--json"])
                self.assertEqual(rc4, 0)
                pol_out = json.loads(buf4.getvalue())
                self.assertTrue(pol_out["warm_profiles"]["allow_headless_readonly_fallback"])
                self.assertTrue(pol_out["warm_profiles"]["auto_close_window"])

                # Default close-window enforces managed_resources and rejects unmanaged HWND
                buf5_deny = io.StringIO()
                with redirect_stdout(buf5_deny):
                    rc5_deny = cli.main(["close-window", "--home", str(hdir), "--window-id", "123456", "--dry-run", "--json"])
                self.assertEqual(rc5_deny, 2)
                self.assertFalse(json.loads(buf5_deny.getvalue())["ok"])

                # Explicit --allow-unmanaged opt-in allows dry-run close
                buf5 = io.StringIO()
                with redirect_stdout(buf5):
                    rc5 = cli.main(["close-window", "--home", str(hdir), "--window-id", "123456", "--allow-unmanaged", "--dry-run", "--json"])
                self.assertEqual(rc5, 0)
                self.assertTrue(json.loads(buf5.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main()

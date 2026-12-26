"""Unit tests for all 4 agent adapters using synthetic isolated home directories and mocked subprocesses."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_scheduler.adapters import RunRequest, build_adapters


class AdaptersTests(unittest.TestCase):
    def test_claude_and_codex_model_and_mcp_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".claude").mkdir()
            (home / ".claude" / "settings.json").write_text(
                json.dumps({"modelPicker": {"options": [{"model": "m-sonnet", "label": "Sonnet", "description": "Fast"}]}}),
                encoding="utf-8",
            )
            (home / ".claude.json").write_text(
                json.dumps({"mcpServers": {"web-gateway": {}, "docs": {}}}),
                encoding="utf-8",
            )
            (home / ".codex").mkdir()
            (home / ".codex" / "models.json").write_text(
                json.dumps(
                    {
                        "models": [
                            {"slug": "m-sol", "display_name": "Sol", "visibility": "list", "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}]},
                            {"slug": "m-old", "display_name": "Old", "visibility": "hide"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (home / ".codex" / "config.toml").write_text(
                'model = "m-sol"\nmodel_catalog_json = "models.json"\n[mcp_servers.web-gateway]\ncommand = "x"\n',
                encoding="utf-8",
            )

            adapters = build_adapters(user_home=home)
            c_mods = adapters["claude"].list_models()
            self.assertEqual([m.id for m in c_mods], ["m-sonnet"])
            self.assertEqual(adapters["claude"].list_mcps(), ["docs", "web-gateway"])

            x_mods = adapters["codex"].list_models()
            self.assertEqual([m.id for m in x_mods], ["m-sol"])
            self.assertEqual(x_mods[0].efforts, ("medium", "high"))
            self.assertEqual(adapters["codex"].list_mcps(), ["web-gateway"])

    def test_agy_and_dsh_mocked_cli_discovery_and_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            adapters = build_adapters(user_home=home)

            with mock.patch("agent_scheduler.adapters.agy.shutil.which", return_value="/bin/agy"), \
                 mock.patch("agent_scheduler.adapters.agy.run_process_tree") as m_run:
                m_run.return_value = (0, "gemini-4-neon-high\tGemini Neon (High)\n", "", False, 0.2)
                mods = adapters["agy"].list_models()
                self.assertEqual(mods[0].id, "gemini-4-neon-high")

                m_run.return_value = (0, '{"event":"result","result":{"conversation_id":"c1","status":"SUCCESS","response":"OK"}}\n', "", False, 0.5)
                res = adapters["agy"].run(RunRequest(model="gemini-4-neon-high", effort="high", prompt="hi", cwd=home, timeout_seconds=30, output_dir=home))
                self.assertTrue(res.ok)
                # Built-in effort suffix must NOT duplicate --effort flag
                cmd_sent = m_run.call_args.args[0]
                self.assertNotIn("--effort", cmd_sent)

            dump_yaml = """\
- id: plugin-x
  disabled: !!js "!ctx.get('x')"
- id: llm-pi-ai
  config:
    providers:
      local-p:
        models:
          - id: m-flash
            name: Flash
            reasoningEfforts:
              low: low
              high: high
- id: mcp-web
  config:
    serverName: web-gateway
"""
            with mock.patch("agent_scheduler.adapters.dsh.shutil.which", return_value="/bin/dsh"), \
                 mock.patch("agent_scheduler.adapters.dsh.run_process_tree") as m_dsh:
                m_dsh.return_value = (0, dump_yaml, "", False, 0.1)
                d_mods = adapters["dsh"].list_models()
                self.assertEqual([m.id for m in d_mods], ["m-flash"])
                self.assertEqual(d_mods[0].efforts, ("low", "high"))
                self.assertEqual(adapters["dsh"].list_mcps(), ["web-gateway"])

                # Verify --patch precedes --json and prompt is passed via stdin '-'
                m_dsh.side_effect = [
                    (0, dump_yaml, "", False, 0.1),
                    (0, '{"type":"final","sessionId":"ds-1","text":"OK"}\n', "", False, 0.2),
                ]
                res_dsh = adapters["dsh"].run(RunRequest(model="m-flash", effort="high", prompt="hello", cwd=home, timeout_seconds=30, output_dir=home / "dsh-out"))
                self.assertTrue(res_dsh.ok)
                dsh_cmd = m_dsh.call_args_list[-1].args[0]
                self.assertLess(dsh_cmd.index("--patch"), dsh_cmd.index("--json"))
                self.assertEqual(dsh_cmd[-1], "-")

            with mock.patch("agent_scheduler.adapters.codex.shutil.which", return_value="/bin/codex"), \
                 mock.patch("agent_scheduler.adapters.codex.run_process_tree") as m_cx:
                m_cx.return_value = (0, '{"thread_id":"th1"}\n', "", False, 0.3)
                res_cx = adapters["codex"].run(RunRequest(model="m-sol", effort="medium", prompt="hi", cwd=home, timeout_seconds=30, output_dir=home / "out"))
                self.assertTrue(res_cx.ok)
                cx_cmd = m_cx.call_args.args[0]
                self.assertIn("--effort", cx_cmd)
                self.assertFalse(any("model_reasoning_effort" in tok for tok in cx_cmd))


if __name__ == "__main__":
    unittest.main()

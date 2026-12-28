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

    def test_headless_mcp_whitelist_and_usage_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".claude.json").write_text(
                json.dumps({"mcpServers": {"web-gateway": {"cmd": "w"}, "img-tool": {"cmd": "i"}}}),
                encoding="utf-8",
            )
            (home / ".codex").mkdir()
            (home / ".codex" / "config.toml").write_text(
                'model = "gpt-sol"\n[mcp_servers.web-gateway]\ncommand = "w"\n[mcp_servers.img-tool]\ncommand = "i"\n',
                encoding="utf-8",
            )
            adapters = build_adapters(user_home=home)

            # 1. DSH: whitelist disables unlisted MCPs + sums step_end usage
            dump_yaml = """\
- id: llm-pi-ai
  config:
    providers:
      p1:
        models:
          - id: deepseek-v4-flash
            name: DeepSeek
- id: mcp-web-gateway
  config:
    serverName: web-gateway
- id: mcp-img-tool
  config:
    serverName: img-tool
"""
            dsh_stream = "\n".join([
                json.dumps({"type": "status", "phase": "step_end", "step": 1, "usage": {"inputTokens": 1000, "outputTokens": 200, "cacheReadTokens": 5000}}),
                json.dumps({"type": "status", "phase": "step_end", "step": 2, "usage": {"inputTokens": 500, "outputTokens": 300, "cacheReadTokens": 6000}}),
                json.dumps({"type": "final", "sessionId": "ds-u", "text": "OK"}),
            ]) + "\n"
            with mock.patch("agent_scheduler.adapters.dsh.shutil.which", return_value="/bin/dsh"), \
                 mock.patch("agent_scheduler.adapters.dsh.run_process_tree") as m_dsh:
                m_dsh.side_effect = [(0, dump_yaml, "", False, 0.1), (0, dsh_stream, "", False, 0.5)]
                out_dir = home / "dsh-iso"
                res_d = adapters["dsh"].run(RunRequest(
                    model="deepseek-v4-flash", effort="medium", prompt="hi", cwd=home,
                    timeout_seconds=30, output_dir=out_dir, allowed_mcps=("web-gateway",),
                ))
                self.assertTrue(res_d.ok)
                patch_data = json.loads((out_dir / "dsh-model-patch.json").read_text(encoding="utf-8"))
                disabled_ids = {p["id"] for p in patch_data if p.get("disabled") is True}
                self.assertEqual(disabled_ids, {"mcp-img-tool"})
                self.assertEqual(res_d.input_tokens, 1500)
                self.assertEqual(res_d.output_tokens, 500)
                self.assertEqual(res_d.cache_read_tokens, 11000)
                self.assertGreater(res_d.est_cost_usd, 0.0)

            # 2. Codex: disables unlisted MCPs via -c and parses turn.completed usage
            cx_stream = "\n".join([
                json.dumps({"thread_id": "th-u"}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10000, "cached_input_tokens": 8000, "output_tokens": 500}}),
            ]) + "\n"
            with mock.patch("agent_scheduler.adapters.codex.shutil.which", return_value="/bin/codex"), \
                 mock.patch("agent_scheduler.adapters.codex.run_process_tree") as m_cx:
                m_cx.return_value = (0, cx_stream, "", False, 0.4)
                res_c = adapters["codex"].run(RunRequest(
                    model="gpt-sol", effort="medium", prompt="hi", cwd=home,
                    timeout_seconds=30, output_dir=home / "cx-iso", allowed_mcps=("web-gateway",),
                ))
                self.assertTrue(res_c.ok)
                cx_cmd = m_cx.call_args.args[0]
                self.assertIn("mcp_servers.img-tool.enabled=false", cx_cmd)
                self.assertNotIn("mcp_servers.web-gateway.enabled=false", cx_cmd)
                self.assertEqual(res_c.input_tokens, 2000)
                self.assertEqual(res_c.cache_read_tokens, 8000)
                self.assertEqual(res_c.output_tokens, 500)
                self.assertGreater(res_c.est_cost_usd, 0.0)

            # 3. Claude: --strict-mcp-config + filtered JSON + reported total_cost_usd
            cl_stream = json.dumps({
                "type": "result", "session_id": "cl-u", "is_error": False, "result": "OK",
                "total_cost_usd": 0.1234,
                "usage": {"input_tokens": 400, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 3000, "output_tokens": 250},
            }) + "\n"
            with mock.patch("agent_scheduler.adapters.claude.shutil.which", return_value="/bin/claude"), \
                 mock.patch("agent_scheduler.adapters.claude.run_process_tree") as m_cl:
                m_cl.return_value = (0, cl_stream, "", False, 0.4)
                cl_out = home / "cl-iso"
                res_cl = adapters["claude"].run(RunRequest(
                    model="claude-sonnet", effort="high", prompt="hi", cwd=home,
                    timeout_seconds=30, output_dir=cl_out, allowed_mcps=(),
                ))
                self.assertTrue(res_cl.ok)
                cl_cmd = m_cl.call_args.args[0]
                self.assertIn("--strict-mcp-config", cl_cmd)
                mcp_json = json.loads((cl_out / "claude-mcp.json").read_text(encoding="utf-8"))
                self.assertEqual(mcp_json, {"mcpServers": {}})
                self.assertEqual(res_cl.input_tokens, 500)
                self.assertEqual(res_cl.cache_read_tokens, 3000)
                self.assertEqual(res_cl.output_tokens, 250)
                self.assertAlmostEqual(res_cl.est_cost_usd, 0.1234, places=6)


if __name__ == "__main__":
    unittest.main()

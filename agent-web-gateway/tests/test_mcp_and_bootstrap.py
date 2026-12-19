"""Unit tests for canonical gw_* MCP contract (plus legacy aliases), SearXNG dynamic proxy sync, and 4-host installer."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import web_gateway as wg  # noqa: E402


class McpAndBootstrapTests(unittest.TestCase):
    def test_mcp_canonical_gw_tools_and_legacy_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(
                state_dir=Path(tmp),
                config=wg.load_routing_config(),
                creds={"TAVILY_API_KEY": "tvly-test"},
                http_fn=lambda u, **kw: {"ok": True, "status": 200, "headers": {}, "body": json.dumps({"results": [{"title": "Hit", "url": "https://a.example"}]})},
                tcp_probe_fn=lambda h, p, t: (False, 5.0, "offline"),
                caller_host="dsh-desktop",
            )
            lst = wg.handle_mcp_request(gw, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            names = [t["name"] for t in lst["result"]["tools"]]
            self.assertEqual(names, ["gw_search", "gw_fetch", "gw_map", "gw_maps_search", "gw_quota_status"])

            # Canonical call
            c1 = wg.handle_mcp_request(gw, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "gw_search", "arguments": {"query": "test"}}})
            self.assertFalse(c1["result"]["isError"])
            p1 = json.loads(c1["result"]["content"][0]["text"])
            self.assertEqual(p1["provider_used"], "tavily")

            # Legacy alias still works transparently
            c2 = wg.handle_mcp_request(gw, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "web_search", "arguments": {"query": "test"}}})
            self.assertFalse(c2["result"]["isError"])
            p2 = json.loads(c2["result"]["content"][0]["text"])
            self.assertTrue(p2["cache_hit"])

    def test_searxng_sync_uses_host_network_no_baidu_and_dynamic_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = wg.sync_searxng_config(
                state_dir=Path(tmp),
                env={"HTTPS_PROXY": "http://127.0.0.1:9123"},
                force=True,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["proxy_detected"], "http://127.0.0.1:9123")
            compose = (Path(tmp) / "searxng" / "docker-compose.yml").read_text(encoding="utf-8")
            settings = (Path(tmp) / "searxng" / "searxng-settings.yml").read_text(encoding="utf-8")
            self.assertIn("network_mode: host", compose)
            self.assertIn("http://127.0.0.1:9123", settings)
            self.assertIn("name: baidu\n    disabled: true", settings)
            self.assertIn("name: bing", settings)
            self.assertIn("proxies: {}", settings)
            self.assertNotIn("REPLACE_WITH_RANDOM_HEX", settings)

    def test_install_mcp_injects_host_tags_and_doctor_detects_redundant_firecrawl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sdir = home / ".web-gateway"
            agy = home / ".gemini" / "config" / "mcp_config.json"
            gemini_settings = home / ".gemini" / "settings.json"
            claude = home / ".claude.json"
            codex = home / ".codex" / "config.toml"
            dsh_dir = home / ".dsh"
            agy.parent.mkdir(parents=True)
            codex.parent.mkdir(parents=True)
            (dsh_dir / "profiles" / "desktop").mkdir(parents=True)

            agy.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
            gemini_settings.write_text(json.dumps({"mcpServers": {"firecrawl-mcp": {"command": "npx"}}}), encoding="utf-8")
            claude.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
            codex.write_text('[mcp_servers.other]\nurl = "https://x.example"\n', encoding="utf-8")
            (dsh_dir / "profiles" / "desktop" / "cordis.patch.yml").write_text(
                '- id: agent-default-model # magpie\n  config:\n    reasoningEfforts:\n      "off": none\n    mode: !!js process.env.DSH_PERMISSION_MODE ?? \'workspace-write\'\n',
                encoding="utf-8",
            )

            res = wg.install_mcp_configs(
                targets=("agy", "claude", "codex", "dsh"),
                command=r"C:\Users\demo\.local\bin\web-gateway.exe",
                state_dir=sdir,
                agy_config=agy,
                claude_config=claude,
                codex_config=codex,
                dsh_dir=dsh_dir,
                dsh_profiles=("desktop",),
                home_dir=home,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(json.loads(agy.read_text(encoding="utf-8"))["mcpServers"]["web-gateway"]["env"]["WEB_GATEWAY_HOST"], "agy")
            self.assertEqual(json.loads(claude.read_text(encoding="utf-8"))["mcpServers"]["web-gateway"]["env"]["WEB_GATEWAY_HOST"], "claude")
            parsed_toml = tomllib.loads(codex.read_text(encoding="utf-8"))
            self.assertEqual(parsed_toml["mcp_servers"]["web-gateway"]["env"]["WEB_GATEWAY_HOST"], "codex")
            dsh_txt = (dsh_dir / "profiles" / "desktop" / "cordis.patch.yml").read_text(encoding="utf-8")
            self.assertIn("# magpie", dsh_txt)
            self.assertIn('"off": none', dsh_txt)
            self.assertIn("!!js process.env.DSH_PERMISSION_MODE ?? 'workspace-write'", dsh_txt)
            self.assertIn('name: "@deepseek-ai/dsh-mcp-client"', dsh_txt)
            self.assertIn("serverName: web-gateway", dsh_txt)
            self.assertIn('WEB_GATEWAY_HOST: "dsh-desktop"', dsh_txt)

            doc = wg.run_doctor(
                state_dir=sdir,
                agy_config=agy,
                claude_config=claude,
                codex_config=codex,
                dsh_dir=dsh_dir,
                tcp_probe_fn=lambda h, p, t: (False, 5.0, "offline"),
                home_dir=home,
                include_home=True,
            )
            self.assertTrue(doc["ok"])
            self.assertEqual(len(doc["redundant_standalone_mcps"]), 1)
            self.assertEqual(doc["redundant_standalone_mcps"][0]["server"], "firecrawl-mcp")


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Offline deterministic unit tests for agent-contact-gateway (zero network, zero host home reads)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from contact_gateway.gateway import ContactGateway, normalize_domain, score_title_relevance  # noqa: E402
from contact_gateway.host_installer import (  # noqa: E402
    _dsh_contact_entry_configured,
    init_gateway_home,
    install_mcp_configs,
)
from contact_gateway.mcp_server import MCP_TOOLS, handle_tool_call  # noqa: E402


class TestContactGateway(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.state_dir = self.tmp_dir / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / ".env").write_text(
            "MONID_API_KEY=monid_test_123456\n"
            "APOLLO_API_KEY=apollo_test_123456\n"
            "HUNTER_API_KEY=hunter_test_123456\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_normalize_domain_and_title_scoring(self) -> None:
        self.assertEqual(normalize_domain("https://www.DecoCuir.com/pages/contact"), "decocuir.com")
        self.assertGreater(score_title_relevance("Responsable Achats et Méthodes", ["achats", "purchasing"]), 80)
        self.assertEqual(score_title_relevance("Customer Support Intern", ["buyer"]), 0)

    def test_people_search_caches_and_filters_homonyms(self) -> None:
        calls: list[tuple[str, str]] = []

        def fake_http(method, url, headers, payload, timeout):
            calls.append((method, url))
            if url.endswith("/v1/run"):
                prov = payload["provider"]
                ep = payload["endpoint"]
                self.assertEqual(payload["maxCost"], 0.0)
                if prov == "apollo" and ep == "/mixed_people/api_search":
                    return 200, {
                        "runId": "r1",
                        "status": "COMPLETED",
                        "providerResponse": {"httpStatus": 200},
                        "output": {
                            "people": [
                                {"id": "p1", "first_name": "Matthieu", "last_name_obfuscated": "Am***x", "title": "Purchasing Manager", "has_email": True, "organization": {"name": "Deco Cuir"}},
                                {"id": "p2", "first_name": "Alex", "last_name_obfuscated": "In***n", "title": "Intern", "has_email": False, "organization": {"name": "Deco Cuir"}},
                            ]
                        },
                    }
                if prov == "sft" and ep == "/free/linkedin/search":
                    return 200, {
                        "runId": "r2",
                        "status": "COMPLETED",
                        "providerResponse": {"httpStatus": 200},
                        "output": {
                            "data": [
                                {"name": "Matthieu Amieux", "headline": "Responsable Achats — Deco Cuir", "url": "https://www.linkedin.com/in/matthieu"},
                                {"name": "Wrong Clinic", "headline": "Optometrist — Unrelated Eye Care", "url": "https://www.linkedin.com/in/wrong"},
                            ]
                        },
                    }
            return 404, {"error": "unexpected"}

        gw = ContactGateway(state_dir=self.state_dir, include_home=False, http_fn=fake_http, sleep_fn=lambda _: None)
        res1 = gw.people_search(domain="decocuir.com", company="Deco Cuir", titles=["Purchasing", "Achats"])
        self.assertTrue(res1["ok"])
        self.assertFalse(res1["cache_hit"])
        names = [c["name"] for c in res1["candidates"]]
        self.assertIn("Matthieu Amieux", names)
        self.assertNotIn("Wrong Clinic", names)
        self.assertEqual(len(calls), 2)

        # Second call hits SQLite cache -> 0 new HTTP requests
        res2 = gw.people_search(domain="decocuir.com", company="Deco Cuir", titles=["Purchasing", "Achats"])
        self.assertTrue(res2["cache_hit"])
        self.assertEqual(len(calls), 2)

    def test_email_enrich_blocks_paid_by_default_and_polls_async_when_allowed(self) -> None:
        calls: list[dict] = []

        def fake_http(method, url, headers, payload, timeout):
            calls.append({"method": method, "url": url, "payload": payload})
            if url.endswith("/v1/run") and payload["endpoint"] == "/free/people/enrich":
                return 200, {"runId": "f1", "status": "COMPLETED", "providerResponse": {"httpStatus": 503}, "output": None}
            if "api.hunter.io/v2/email-finder" in url:
                return 200, {"data": {"email": None}}
            if url.endswith("/v1/run") and payload["endpoint"] == "/people/match":
                # Verify phone reveal is hard-disabled and maxCost capped <= 0.03
                self.assertFalse(payload["input"]["queryParams"].get("reveal_phone_number"))
                self.assertLessEqual(payload["maxCost"], 0.03)
                return 202, {"runId": "ap_async_1", "status": "RUNNING"}
            if url.endswith("/v1/runs/ap_async_1"):
                return 200, {
                    "runId": "ap_async_1",
                    "status": "COMPLETED",
                    "providerResponse": {"httpStatus": 200},
                    "billing": {"reportedCost": {"value": 26000, "unit": "MICRO_DOLLAR"}},
                    "output": {"person": {"name": "Elizabeth Tagg", "title": "Principal", "email": "liz.tagg@iveracademy.co.uk", "email_status": "verified"}},
                }
            return 404, {}

        gw = ContactGateway(
            state_dir=self.state_dir,
            include_home=False,
            http_fn=fake_http,
            sleep_fn=lambda _: None,
            mx_fn=lambda em: {"ok": True, "has_mx": True, "mx_provider": "mimecast", "records": ["mx1"]},
        )

        # Default allow_paid=False must NOT call paid Apollo /people/match
        r_free = gw.email_enrich(domain="iveracademy.co.uk", first_name="Elizabeth", last_name="Tagg", apollo_person_id="p_liz", allow_paid=False)
        self.assertFalse(r_free["ok"])
        self.assertEqual(r_free["usd_cost"], 0.0)
        self.assertFalse(any(c.get("payload", {}).get("endpoint") == "/people/match" for c in calls if isinstance(c.get("payload"), dict)))

        # With allow_paid=True, polls HTTP 202 and gets verified direct email + MX
        r_paid = gw.email_enrich(domain="iveracademy.co.uk", first_name="Elizabeth", last_name="Tagg", apollo_person_id="p_liz", allow_paid=True)
        self.assertTrue(r_paid["ok"])
        self.assertEqual(r_paid["email"], "liz.tagg@iveracademy.co.uk")
        self.assertEqual(r_paid["verification_level"], "verified_direct")
        self.assertAlmostEqual(r_paid["usd_cost"], 0.026, places=6)

    def test_whitelist_blocks_unknown_endpoints_and_social_hardlocks_zero(self) -> None:
        def fake_http(method, url, headers, payload, timeout):
            if url.endswith("/v1/run"):
                self.assertEqual(payload["maxCost"], 0.0)
                return 200, {"runId": "s1", "status": "COMPLETED", "providerResponse": {"httpStatus": 200}, "output": {"posts": [{"title": "Pricking irons"}]}}
            return 404, {}

        gw = ContactGateway(state_dir=self.state_dir, include_home=False, http_fn=fake_http, sleep_fn=lambda _: None)
        blocked = gw.monid.run_endpoint("saperly", "/provision-numbers", {"body": {}}, allow_paid=True)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["blocked"], "not_whitelisted")

        soc = gw.social_intel(platform="reddit", action="search", query="pricking iron")
        self.assertTrue(soc["ok"])
        self.assertEqual(soc["usd_cost"], 0.0)

    def test_init_and_4host_mcp_install_and_mcp_tools(self) -> None:
        src_env = self.tmp_dir / "repo.env"
        src_env.write_text("SPACEMAIL_PASSWORD=secret_do_not_copy\nMONID_API_KEY=monid_x\nHUNTER_API_KEY=hunt_y\n", encoding="utf-8")
        new_state = self.tmp_dir / "gw_home"
        init_res = init_gateway_home(state_dir=new_state, from_env=src_env)
        self.assertTrue(init_res["ok"])
        env_txt = (new_state / ".env").read_text(encoding="utf-8")
        self.assertIn("MONID_API_KEY=monid_x", env_txt)
        self.assertNotIn("SPACEMAIL_PASSWORD", env_txt)

        agy_cfg = self.tmp_dir / "mcp_config.json"
        claude_cfg = self.tmp_dir / ".claude.json"
        codex_cfg = self.tmp_dir / "config.toml"
        dsh_dir = self.tmp_dir / ".dsh"
        (dsh_dir / "profiles" / "desktop").mkdir(parents=True)
        (dsh_dir / "profiles" / "desktop" / "cordis.patch.yml").write_text(
            "- id: sample-defaults\n"
            "  config:\n"
            "    mode: !!js process.env.DSH_PERMISSION_MODE ?? 'workspace-write'\n"
            "- insert:\n"
            "    - id: existing\n"
            "      name: '@deepseek-ai/dsh-mcp-client'\n"
            "      config:\n"
            "        transport: stdio\n"
            "        serverName: existing\n"
            "        command: 'existing.exe'\n",
            encoding="utf-8",
        )

        inst = install_mcp_configs(
            state_dir=new_state,
            command="contact-gateway",
            agy_config=agy_cfg,
            claude_config=claude_cfg,
            codex_config=codex_cfg,
            dsh_dir=dsh_dir,
            dsh_profiles=("desktop",),
            home_dir=self.tmp_dir,
        )
        self.assertTrue(inst["ok"])
        self.assertIn("contact-gateway", json.loads(agy_cfg.read_text(encoding="utf-8"))["mcpServers"])
        self.assertIn("contact-gateway", json.loads(claude_cfg.read_text(encoding="utf-8"))["mcpServers"])
        self.assertIn("[mcp_servers.contact-gateway]", codex_cfg.read_text(encoding="utf-8"))
        dsh_text = (dsh_dir / "profiles" / "desktop" / "cordis.patch.yml").read_text(encoding="utf-8")
        self.assertIn("id: contact-gateway", dsh_text)
        self.assertIn("serverName: contact-gateway", dsh_text)
        self.assertIn("serverName: existing", dsh_text)
        self.assertIn("!!js process.env.DSH_PERMISSION_MODE ?? 'workspace-write'", dsh_text)
        self.assertTrue(_dsh_contact_entry_configured(dsh_text))
        self.assertFalse(_dsh_contact_entry_configured(
            "- insert:\n    - id: contact-gateway\n      type: '@deepseek-ai/dsh-mcp-client'\n      config:\n        transport: stdio\n"
        ))
        self.assertEqual(len(MCP_TOOLS), 4)

        gw = ContactGateway(state_dir=new_state, include_home=False, http_fn=lambda *a: (200, {}))
        q = handle_tool_call(gw, "cg_quota_status", {"live": False})
        self.assertTrue(q["ok"])


if __name__ == "__main__":
    unittest.main()

# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "pyyaml>=6.0.2",
# ]
# ///
"""CI-safe offline L1/L2/packaging/bootstrap tests for agent-web-gateway."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import tomllib
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import web_gateway as wg  # noqa: E402


TEST_CREDS = {
    "EXA_API_KEY": "exa-test-key-00000001",
    "TAVILY_API_KEY": "tvly-test-key-00000001",
    "BRIGHTDATA_API_TOKEN": "bd-test-token-00000001",
    "FIRECRAWL_API_KEY": "fc-test-key-00000001",
    "DEEPSEEK_API_KEY": "sk-test-key-00000001",
}


class Clock:
    def __init__(self, start: dt.datetime | None = None) -> None:
        self.current = start or dt.datetime(2026, 12, 7, 12, 0, 0, tzinfo=dt.timezone.utc)

    def now(self) -> dt.datetime:
        return self.current

    def advance(self, **kwargs) -> None:
        self.current = self.current + dt.timedelta(**kwargs)


def make_gateway(
    tmp_dir: str,
    *,
    http_fn=None,
    tcp_probe_fn=None,
    now_fn=None,
    creds=None,
) -> wg.WebGateway:
    return wg.WebGateway(
        state_dir=Path(tmp_dir),
        config=wg.load_routing_config(),
        creds=dict(TEST_CREDS if creds is None else creds),
        http_fn=http_fn,
        tcp_probe_fn=tcp_probe_fn or (lambda h, p, t: (True, 1.0, "")),
        now_fn=now_fn,
    )


class WebGatewayL1Tests(unittest.TestCase):
    def test_1_routing_priority_and_exclusions(self) -> None:
        cfg = wg.load_routing_config()
        self.assertEqual(cfg["search_routes"]["google_serp"], ["searxng", "exa", "tavily", "deepseek"])
        self.assertNotIn("brightdata", cfg["search_routes"]["google_serp"])
        self.assertNotIn("firecrawl", cfg["search_routes"]["google_serp"])
        self.assertEqual(cfg["search_routes"]["zh_supply"], ["deepseek", "tavily"])
        self.assertNotIn("searxng", cfg["search_routes"]["zh_supply"])
        self.assertEqual(cfg["search_routes"]["lookalike"][0], "exa_similar")

    def test_2_four_level_proxy_agnostic_transport(self) -> None:
        _, m_local = wg.resolve_transport("http://127.0.0.1:8888/search", env={"HTTPS_PROXY": "http://127.0.0.1:9999"})
        self.assertEqual(m_local, "local_direct")

        _, m_env = wg.resolve_transport("https://api.tavily.com/search", env={"HTTPS_PROXY": "http://127.0.0.1:8118"})
        self.assertEqual(m_env, "env_proxy")

        _, m_reg = wg.resolve_transport(
            "https://api.tavily.com/search",
            env={},
            registry_proxies_fn=lambda: {"https": "http://127.0.0.1:9000"},
        )
        self.assertEqual(m_reg, "wininet_system_proxy")

        _, m_tun = wg.resolve_transport(
            "https://api.tavily.com/search",
            env={},
            registry_proxies_fn=lambda: {},
        )
        self.assertEqual(m_tun, "tun_ipv4_first")

    def test_3_cache_hit_ttl_expiration_and_fresh_bypass(self) -> None:
        clock = Clock()
        calls = 0

        def mock_http(url, **kwargs):
            nonlocal calls
            calls += 1
            return {
                "ok": True,
                "status": 200,
                "body": json.dumps({"results": [{"title": f"Result {calls}", "url": f"https://b{calls}.co.uk"}]}),
                "headers": {},
            }

        with tempfile.TemporaryDirectory() as tmp:
            gw = make_gateway(tmp, http_fn=mock_http, tcp_probe_fn=lambda h, p, t: (False, 5.0, "offline"), now_fn=clock.now)
            r1 = gw.web_search("custom cake boxes uk", intent="general")
            self.assertTrue(r1["ok"])
            self.assertFalse(r1["cache_hit"])
            self.assertEqual(calls, 1)

            r2 = gw.web_search("custom cake boxes uk", intent="general")
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["cache_hit"])
            self.assertEqual(calls, 1)

            clock.advance(days=8)
            r3 = gw.web_search("custom cake boxes uk", intent="general")
            self.assertFalse(r3["cache_hit"])
            self.assertEqual(calls, 2)

            r4 = gw.web_search("custom cake boxes uk", intent="general", fresh=True)
            self.assertFalse(r4["cache_hit"])
            self.assertEqual(calls, 3)

    def test_4_negative_result_never_cached(self) -> None:
        def mock_http(url, **kwargs):
            if "tavily" in url:
                return {"ok": True, "status": 200, "body": json.dumps({"results": []}), "headers": {}}
            if "exa" in url:
                return {"ok": False, "status": 429, "body": "rate limit", "error": "HTTPError 429", "headers": {}}
            return {"ok": False, "status": 500, "body": "err", "error": "HTTPError 500", "headers": {}}

        with tempfile.TemporaryDirectory() as tmp:
            gw = make_gateway(tmp, http_fn=mock_http, tcp_probe_fn=lambda h, p, t: (False, 5.0, "offline"))
            res = gw.web_search("empty test query", intent="general")
            self.assertFalse(res["ok"])
            self.assertEqual(gw.web_quota_status()["cache_entries"], 0)

    def test_5_circuit_breaker_trips_and_recovers(self) -> None:
        clock = Clock()
        tavily_calls = 0

        def mock_http(url, **kwargs):
            nonlocal tavily_calls
            if "api.tavily.com" in url:
                tavily_calls += 1
                if tavily_calls <= 3:
                    return {"ok": False, "status": 500, "body": "server error", "error": "HTTPError 500", "headers": {}}
                return {
                    "ok": True,
                    "status": 200,
                    "body": json.dumps({"results": [{"title": "Recovered", "url": "https://ok.co.uk"}]}),
                    "headers": {},
                }
            if "api.exa.ai" in url:
                return {
                    "ok": True,
                    "status": 200,
                    "body": json.dumps({"results": [{"title": "Exa Fallback", "url": "https://exa.co.uk"}]}),
                    "headers": {},
                }
            return {"ok": False, "status": 500, "error": "unexpected", "headers": {}}

        with tempfile.TemporaryDirectory() as tmp:
            gw = make_gateway(tmp, http_fn=mock_http, tcp_probe_fn=lambda h, p, t: (False, 5.0, "offline"), now_fn=clock.now)
            for idx in range(3):
                r = gw.web_search(f"breaker query {idx}", intent="general", fresh=True)
                self.assertEqual(r["provider_used"], "exa")
            self.assertEqual(tavily_calls, 3)

            r4 = gw.web_search("breaker query 3", intent="general", fresh=True)
            self.assertEqual(r4["provider_used"], "exa")
            self.assertEqual(tavily_calls, 3)
            self.assertTrue(any(a.get("skipped") == "circuit_breaker" and a.get("provider") == "tavily" for a in r4["attempts"]))

            clock.advance(seconds=601)
            r5 = gw.web_search("breaker query 4", intent="general", fresh=True)
            self.assertEqual(r5["provider_used"], "tavily")
            self.assertEqual(tavily_calls, 4)

    def test_6_searxng_offline_300ms_probe_skips_cleanly(self) -> None:
        http_urls: list[str] = []

        def mock_http(url, **kwargs):
            http_urls.append(url)
            if "api.exa.ai" in url:
                return {"ok": True, "status": 200, "body": json.dumps({"results": [{"title": "Exa UK", "url": "https://ukbakery.co.uk"}]}), "headers": {}}
            raise AssertionError(f"Unexpected URL: {url}")

        with tempfile.TemporaryDirectory() as tmp:
            gw = make_gateway(tmp, http_fn=mock_http, tcp_probe_fn=lambda h, p, t: (False, 300.0, "timed out"))
            res = gw.web_search("cake boxes uk", intent="google_serp")
            self.assertTrue(res["ok"])
            self.assertEqual(res["provider_used"], "exa")
            self.assertTrue(any(a.get("skipped") == "wsl_offline" for a in res["attempts"]))
            self.assertFalse(any("8888" in u for u in http_urls))
            quota = gw.web_quota_status()
            self.assertFalse((quota["breakers"].get("searxng") or {}).get("active", False))

    def test_7_firecrawl_reserve_floor_blocks_at_200(self) -> None:
        fc_calls = 0

        def mock_http(url, **kwargs):
            nonlocal fc_calls
            if "firecrawl.dev" in url:
                fc_calls += 1
                return {"ok": True, "status": 200, "body": json.dumps({"data": {"markdown": "x" * 200}}), "headers": {}}
            return {"ok": False, "status": 403, "body": "blocked", "error": "HTTPError 403", "headers": {}}

        with tempfile.TemporaryDirectory() as tmp:
            creds = dict(TEST_CREDS, FIRECRAWL_CREDITS_REMAINING="200")
            gw = make_gateway(tmp, http_fn=mock_http, creds=creds)
            res = gw.web_fetch("https://hard.example.co.uk/", mode="auto")
            self.assertFalse(res["ok"])
            self.assertTrue(res["needs_browser"])
            self.assertEqual(fc_calls, 0)
            self.assertTrue(any(a.get("blocked") == "firecrawl_reserve_floor" for a in res["attempts"]))

    def test_8_deepseek_rmb_cap_and_80pct_warning(self) -> None:
        ds_calls = 0

        def mock_http(url, **kwargs):
            nonlocal ds_calls
            if "api.deepseek.com" in url:
                ds_calls += 1
                return {
                    "ok": True,
                    "status": 200,
                    "body": json.dumps({"results": [{"title": "CN Box", "url": "https://cn.example.com"}]}),
                    "headers": {},
                }
            if "api.tavily.com" in url:
                return {
                    "ok": True,
                    "status": 200,
                    "body": json.dumps({"results": [{"title": "Tavily Fallback", "url": "https://tav.example.com"}]}),
                    "headers": {},
                }
            raise AssertionError(f"Unexpected URL: {url}")

        with tempfile.TemporaryDirectory() as tmp:
            clock = Clock()
            gw = make_gateway(tmp, http_fn=mock_http, now_fn=clock.now)
            gw._record_usage("deepseek", ok=True, rmb=19.995)
            q_warn = gw.web_quota_status()
            self.assertTrue(q_warn["deepseek_warn"])
            self.assertFalse(q_warn["deepseek_blocked"])

            r1 = gw.web_search("cake factory shenzhen", intent="zh_supply", fresh=True)
            self.assertEqual(r1["provider_used"], "deepseek")
            self.assertEqual(ds_calls, 1)

            q_cap = gw.web_quota_status()
            self.assertTrue(q_cap["deepseek_blocked"])
            self.assertIn("DeepSeek已熔断", q_cap["summary_line"])

            r2 = gw.web_search("cake factory dongguan", intent="zh_supply", fresh=True)
            self.assertEqual(r2["provider_used"], "tavily")
            self.assertEqual(ds_calls, 1)
            self.assertTrue(any(a.get("blocked") == "deepseek_rmb_cap_reached" for a in r2["attempts"]))

    def test_9_maps_search_routes_to_browser_with_zero_api_cost(self) -> None:
        calls = 0

        def mock_http(url, **kwargs):
            nonlocal calls
            calls += 1
            return {}

        with tempfile.TemporaryDirectory() as tmp:
            gw = make_gateway(tmp, http_fn=mock_http)
            res = gw.web_maps_search("bakery boxes wholesale", market="UK")
            self.assertTrue(res["ok"])
            self.assertTrue(res["needs_browser"])
            self.assertEqual(res["recommended_action"], "ephemeral_readonly_taskspace")
            self.assertIn("google.com/maps/search/", res["maps_url"])
            self.assertEqual(calls, 0)

    def test_10_mcp_jsonrpc_contract_and_observability_helper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(wg.format_health_line(tmp), "")
            self.assertFalse((Path(tmp) / "web_gateway.db").exists())

            gw = make_gateway(
                tmp,
                http_fn=lambda u, **kw: {
                    "ok": True,
                    "status": 200,
                    "body": json.dumps({"results": [{"title": "MCP Hit", "url": "https://mcp.example.co.uk"}]}),
                    "headers": {},
                },
                tcp_probe_fn=lambda h, p, t: (False, 5.0, "offline"),
            )
            init_resp = wg.handle_mcp_request(gw, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "agent-web-gateway")

            notif_resp = wg.handle_mcp_request(gw, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.assertIsNone(notif_resp)

            list_resp = wg.handle_mcp_request(gw, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            tool_names = [t["name"] for t in list_resp["result"]["tools"]]
            self.assertEqual(tool_names, ["web_search", "web_maps_search", "web_fetch", "web_map", "web_quota_status"])

            call_search = wg.handle_mcp_request(
                gw,
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "web_search", "arguments": {"query": "uk macarons box", "intent": "general"}}},
            )
            self.assertFalse(call_search["result"]["isError"])
            payload = json.loads(call_search["result"]["content"][0]["text"])
            self.assertEqual(payload["provider_used"], "tavily")

            bad_call = wg.handle_mcp_request(
                gw,
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "nonexistent", "arguments": {}}},
            )
            self.assertTrue(bad_call["result"]["isError"])

            line = wg.format_health_line(tmp)
            self.assertIn("本月搜索网关", line)
            self.assertIn("Tavily `1/1000`", line)


class WebGatewayL2FixtureTests(unittest.TestCase):
    def test_l2_1_shopify_bakery_strips_noise_and_extracts_contacts(self) -> None:
        shopify_html = """<!doctype html><html><head><title>SweetBox Bakery UK</title>
        <script src="https://cdn.shopify.com/s/files/theme.js"></script></head><body>
        <div id="onetrust-consent-sdk">We use cookies! Accept all cookies!</div>
        <svg viewBox="0 0 100 100"><path d="M0 0h100v100z"/></svg>
        <img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUg==" alt="logo" />
        <h1>Compostable Cake Boxes Wholesale</h1>
        <p>Trade accounts for UK independent bakeries using plastic-free letterbox packaging.</p>
        <a href="/pages/wholesale">Wholesale Enquiries</a>
        <a href="mailto:wholesale@sweetbox.co.uk">Email Wholesale</a>
        <a href="https://wa.me/447700900123">WhatsApp</a>
        <a href="https://instagram.com/sweetboxuk">IG</a>
        <script>var secret="no@badscript.example";</script></body></html>"""

        with tempfile.TemporaryDirectory() as tmp:
            gw = make_gateway(tmp, http_fn=lambda u, **kw: {"ok": True, "status": 200, "body": shopify_html, "headers": {}})
            res = gw.web_fetch("https://sweetbox.co.uk/", mode="auto")
            self.assertTrue(res["ok"])
            self.assertEqual(res["provider_used"], "python_l1")
            self.assertNotIn("Accept all cookies", res["markdown"])
            self.assertNotIn("data:image", res["markdown"])
            self.assertEqual(res["contacts"]["cms"], "shopify")
            self.assertEqual(res["contacts"]["emails"], ["wholesale@sweetbox.co.uk"])
            self.assertEqual(res["contacts"]["whatsapp_handles"], ["447700900123"])
            self.assertEqual(res["contacts"]["social"]["instagram"], ["sweetboxuk"])
            self.assertIn("wholesale", res["contacts"]["signals"])

    def test_l2_3_blank_spa_shell_rejected_from_cache_and_requests_browser(self) -> None:
        spa_html = """<!doctype html><html><head><title>Expo Exhibitors</title></head><body>
        <div id="root"></div><script id="__NEXT_DATA__" type="application/json">{"props":{}}</script></body></html>"""

        with tempfile.TemporaryDirectory() as tmp:
            gw = make_gateway(
                tmp,
                http_fn=lambda u, **kw: (
                    {"ok": True, "status": 200, "body": spa_html, "headers": {}}
                    if "exhibitors.example" in u and "jina" not in u
                    else {"ok": False, "status": 404, "body": "", "error": "empty", "headers": {}}
                ),
                creds={},
            )
            res = gw.web_fetch("https://exhibitors.example.com/", mode="auto")
            self.assertFalse(res["ok"])
            self.assertTrue(res["needs_browser"])
            self.assertIn("is_spa_shell", res["quality_flags"])
            self.assertEqual(gw.web_quota_status()["cache_entries"], 0)

    def test_l2_4_cloudflare_challenge_and_markdown_directory_fallback(self) -> None:
        cf_html = """<!doctype html><html><head><title>Just a moment...</title></head><body>
        <div class="cf-browser-verification">Enable JavaScript and cookies to continue.</div></body></html>"""
        jina_dir_md = (
            "# UK Bakery Exhibitors 2026\n\n"
            + ("Browse certified independent food packaging suppliers and box makers. " * 4)
            + "\n- [North Bake Ltd](https://northbake.co.uk)\n"
            + "- [Website](https://cotswoldbox.co.uk/trade)\n"
            + "- [Instagram](https://instagram.com/ukexpo)\n"
            + "- [About Us](https://expo-host.co.uk/about)\n"
        )

        with tempfile.TemporaryDirectory() as tmp:
            gw = make_gateway(
                tmp,
                http_fn=lambda u, **kw: (
                    {"ok": True, "status": 200, "body": jina_dir_md, "headers": {}}
                    if "r.jina.ai" in u
                    else {"ok": False, "status": 403, "body": cf_html, "error": "HTTPError 403", "headers": {}}
                ),
            )
            res = gw.web_fetch("https://expo-host.co.uk/exhibitors", mode="directory")
            self.assertTrue(res["ok"])
            self.assertEqual(res["provider_used"], "jina_l2")
            self.assertEqual(
                res["items"],
                [
                    {"name": "North Bake Ltd", "url": "https://northbake.co.uk", "domain": "northbake.co.uk"},
                    {"name": "cotswoldbox.co.uk", "url": "https://cotswoldbox.co.uk/trade", "domain": "cotswoldbox.co.uk"},
                ],
            )
            self.assertFalse((gw.web_quota_status()["breakers"].get("python_l1") or {}).get("active", False))

    def test_l2_5_dead_site_and_tun_fakeip_short_circuit_without_breaker(self) -> None:
        bd_calls = 0

        def mock_http(url, **kwargs):
            nonlocal bd_calls
            if "brightdata" in url:
                bd_calls += 1
                return {"ok": True, "status": 200, "body": "unexpected", "headers": {}}
            if "r.jina.ai" in url:
                return {
                    "ok": False,
                    "status": 422,
                    "body": "",
                    "error": 'HTTPError 422: {"name":"SubmittedDataMalformedError","message":"Domain \'fakeip-dead.invalid\' could not be resolved"}',
                    "headers": {},
                }
            if "missing404" in url:
                return {"ok": False, "status": 404, "body": "", "error": "HTTPError 404", "headers": {}}
            return {
                "ok": False,
                "status": 0,
                "body": "",
                "error": "URLError(SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol'))",
                "headers": {},
            }

        with tempfile.TemporaryDirectory() as tmp:
            gw = make_gateway(tmp, http_fn=mock_http)
            r404 = gw.web_fetch("https://missing404.co.uk/", mode="contacts")
            self.assertFalse(r404["ok"])
            self.assertTrue(r404["dead_site"])
            self.assertFalse(r404["needs_browser"])
            self.assertEqual(r404["provider_used"], "python_l1")

            for idx in range(4):
                rdns = gw.web_fetch(f"https://fakeip-dead-{idx}.invalid/", mode="contacts")
                self.assertFalse(rdns["ok"])
                self.assertTrue(rdns["dead_site"])
                self.assertFalse(rdns["needs_browser"])
                self.assertEqual(rdns["provider_used"], "jina_l2")

            self.assertEqual(bd_calls, 0)
            q = gw.web_quota_status()
            self.assertFalse((q["breakers"].get("python_l1") or {}).get("active", False))
            self.assertFalse((q["breakers"].get("jina_l2") or {}).get("active", False))


class PackagingBootstrapTests(unittest.TestCase):
    def test_11_state_dir_and_credential_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            (fake_home / ".web-gateway").mkdir()
            (fake_home / ".web-gateway" / ".env").write_text("EXA_API_KEY=exa-home-val\n", encoding="utf-8")

            prev_home = os.environ.pop("WEB_GATEWAY_HOME", None)
            prev_soho = os.environ.pop("SOHO_STATE_DIR", None)
            try:
                self.assertEqual(wg.get_state_dir(home_dir=fake_home), fake_home / ".web-gateway")
                os.environ["SOHO_STATE_DIR"] = str(fake_home / "soho-alias")
                self.assertEqual(wg.get_state_dir(home_dir=fake_home), fake_home / "soho-alias")
                os.environ["WEB_GATEWAY_HOME"] = str(fake_home / "gw-home")
                self.assertEqual(wg.get_state_dir(home_dir=fake_home), fake_home / "gw-home")
                self.assertEqual(wg.get_state_dir(fake_home / "explicit"), fake_home / "explicit")
            finally:
                if prev_home is not None:
                    os.environ["WEB_GATEWAY_HOME"] = prev_home
                else:
                    os.environ.pop("WEB_GATEWAY_HOME", None)
                if prev_soho is not None:
                    os.environ["SOHO_STATE_DIR"] = prev_soho
                else:
                    os.environ.pop("SOHO_STATE_DIR", None)

            iso_env = Path(tmp) / "iso.env"
            iso_env.write_text("TAVILY_API_KEY=tvly-iso-123456\n", encoding="utf-8")
            loaded = wg.load_credentials(env_path=iso_env, env={}, include_home=False)
            self.assertEqual(loaded, {"TAVILY_API_KEY": "tvly-iso-123456"})

    def test_12_init_gateway_home_filters_secrets_and_copies_db_and_searxng(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_env = root / "old-repo.env"
            src_env.write_text(
                "\n".join(
                    [
                        "SMTP_PASSWORD=super-secret-mail-pw",
                        "TELEGRAM_BOT_TOKEN=123456:telegram-secret",
                        "EXA_API_KEY=exa-migrated-11111111",
                        "TAVILY_API_KEY=tvly-migrated-22222222",
                        "BRIGHTDATA_API_TOKEN=bd-migrated-33333333",
                        "FIRECRAWL_CREDITS_REMAINING=535",
                    ]
                ),
                encoding="utf-8",
            )
            src_db = root / "old.db"
            gw_old = make_gateway(str(root / "old_state"), http_fn=lambda u, **kw: {})
            src_db = gw_old.db_path

            target_home = root / "new-home"
            res = wg.init_gateway_home(
                state_dir=target_home,
                from_env=src_env,
                from_db=src_db,
                with_searxng=True,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["db_copied"])
            self.assertEqual(set(res["imported_keys"]), {"EXA_API_KEY", "TAVILY_API_KEY", "BRIGHTDATA_API_TOKEN", "FIRECRAWL_CREDITS_REMAINING"})

            copied_env_txt = (target_home / ".env").read_text(encoding="utf-8")
            self.assertNotIn("SMTP_PASSWORD", copied_env_txt)
            self.assertNotIn("TELEGRAM_BOT_TOKEN", copied_env_txt)
            self.assertIn("EXA_API_KEY=exa-migrated-11111111", copied_env_txt)
            self.assertTrue((target_home / "search-routing.json").is_file())
            self.assertTrue((target_home / "web_gateway.db").is_file())
            self.assertTrue((target_home / "searxng" / "docker-compose.yml").is_file())
            settings_txt = (target_home / "searxng" / "searxng-settings.yml").read_text(encoding="utf-8")
            self.assertNotIn("REPLACE_WITH_RANDOM_HEX", settings_txt)
            self.assertIn("formats:", settings_txt)

    def test_13_install_mcp_configs_dry_run_backups_and_toml_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sdir = home / ".web-gateway"
            agy = home / ".gemini" / "config" / "mcp_config.json"
            claude = home / ".claude.json"
            codex = home / ".codex" / "config.toml"
            agy.parent.mkdir(parents=True)
            codex.parent.mkdir(parents=True)

            agy.write_text(json.dumps({"mcpServers": {"exa": {"command": "npx"}, "web-gateway": {"command": "old"}}}), encoding="utf-8")
            claude.write_text(json.dumps({"mcpServers": {"tavily": {"command": "npx"}}}), encoding="utf-8")
            codex.write_text(
                '[mcp_servers.exa]\ncommand = "npx"\n\n'
                '[mcp_servers."web-gateway"]\ntype = "stdio"\ncommand = "old-py"\nargs = ["old.py", "mcp"]\n\n'
                '[mcp_servers.other]\nurl = "https://other.example/mcp"\n',
                encoding="utf-8",
            )

            dry = wg.install_mcp_configs(
                command=r"C:\Users\demo\.local\bin\web-gateway.exe",
                state_dir=sdir,
                agy_config=agy,
                claude_config=claude,
                codex_config=codex,
                dry_run=True,
                home_dir=home,
            )
            self.assertTrue(dry["ok"])
            self.assertEqual(json.loads(agy.read_text(encoding="utf-8"))["mcpServers"]["web-gateway"]["command"], "old")

            applied = wg.install_mcp_configs(
                command=r"C:\Users\demo\.local\bin\web-gateway.exe",
                state_dir=sdir,
                agy_config=agy,
                claude_config=claude,
                codex_config=codex,
                dry_run=False,
                home_dir=home,
            )
            self.assertTrue(applied["ok"])
            self.assertEqual(json.loads(agy.read_text(encoding="utf-8"))["mcpServers"]["web-gateway"]["args"], ["mcp"])
            self.assertEqual(json.loads(claude.read_text(encoding="utf-8"))["mcpServers"]["web-gateway"]["type"], "stdio")
            parsed_toml = tomllib.loads(codex.read_text(encoding="utf-8"))
            codex_entry = parsed_toml["mcp_servers"]["web-gateway"]
            self.assertNotIn("type", codex_entry)
            self.assertEqual(codex_entry["command"], r"C:\Users\demo\.local\bin\web-gateway.exe")
            self.assertEqual(codex_entry["args"], ["mcp"])
            self.assertEqual(codex_entry["startup_timeout_sec"], 20)
            self.assertEqual(parsed_toml["mcp_servers"]["other"]["url"], "https://other.example/mcp")
            self.assertEqual(len(list((sdir / "backups").glob("*.bak"))), 3)

            doc = wg.run_doctor(
                state_dir=sdir,
                agy_config=agy,
                claude_config=claude,
                codex_config=codex,
                tcp_probe_fn=lambda h, p, t: (False, 5.0, "offline"),
                home_dir=home,
                include_home=False,
            )
            self.assertTrue(doc["ok"])
            self.assertTrue(doc["mcp_targets"]["agy"]["configured"])
            self.assertTrue(doc["mcp_targets"]["claude"]["configured"])
            self.assertTrue(doc["mcp_targets"]["codex"]["configured"])

    def test_14_install_mcp_dsh_profiles_preserves_comments_and_off_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sdir = home / ".web-gateway"
            dsh_dir = home / ".dsh"
            for prof in ("desktop", "web", "headless"):
                pdir = dsh_dir / "profiles" / prof
                pdir.mkdir(parents=True)
                sample = (
                    "- id: agent-default-model # magpie\n"
                    "  config:\n"
                    '    reasoningEfforts:\n'
                    '      "off": none\n'
                    "      high: high\n"
                )
                if prof == "desktop":
                    sample += (
                        "- insert:\n"
                        "    - id: mcp-cua-driver\n"
                        '      name: "@deepseek-ai/dsh-mcp-client"\n'
                        "      config:\n"
                        "        transport: stdio\n"
                        "        serverName: cua-driver\n"
                        '        command: "C:/cua/cua-driver.exe"\n'
                        "        args:\n"
                        "          - mcp\n"
                    )
                (pdir / "cordis.patch.yml").write_text(sample, encoding="utf-8")

            res = wg.install_mcp_configs(
                targets=("dsh",),
                command=r"C:\Users\demo\.local\bin\web-gateway.EXE",
                state_dir=sdir,
                dsh_dir=dsh_dir,
                dry_run=False,
                home_dir=home,
            )
            self.assertTrue(res["ok"])
            for prof in ("desktop", "web", "headless"):
                txt = (dsh_dir / "profiles" / prof / "cordis.patch.yml").read_text(encoding="utf-8")
                self.assertIn("# magpie", txt)
                self.assertIn('"off": none', txt)
                self.assertIn("- id: mcp-web-gateway", txt)
                self.assertIn('command: "C:/Users/demo/.local/bin/web-gateway.EXE"', txt)
                if prof == "desktop":
                    self.assertIn("- id: mcp-cua-driver", txt)

            # Idempotent re-run updates in place without duplicating mcp-web-gateway
            res2 = wg.install_mcp_configs(
                targets=("dsh",),
                command=r"C:\Users\demo\.local\bin\web-gateway-v2.EXE",
                state_dir=sdir,
                dsh_dir=dsh_dir,
                dry_run=False,
                home_dir=home,
            )
            self.assertTrue(res2["ok"])
            desk_txt = (dsh_dir / "profiles" / "desktop" / "cordis.patch.yml").read_text(encoding="utf-8")
            self.assertEqual(desk_txt.count("- id: mcp-web-gateway"), 1)
            self.assertIn("web-gateway-v2.EXE", desk_txt)

            doc = wg.run_doctor(
                state_dir=sdir,
                dsh_dir=dsh_dir,
                tcp_probe_fn=lambda h, p, t: (False, 5.0, "offline"),
                home_dir=home,
                include_home=False,
            )
            self.assertTrue(doc["mcp_targets"]["dsh"]["configured"])
            for prof in ("desktop", "web", "headless"):
                self.assertTrue(doc["mcp_targets"]["dsh"]["profiles"][prof]["configured"])

    def test_15_web_map_zero_cost_and_firecrawl_fallback_with_reserve_floor(self) -> None:
        fc_calls = 0

        def mock_http(url, **kwargs):
            nonlocal fc_calls
            if url.endswith("/robots.txt"):
                return {"ok": True, "status": 200, "body": "Sitemap: https://shop.co.uk/sitemap.xml\n", "headers": {}}
            if url.endswith("/sitemap.xml"):
                return {
                    "ok": True,
                    "status": 200,
                    "body": "<urlset><url><loc>https://shop.co.uk/wholesale</loc></url><url><loc>https://shop.co.uk/about</loc></url></urlset>",
                    "headers": {},
                }
            if url == "https://shop.co.uk/":
                return {
                    "ok": True,
                    "status": 200,
                    "body": '<a href="/contact">Contact</a><a href="https://external.example/x">Ext</a>',
                    "headers": {},
                }
            if "api.firecrawl.dev/v1/map" in url:
                fc_calls += 1
                return {
                    "ok": True,
                    "status": 200,
                    "body": json.dumps({"links": ["https://spa.co.uk/wholesale", "https://spa.co.uk/trade"]}),
                    "headers": {},
                }
            return {"ok": False, "status": 403, "body": "", "error": "403", "headers": {}}

        with tempfile.TemporaryDirectory() as tmp:
            gw = make_gateway(tmp, http_fn=mock_http)
            # Zero-cost sitemap + homepage discovery with keyword filter
            r1 = gw.web_map("https://shop.co.uk/", search="wholesale")
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["provider_used"], "python_map_l1")
            self.assertEqual(r1["urls"], ["https://shop.co.uk/wholesale"])
            self.assertEqual(fc_calls, 0)

            # Cached second call
            r1_cached = gw.web_map("https://shop.co.uk/", search="wholesale")
            self.assertTrue(r1_cached["cache_hit"])

            # Blocked SPA falls back to Firecrawl /v1/map and deducts 1 credit from shared Firecrawl ledger
            r2 = gw.web_map("https://spa.co.uk/")
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["provider_used"], "firecrawl_map")
            self.assertEqual(r2["cost_estimate"]["credits"], 1.0)
            self.assertEqual(fc_calls, 1)
            self.assertEqual(gw.web_quota_status()["firecrawl_remaining"], 999.0)

            # Reserve floor <= 200 blocks Firecrawl /v1/map
            gw_low = make_gateway(tmp + "_low", http_fn=mock_http, creds={"FIRECRAWL_API_KEY": "fc-test", "FIRECRAWL_CREDITS_REMAINING": "200"})
            r_blk = gw_low.web_map("https://spa.co.uk/", use_firecrawl=True)
            self.assertFalse(r_blk["ok"])
            self.assertEqual(r_blk["attempts"][0]["blocked"], "firecrawl_reserve_floor")

    def test_16_web_fetch_branding_mode_cache_and_reserve_floor(self) -> None:
        calls = 0

        def mock_http(url, **kwargs):
            nonlocal calls
            if "api.firecrawl.dev/v1/scrape" in url:
                calls += 1
                self.assertEqual(kwargs.get("json_body", {}).get("formats"), ["branding", "markdown"])
                return {
                    "ok": True,
                    "status": 200,
                    "body": json.dumps(
                        {
                            "data": {
                                "branding": {"colors": {"primary": "#1A365D"}, "fonts": [{"family": "Inter"}]},
                                "markdown": "# Brand Reference",
                                "metadata": {"title": "Ref Site"},
                            }
                        }
                    ),
                    "headers": {},
                }
            return {"ok": False, "status": 404, "body": "", "error": "not found", "headers": {}}

        with tempfile.TemporaryDirectory() as tmp:
            gw = make_gateway(tmp, http_fn=mock_http)
            r1 = gw.web_fetch("https://ref-brand.example/", mode="branding")
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["provider_used"], "firecrawl_branding")
            self.assertEqual(r1["branding"]["colors"]["primary"], "#1A365D")
            self.assertEqual(gw.web_quota_status()["firecrawl_remaining"], 999.0)

            # Second branding call hits SQLite cache (0 extra Firecrawl credits)
            r2 = gw.web_fetch("https://ref-brand.example/", mode="branding")
            self.assertTrue(r2["cache_hit"])
            self.assertEqual(r2["branding"]["colors"]["primary"], "#1A365D")
            self.assertEqual(calls, 1)

            # MCP tools/call routes web_map cleanly
            mcp_map = wg.handle_mcp_request(
                gw,
                {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "web_map", "arguments": {"url": "https://ref-brand.example/"}}},
            )
            self.assertFalse(mcp_map["result"]["isError"])

            # Reserve floor blocks branding mode at <= 200
            gw_low = make_gateway(tmp + "_low", http_fn=mock_http, creds={"FIRECRAWL_API_KEY": "fc-test", "FIRECRAWL_CREDITS_REMAINING": "180"})
            r_blk = gw_low.web_fetch("https://ref-brand.example/", mode="branding")
            self.assertFalse(r_blk["ok"])
            self.assertEqual(r_blk["blocked"], "firecrawl_reserve_floor")


if __name__ == "__main__":
    unittest.main(verbosity=2)

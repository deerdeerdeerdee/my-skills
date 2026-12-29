"""Comprehensive v1.0 architecture tests: registry, zero-code REST adapters, fidelity gate, delta budgets, negative cache, concurrent MCP & thin client."""
from __future__ import annotations

import datetime as dt
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import web_gateway as wg  # noqa: E402


class Clock:
    def __init__(self, start: dt.datetime | None = None) -> None:
        self.current = start or dt.datetime(2026, 12, 29, 12, 0, 0, tzinfo=dt.timezone.utc)

    def now(self) -> dt.datetime:
        return self.current

    def advance(self, **kwargs) -> None:
        self.current = self.current + dt.timedelta(**kwargs)


class V1ArchitectureTests(unittest.TestCase):
    def test_delta_safe_quota_override_deducts_subsequent_usage(self) -> None:
        def mock_http(url, **kwargs):
            if "api.firecrawl.dev/v2/map" in url:
                return {"ok": True, "status": 200, "headers": {}, "body": json.dumps({"success": True, "links": [{"url": f"{kwargs['json_body']['url']}/about"}]})}
            return {"ok": False, "status": 500, "headers": {}, "error": "unexpected"}

        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(
                state_dir=Path(tmp),
                creds={"FIRECRAWL_API_KEY": "fc-test"},
                http_fn=mock_http,
            )
            # Spend 2 credits first
            self.assertTrue(gw.web_map("https://s1.example/", use_firecrawl=True)["ok"])
            self.assertTrue(gw.web_map("https://s2.example/", use_firecrawl=True)["ok"])
            self.assertEqual(gw.web_quota_status()["firecrawl_remaining"], 998.0)

            # Calibrate remaining to 202 (baseline_used automatically records 2.0)
            gw.storage.set_quota_override("firecrawl", 202.0, family_members=gw.registry.family_providers("firecrawl"))
            self.assertEqual(gw.web_quota_status()["firecrawl_remaining"], 202.0)

            # Spend 2 more credits -> remaining MUST deduct down to 200.0!
            self.assertTrue(gw.web_map("https://s3.example/", use_firecrawl=True)["ok"])
            self.assertEqual(gw.web_quota_status()["firecrawl_remaining"], 201.0)
            self.assertTrue(gw.web_map("https://s4.example/", use_firecrawl=True)["ok"])
            self.assertEqual(gw.web_quota_status()["firecrawl_remaining"], 200.0)

            # Next call MUST be blocked at the 200 reserve floor!
            r_blk = gw.web_map("https://s5.example/", use_firecrawl=True)
            self.assertFalse(r_blk["ok"])
            self.assertEqual(r_blk["attempts"][0]["blocked"], "firecrawl_reserve_floor")

    def test_4class_error_attribution_prevents_false_breakers(self) -> None:
        self.assertEqual(
            wg.classify_error(
                200,
                "Page timed out: https://qcv-saddlery.com/en/course.html did not load within 45 s. Details: canceled",
                provider="brightdata_fetch",
                is_fetch=True,
            ),
            "target_error",
        )
        self.assertEqual(wg.classify_error(200, "empty markdown", provider="firecrawl_scrape", is_fetch=True), "target_error")
        self.assertEqual(wg.classify_error(200, "empty results", provider="firecrawl_search", is_fetch=False), "low_fidelity_or_empty")
        self.assertEqual(wg.classify_error(503, "service unavailable", provider="tavily", is_fetch=False), "provider_transient")
        self.assertEqual(wg.classify_error(432, "exceeded your plan limit", provider="tavily", is_fetch=False), "quota_exhausted")

        # End-to-end: 5 consecutive BrightData page timeouts never trip its circuit breaker
        def mock_http(url, **kwargs):
            if "mcp.brightdata.com" in url:
                body = kwargs.get("json_body") or {}
                if body.get("method") == "initialize":
                    return {"ok": True, "status": 200, "headers": {"mcp-session-id": "s1"}, "body": "{}"}
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {},
                    "body": json.dumps({"result": {"isError": True, "content": [{"text": "Page timed out: https://slow.example did not load within 45 s."}]}}),
                }
            return {"ok": False, "status": 403, "headers": {}, "body": "", "error": "HTTPError 403"}

        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(state_dir=Path(tmp), creds={"BRIGHTDATA_API_TOKEN": "bd-tok"}, http_fn=mock_http)
            for i in range(5):
                gw.web_fetch(f"https://slow-{i}.example/", mode="contacts")
            breakers = gw.web_quota_status()["breakers"]
            self.assertFalse((breakers.get("brightdata_fetch") or {}).get("active", False))

    def test_fidelity_gate_rejects_broken_urls_and_site_mismatch_and_escalates(self) -> None:
        calls: list[str] = []

        def mock_http(url, **kwargs):
            calls.append(url)
            if "api.keenable.ai/v1/search" in url:
                q = (kwargs.get("json_body") or {}).get("query", "")
                if "broken-redirect" in q:
                    return {
                        "ok": True,
                        "status": 200,
                        "headers": {},
                        "body": json.dumps({"results": [{"title": "Bad", "url": "http:///url?opi=89978449&q=CAES123"}]}),
                    }
                # Return wrong domain for site:linkedin.com/posts query
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {},
                    "body": json.dumps({"results": [{"title": "Exodus 2", "url": "https://www.biblegateway.com/passage/?search=Exodus"}]}),
                }
            if "api.tavily.com/search" in url:
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {},
                    "body": json.dumps(
                        {
                            "results": [
                                {"title": "LinkedIn Award", "url": "https://www.linkedin.com/posts/acme-solar-award", "content": "Contract awarded"}
                            ]
                        }
                    ),
                }
            return {"ok": False, "status": 500, "headers": {}, "error": "unexpected"}

        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(
                state_dir=Path(tmp),
                creds={"KEENABLE_API_KEY": "k-key", "TAVILY_API_KEY": "t-key"},
                http_fn=mock_http,
            )
            r1 = gw.web_search('site:linkedin.com/posts "contract award" solar', intent="general")
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["provider_used"], "tavily")
            self.assertTrue(any("site_constraint_violated" in str(a.get("error", "")) for a in r1["attempts"]))
            # Keenable breaker must NOT trip on fidelity escalation
            self.assertFalse((gw.web_quota_status()["breakers"].get("keenable") or {}).get("active", False))

            # Broken http:///url?opi= redirects are rejected and escalated
            r2 = gw.web_search("broken-redirect test", intent="general")
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["provider_used"], "tavily")
            self.assertTrue(any("all_urls_invalid" in str(a.get("error", "")) for a in r2["attempts"]))

    def test_zero_code_generic_http_adapters_serper_langsearch_bocha_and_custom_yaml(self) -> None:
        captured: list[tuple[str, dict, dict]] = []
        clock = Clock(dt.datetime(2026, 12, 29, 12, 0, 0, tzinfo=dt.timezone.utc))

        def mock_http(url, **kwargs):
            captured.append((url, kwargs.get("headers") or {}, kwargs.get("json_body") or {}))
            if "google.serper.dev/search" in url:
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {},
                    "body": json.dumps({"organic": [{"title": "UK Laser Ltd", "link": "https://uklaser.co.uk/", "snippet": "Precision nozzles", "date": "2 days ago"}]}),
                }
            if "api.langsearch.com/v1/web-search" in url:
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {},
                    "body": json.dumps(
                        {
                            "code": 200,
                            "data": {
                                "webPages": {
                                    "value": [{"name": "LangSearch Hit", "url": "https://lang.example/doc", "summary": "Clean RAG summary", "datePublished": "2026-12-28"}]
                                }
                            },
                        }
                    ),
                }
            if "api.bochaai.com/v1/web-search" in url:
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {},
                    "body": json.dumps(
                        {
                            "code": 200,
                            "data": {
                                "webPages": {
                                    "value": [{"name": "1688 源头厂家", "url": "https://detail.1688.com/offer/123456.html", "summary": "深圳卡套挂绳源头工厂"}]
                                }
                            },
                        }
                    ),
                }
            if "custom-wool.example/search" in url:
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {},
                    "body": json.dumps({"hits": [{"t": "Custom Wool", "u": "https://wool.example/1", "s": "Zero code YAML works"}]}),
                }
            return {"ok": False, "status": 500, "headers": {}, "error": "unexpected"}

        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            # 1. Serper with market="UK" -> gl="gb", recency="week" -> tbs="qdr:w"
            gw_s = wg.WebGateway(state_dir=sdir, creds={"SERPER_API_KEY": "serp-123"}, http_fn=mock_http, now_fn=clock.now)
            rs = gw_s.web_search("laser nozzle supplier", intent="google_serp", market="UK", recency="week")
            self.assertTrue(rs["ok"])
            self.assertEqual(rs["provider_used"], "serper")
            self.assertTrue(rs["meta"]["market_applied"])
            self.assertEqual(captured[-1][1]["X-API-KEY"], "serp-123")
            self.assertEqual(captured[-1][2]["gl"], "gb")
            self.assertEqual(captured[-1][2]["tbs"], "qdr:w")

            # 2. LangSearch with daily_utc tracking
            gw_l = wg.WebGateway(state_dir=sdir, creds={"LANGSEARCH_API_KEY": "ls-123"}, http_fn=mock_http, now_fn=clock.now)
            rl = gw_l.web_search("sqlite wal", intent="general", recency="month")
            self.assertTrue(rl["ok"])
            self.assertEqual(rl["provider_used"], "langsearch")
            self.assertEqual(captured[-1][2]["freshness"], "oneMonth")
            self.assertEqual(gw_l.web_quota_status()["budgets"]["langsearch"]["reset_policy"], "daily_utc")
            self.assertEqual(gw_l.web_quota_status()["budgets"]["langsearch"]["used"], 1.0)

            # 3. Bocha for zh_supply
            gw_b = wg.WebGateway(state_dir=sdir, creds={"BOCHA_API_KEY": "bocha-123"}, http_fn=mock_http, now_fn=clock.now)
            rb = gw_b.web_search("site:1688.com 卡套 挂绳 工厂", intent="zh_supply")
            self.assertTrue(rb["ok"])
            self.assertEqual(rb["provider_used"], "bocha")

            # 4. Zero-code user-added channel via ~/.web-gateway/channels.yaml + .env
            (sdir / "channels.yaml").write_text(
                """
channels:
  my_custom_wool:
    family: my_custom_wool
    kind: search
    adapter: generic_http_search
    status: active
    cost_pool: pool_b_recurring_free
    auth_env: MY_CUSTOM_WOOL_KEY
    quota:
      reset_policy: daily_utc
      allowance: 500
      cost_per_call: 1.0
    capabilities:
      supports_dork: true
      categories: [general]
    http:
      method: POST
      url: "https://custom-wool.example/search"
      auth:
        type: header_bearer
      body:
        q: "{{query}}"
      response:
        items_path: "hits"
        title: "t"
        url: "u"
        snippet: "s"
""",
                encoding="utf-8",
            )
            (sdir / ".env").write_text("MY_CUSTOM_WOOL_KEY=wool-secret-999\n", encoding="utf-8")
            gw_c = wg.WebGateway(state_dir=sdir, http_fn=mock_http, now_fn=clock.now, include_home=False, env={})
            rc = gw_c.web_search("zero code wool test", intent="general", bypass_cache=True)
            self.assertTrue(rc["ok"])
            self.assertEqual(rc["provider_used"], "my_custom_wool")

    def test_onetime_grant_drains_permanently_and_retire_persists(self) -> None:
        clock = Clock(dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.timezone.utc))
        serper_calls = 0

        def mock_http(url, **kwargs):
            nonlocal serper_calls
            if "google.serper.dev/search" in url:
                serper_calls += 1
                return {"ok": False, "status": 402, "headers": {}, "body": "out of credits", "error": "HTTPError 402: out of credits"}
            if "api.tavily.com/search" in url:
                return {"ok": True, "status": 200, "headers": {}, "body": json.dumps({"results": [{"title": "OK", "url": "https://ok.example"}]})}
            return {"ok": False, "status": 500, "headers": {}, "error": "unexpected"}

        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            gw = wg.WebGateway(state_dir=sdir, creds={"SERPER_API_KEY": "s-1", "TAVILY_API_KEY": "t-1"}, http_fn=mock_http, now_fn=clock.now)
            r1 = gw.web_search("test 1", intent="google_serp", bypass_cache=True)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["provider_used"], "tavily")
            self.assertEqual(serper_calls, 1)

            # Advance 2 months -> one_time grant MUST stay drained (never resurrects!)
            clock.advance(days=60)
            r2 = gw.web_search("test 2", intent="google_serp", bypass_cache=True)
            self.assertTrue(r2["ok"])
            self.assertEqual(serper_calls, 1)
            self.assertTrue(any(a.get("skipped") == "onetime_drained" and a.get("provider") == "serper" for a in r2["attempts"]))

            # Retire tavily persistently via registry
            gw.registry.set_status("tavily", "retired")
            reloaded = wg.ChannelRegistry.load(state_dir=sdir)
            self.assertEqual(reloaded.get("tavily").status, "retired")

    def test_limit_decoupled_cache_negative_cache_fast_profile_and_jina_key(self) -> None:
        search_calls = 0
        fetch_calls = 0
        jina_auth_seen = ""

        def mock_http(url, **kwargs):
            nonlocal search_calls, fetch_calls, jina_auth_seen
            if "api.keenable.ai/v1/search" in url:
                search_calls += 1
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {},
                    "body": json.dumps({"results": [{"title": f"Hit {i}", "url": f"https://hit{i}.example"} for i in range(10)]}),
                }
            if "dead-host.invalid" in url:
                fetch_calls += 1
                return {"ok": False, "status": 0, "headers": {}, "body": "", "error": "URLError(gaierror(11001, 'getaddrinfo failed'))"}
            if "r.jina.ai/" in url:
                jina_auth_seen = (kwargs.get("headers") or {}).get("Authorization", "")
                return {"ok": True, "status": 200, "headers": {}, "body": "# Jina Clean\n" + ("Detailed real content. " * 12)}
            return {"ok": False, "status": 403, "headers": {}, "body": "", "error": "HTTPError 403"}

        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(
                state_dir=Path(tmp),
                creds={"KEENABLE_API_KEY": "k-1", "JINA_API_KEY": "jina_free_token_123"},
                http_fn=mock_http,
            )
            # Limit-decoupled search cache hit + whitespace canonicalization
            r1 = gw.web_search("laser   parts  uk", limit=10)
            r2 = gw.web_search("laser parts uk", limit=4)
            self.assertEqual(search_calls, 1)
            self.assertTrue(r2["cache_hit"])
            self.assertEqual(len(r2["items"]), 4)

            # Negative cache on dead DNS host
            f1 = gw.web_fetch("https://dead-host.invalid/contact")
            self.assertFalse(f1["ok"])
            self.assertTrue(f1["dead_site"])
            self.assertEqual(fetch_calls, 1)

            f2 = gw.web_fetch("https://dead-host.invalid/about")
            self.assertFalse(f2["ok"])
            self.assertTrue(f2["cache_hit"])
            self.assertEqual(f2["provider_used"], "negative_cache")
            self.assertEqual(fetch_calls, 1)  # Zero extra network hit!

            # Batch fetch + Jina optional API key header
            fb = gw.web_fetch(urls=["https://site-a.example/", "https://site-b.example/"], profile="fast")
            self.assertTrue(fb["ok"])
            self.assertTrue(fb["batch"])
            self.assertEqual(fb["succeeded"], 2)
            self.assertEqual(jina_auth_seen, "Bearer jina_free_token_123")

    def test_unknown_intent_warning_state_dir_isolation_and_corrupt_search_purge(self) -> None:
        # get_state_dir MUST ignore SOHO_STATE_DIR so repo .soho-state never creates duplicate DBs
        with patch.dict(os.environ, {"SOHO_STATE_DIR": r"C:\repo\.soho-state", "WEB_GATEWAY_HOME": ""}, clear=False):
            resolved = wg.get_state_dir(home_dir=Path(r"C:\Users\demo"))
            self.assertEqual(resolved, Path(r"C:\Users\demo\.web-gateway"))

        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(
                state_dir=Path(tmp),
                creds={"KEENABLE_API_KEY": "k-1"},
                http_fn=lambda u, **kw: {"ok": True, "status": 200, "headers": {}, "body": json.dumps({"results": [{"title": "OK", "url": "https://ok.example"}]})},
            )
            res = gw.web_search("test query", intent="discover")
            self.assertTrue(res["ok"])
            self.assertIn("unknown_intent:discover->general", res["warnings"])

            # Inject poisoned SearXNG cache row with http:///url?opi= and verify corrupt purge cleans it
            gw.storage.cache_put(
                "bad_sx",
                "search",
                "site:linkedin.com/posts solar",
                "searxng",
                {"query": "site:linkedin.com/posts solar", "items": [{"title": "Bad", "url": "http:///url?opi=899"}]},
                ttl_days=7,
            )
            purged = gw.storage.purge_cache(mode="corrupt", vacuum=True)
            self.assertEqual(purged["deleted"], 1)
            self.assertIsNone(gw.storage.cache_get("bad_sx"))

    def test_concurrent_mcp_server_and_thin_client_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(
                state_dir=Path(tmp),
                creds={"KEENABLE_API_KEY": "k-1"},
                http_fn=lambda u, **kw: {"ok": True, "status": 200, "headers": {}, "body": json.dumps({"results": [{"title": "MCP Hit", "url": "https://mcp.example"}]})},
            )
            # Test concurrent run_mcp_stdio over mocked stdin/stdout
            reqs = [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "gw_search", "arguments": {"query": "q1", "profile": "fast"}}}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "gw_quota_status", "arguments": {}}}),
            ]
            fake_in = io.StringIO("\n".join(reqs) + "\n")
            fake_out = io.StringIO()
            with patch.object(sys, "stdin", fake_in), patch.object(sys, "stdout", fake_out):
                rc = wg.run_mcp_stdio(gw, max_workers=4)
            self.assertEqual(rc, 0)
            lines = [json.loads(ln) for ln in fake_out.getvalue().splitlines() if ln.strip()]
            by_id = {m["id"]: m for m in lines}
            self.assertEqual(by_id[1]["result"]["serverInfo"]["version"], wg.get_package_version())
            p2 = json.loads(by_id[2]["result"]["content"][0]["text"])
            self.assertTrue(p2["ok"])
            self.assertEqual(p2["provider_used"], "keenable")

            # Test Thin Client via injected rpc_fn (CI-safe offline contract)
            def fake_rpc(tool_name: str, args: dict) -> dict:
                resp = wg.handle_mcp_request(gw, {"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": tool_name, "arguments": args}})
                return json.loads(resp["result"]["content"][0]["text"])

            client = wg.WebGatewayClient(rpc_fn=fake_rpc)
            c_res = client.web_search("q1", profile="fast")
            self.assertTrue(c_res["ok"])
            self.assertTrue(c_res["cache_hit"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

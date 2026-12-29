"""Unit tests for routing priorities, transport/SSRF guards, recency passthrough, and DeepSeek research detail."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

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
        self.current = start or dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.timezone.utc)

    def now(self) -> dt.datetime:
        return self.current

    def advance(self, **kwargs) -> None:
        self.current = self.current + dt.timedelta(**kwargs)


def make_gw(tmp_dir: str, *, http_fn=None, tcp_probe_fn=None, now_fn=None, creds=None, caller_host: str = "test-host") -> wg.WebGateway:
    return wg.WebGateway(
        state_dir=Path(tmp_dir),
        config=wg.load_routing_config(),
        creds=dict(TEST_CREDS if creds is None else creds),
        http_fn=http_fn,
        tcp_probe_fn=tcp_probe_fn or (lambda h, p, t: (False, 5.0, "offline")),
        now_fn=now_fn,
        caller_host=caller_host,
    )


class CoreRoutingAndTransportTests(unittest.TestCase):
    def test_routing_defaults_protect_exa_and_include_firecrawl_v2(self) -> None:
        cfg = wg.load_routing_config()
        self.assertEqual(cfg["search_routes"]["general"][:3], ["keenable", "langsearch", "tavily"])
        self.assertNotIn("searxng", cfg["search_routes"]["general"])
        self.assertIn("keenable_fetch", cfg["fetch_routes"]["auto"])
        self.assertNotIn("deepseek_fetch", cfg["fetch_routes"]["auto"])
        self.assertNotIn("exa", cfg["search_routes"]["general"])
        self.assertNotIn("exa", cfg["search_routes"]["google_serp"])
        self.assertEqual(cfg["search_routes"]["lookalike"][0], "exa_similar")
        self.assertEqual(cfg["search_routes"]["zh_supply"][0], "deepseek")
        self.assertEqual(cfg["search_routes"]["it_docs"][0], "keenable")
        self.assertEqual(cfg["search_routes"]["news"][0], "keenable")

    def test_transport_and_ssrf_allow_tun_fakeip_block_private(self) -> None:
        _, m_local = wg.resolve_transport("http://127.0.0.1:8888/search", env={"HTTPS_PROXY": "http://127.0.0.1:9999"}, allow_local=True)
        self.assertEqual(m_local, "local_direct")
        _, m_env = wg.resolve_transport("https://api.tavily.com/search", env={"HTTPS_PROXY": "http://127.0.0.1:8118"})
        self.assertEqual(m_env, "env_proxy")
        _, m_reg = wg.resolve_transport("https://api.tavily.com/search", env={}, registry_proxies_fn=lambda: {"https": "http://127.0.0.1:9000"})
        self.assertEqual(m_reg, "wininet_system_proxy")
        _, m_tun = wg.resolve_transport("https://api.tavily.com/search", env={}, registry_proxies_fn=lambda: {})
        self.assertEqual(m_tun, "tun_ipv4_first")

        # SSRF checks
        self.assertTrue(wg.is_disallowed_target_url("http://127.0.0.1:8080/admin")[0])
        self.assertTrue(wg.is_disallowed_target_url("http://169.254.169.254/latest/meta-data/")[0])
        self.assertTrue(wg.is_disallowed_target_url("http://192.168.1.1/")[0])
        self.assertTrue(wg.is_disallowed_target_url("http://localhost/secret")[0])
        self.assertTrue(wg.is_disallowed_target_url("file:///etc/passwd")[0])
        # Local explicit allow works (for SearXNG)
        self.assertFalse(wg.is_disallowed_target_url("http://127.0.0.1:8888/search", allow_local=True)[0])
        # RFC 2544 TUN Fake-IP (198.18.0.0/15) must NOT be blocked
        self.assertFalse(wg.is_disallowed_target_url("https://198.18.0.42/test")[0])
        self.assertFalse(wg.is_disallowed_target_url("https://example.com/docs")[0])

    def test_recency_and_research_detail_passthrough(self) -> None:
        captured: list[tuple[str, dict]] = []
        clock = Clock(dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.timezone.utc))
        long_summary = "DeepSeek detailed authoritative compliance summary. " * 25  # > 1000 chars

        def mock_http(url, **kwargs):
            captured.append((url, kwargs.get("json_body") or {}))
            if "api.deepseek.com/v1/tools/search" in url:
                return {
                    "ok": True,
                    "status": 200,
                    "body": json.dumps(
                        {
                            "results": [
                                {
                                    "title": "Official Policy 2026",
                                    "url": "https://gov.cn/policy",
                                    "summary": long_summary,
                                    "date": "2026-12-10",
                                    "site_name": "Gov Portal",
                                    "authority": 0.95,
                                    "rerank_score": 0.92,
                                    "content": "Full primary body text here.",
                                }
                            ]
                        }
                    ),
                    "headers": {},
                }
            if "api.tavily.com/search" in url:
                return {
                    "ok": True,
                    "status": 200,
                    "body": json.dumps({"results": [{"title": "News Hit", "url": "https://news.example/1", "content": "Recent news", "published_date": "2026-12-14"}]}),
                    "headers": {},
                }
            return {"ok": False, "status": 500, "error": "unexpected", "headers": {}}

        with tempfile.TemporaryDirectory() as tmp:
            gw = make_gw(tmp, http_fn=mock_http, now_fn=clock.now)
            r_ds = gw.web_search(
                "出口包装合规 2026",
                intent="zh_supply",
                recency="week",
                detail="research",
                need_content=True,
                ori_question="2026年出口包装最新合规要求是什么",
            )
            self.assertTrue(r_ds["ok"])
            self.assertEqual(r_ds["provider_used"], "deepseek")
            item = r_ds["items"][0]
            self.assertGreater(len(item["snippet"]), 800)
            self.assertEqual(item["date"], "2026-12-10")
            self.assertEqual(item["site_name"], "Gov Portal")
            self.assertEqual(item["authority"], 0.95)
            self.assertIn("Full primary body text", item["content"])
            ds_body = captured[0][1]
            self.assertIn("after:2026-12-08", ds_body["query"])
            self.assertTrue(ds_body["need_content"])
            self.assertEqual(ds_body["ori_question"], "2026年出口包装最新合规要求是什么")

            r_news = gw.web_search("AI agent news", intent="news", recency="week")
            self.assertTrue(r_news["ok"])
            self.assertEqual(r_news["provider_used"], "tavily")
            tav_body = captured[1][1]
            self.assertEqual(tav_body["topic"], "news")
            self.assertEqual(tav_body["time_range"], "week")
            self.assertEqual(tav_body["days"], 7)

    def test_searxng_thin_results_escalate_without_tripping_breaker(self) -> None:
        def mock_http(url, **kwargs):
            if "127.0.0.1:8888/search" in url:
                return {"ok": True, "status": 200, "body": json.dumps({"results": [{"title": "Only One", "url": "https://one.example"}]}), "headers": {}}
            if "api.tavily.com/search" in url:
                return {"ok": True, "status": 200, "body": json.dumps({"results": [{"title": "Tavily Good", "url": "https://good.example"}]}), "headers": {}}
            return {"ok": False, "status": 500, "error": "unexpected", "headers": {}}

        with tempfile.TemporaryDirectory() as tmp:
            cfg = wg.load_routing_config()
            cfg["search_routes"]["general"] = ["searxng", "tavily"]
            reg = wg.ChannelRegistry.load(overrides={"searxng": {"status": "active"}})
            gw = wg.WebGateway(
                state_dir=Path(tmp),
                config=cfg,
                registry=reg,
                creds=dict(TEST_CREDS),
                http_fn=mock_http,
                tcp_probe_fn=lambda h, p, t: (True, 1.0, ""),
                caller_host="test-host",
            )
            res = gw.web_search("python packaging pep 723", intent="general")
            self.assertTrue(res["ok"])
            self.assertEqual(res["provider_used"], "tavily")
            self.assertTrue(any(a.get("skipped") == "searxng_thin_results" for a in res["attempts"]))
            q = gw.web_quota_status()
            self.assertFalse((q["breakers"].get("searxng") or {}).get("active", False))

    def test_v041_batch_queries_round_robin_merge_security_notice_and_gbk_charset(self) -> None:
        # 1. GBK / GB2312 charset decoding (Chinese gov/supply pages)
        gbk_html = '<html><head><meta charset="gb2312"><title>海关出口规范</title></head><body><p>中国食品接触包装出口合规说明</p></body></html>'.encode("gb18030")
        decoded_hdr, cs_hdr = wg.decode_response_bytes(gbk_html, "text/html; charset=gbk")
        self.assertEqual(cs_hdr, "gb18030")
        self.assertIn("海关出口规范", decoded_hdr)
        self.assertFalse(wg.is_garbled_text(decoded_hdr))

        decoded_meta, cs_meta = wg.decode_response_bytes(gbk_html, "text/html")
        self.assertEqual(cs_meta, "gb18030")
        self.assertIn("中国食品接触包装出口合规说明", decoded_meta)

        # 2. Deep HTML nesting guard (no stall or crash at >512 unclosed tags)
        deep_html = "<div>" * 700 + "<p>Hidden deep text</p>" + "</div>" * 700
        _, md_deep = wg.normalize_html_to_markdown(deep_html)
        self.assertIsInstance(md_deep, str)

        # 3. Multi-query concurrent round-robin deduplicated merge + security_notice
        def mock_http(url, **kwargs):
            q = (kwargs.get("json_body") or {}).get("query", "")
            if "alpha" in q:
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {},
                    "body": json.dumps(
                        {
                            "results": [
                                {"title": "A1", "url": "https://a1.example"},
                                {"title": "Shared", "url": "https://shared.example"},
                                {"title": "A3", "url": "https://a3.example"},
                            ]
                        }
                    ),
                }
            return {
                "ok": True,
                "status": 200,
                "headers": {},
                "body": json.dumps(
                    {
                        "results": [
                            {"title": "B1", "url": "https://b1.example"},
                            {"title": "Shared Dup", "url": "https://shared.example/"},
                            {"title": "B3", "url": "https://b3.example"},
                        ]
                    }
                ),
            }

        with tempfile.TemporaryDirectory() as tmp:
            gw = make_gw(tmp, http_fn=mock_http)
            res = gw.web_search(queries=["alpha query", "beta query", "alpha query"], intent="general", limit=4)
            self.assertTrue(res["ok"])
            self.assertEqual(res["security_notice"], wg.UNTRUSTED_WEB_NOTICE)
            self.assertEqual(len(res["queries"]), 2)
            urls = [it["url"] for it in res["items"]]
            # Round-robin: A1, B1, Shared (deduped), A3
            self.assertEqual(urls, ["https://a1.example", "https://b1.example", "https://shared.example", "https://a3.example"])

    def test_keenable_search_fetch_budget_and_402_exhaustion(self) -> None:
        captured: list[tuple[str, dict]] = []
        clock = Clock(dt.datetime(2026, 12, 23, 12, 0, 0, tzinfo=dt.timezone.utc))

        def mock_http(url, **kwargs):
            captured.append((url, kwargs.get("json_body") or {}))
            if "api.keenable.ai/v1/search" in url:
                q = (kwargs.get("json_body") or {}).get("query", "")
                if "exhaust" in q:
                    return {"ok": False, "status": 402, "headers": {}, "body": "insufficient_credits", "error": "HTTPError 402: insufficient_credits"}
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {},
                    "body": json.dumps(
                        {
                            "results": [
                                {
                                    "title": "UK Laser Parts",
                                    "url": "https://laserparts.co.uk/",
                                    "snippet": "Industrial fiber laser nozzles and ceramic rings in stock.",
                                    "published_at": "2026-12-20T00:00:00Z",
                                }
                            ],
                            "usage": {"credits": 1, "paid": False},
                        }
                    ),
                }
            if "api.keenable.ai/v1/fetch" in url:
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {},
                    "body": json.dumps(
                        {
                            "status": "ok",
                            "results": [
                                {
                                    "url": "https://protected.example/",
                                    "title": "Protected Supplier",
                                    "content": "# Protected Supplier\n" + ("Detailed industrial product catalog text. " * 10),
                                    "status": "ok",
                                    "usage": {"credits": 1, "paid": False},
                                }
                            ],
                        }
                    ),
                }
            if "api.tavily.com/search" in url:
                return {"ok": True, "status": 200, "headers": {}, "body": json.dumps({"results": [{"title": "Tavily Fallback", "url": "https://tav.example"}]})}
            return {"ok": False, "status": 403, "headers": {}, "body": "", "error": "HTTPError 403"}

        creds_with_keen = dict(TEST_CREDS, KEENABLE_API_KEY="keen_test_key_000001")
        with tempfile.TemporaryDirectory() as tmp:
            gw = make_gw(tmp, http_fn=mock_http, now_fn=clock.now, creds=creds_with_keen)
            r_s = gw.web_search("fiber laser nozzles UK", intent="general", recency="week")
            self.assertTrue(r_s["ok"])
            self.assertEqual(r_s["provider_used"], "keenable")
            self.assertEqual(captured[0][1]["published_after"], "2026-12-16")
            self.assertTrue(captured[0][1]["disable_cards"])

            r_f = gw.web_fetch("https://protected.example/", mode="auto")
            self.assertTrue(r_f["ok"])
            self.assertEqual(r_f["provider_used"], "keenable_fetch")

            q = gw.web_quota_status()
            self.assertEqual(q["budgets"]["keenable"]["used"], 2.0)
            self.assertEqual(q["budgets"]["keenable"]["remaining"], 99998.0)
            self.assertIn("Keenable `2/100000`", q["summary_line"])

            # 402 exhausts keenable family (both search + fetch) and falls back cleanly to tavily
            r_ex = gw.web_search("exhaust test", intent="general", bypass_cache=True)
            self.assertTrue(r_ex["ok"])
            self.assertEqual(r_ex["provider_used"], "tavily")
            self.assertTrue((gw.web_quota_status()["breakers"].get("keenable") or {}).get("exhausted"))
            self.assertTrue((gw.web_quota_status()["breakers"].get("keenable_fetch") or {}).get("exhausted"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

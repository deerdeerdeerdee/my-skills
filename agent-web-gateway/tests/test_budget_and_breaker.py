"""Unit tests for unified provider budgets, 432 cycle-exhaustion isolation, target-error non-breaking, BrightData self-heal, and Firecrawl v2."""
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


class BudgetAndBreakerTests(unittest.TestCase):
    def test_tavily_432_exhausts_until_next_month_and_falls_back_to_firecrawl_v2_search(self) -> None:
        clock = Clock(dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.timezone.utc))
        tav_calls = 0
        fc_calls = 0

        def mock_http(url, **kwargs):
            nonlocal tav_calls, fc_calls
            if "api.tavily.com/search" in url:
                tav_calls += 1
                if clock.now().month == 12:
                    return {"ok": False, "status": 432, "body": "exceeded your plan limit", "error": "HTTPError 432: exceeded your plan limit", "headers": {}}
                return {"ok": True, "status": 200, "body": json.dumps({"results": [{"title": "Jan Tavily", "url": "https://jan.example"}]}), "headers": {}}
            if "api.firecrawl.dev/v2/search" in url:
                fc_calls += 1
                self.assertEqual(kwargs.get("json_body", {}).get("tbs"), "qdr:m")
                return {
                    "ok": True,
                    "status": 200,
                    "body": json.dumps({"success": True, "data": {"web": [{"title": "FC v2 Hit", "url": "https://fc.example", "description": "Clean snippet"}]}}),
                    "headers": {},
                }
            return {"ok": False, "status": 500, "error": "unexpected", "headers": {}}

        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(
                state_dir=Path(tmp),
                config=wg.load_routing_config(),
                creds=TEST_CREDS,
                http_fn=mock_http,
                tcp_probe_fn=lambda h, p, t: (False, 5.0, "offline"),
                now_fn=clock.now,
                caller_host="agy",
            )
            r1 = gw.web_search("v2 search test", intent="general", recency="month", bypass_cache=True)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["provider_used"], "firecrawl_search")
            self.assertEqual(r1["cost_estimate"]["credits"], 2.0)
            self.assertEqual(tav_calls, 1)
            self.assertEqual(fc_calls, 1)

            # Advancing 15 minutes does NOT retry Tavily (exhausted until 2027-01-01T00:00:00Z!)
            clock.advance(minutes=15)
            r2 = gw.web_search("v2 search test 2", intent="general", recency="month", bypass_cache=True)
            self.assertTrue(r2["ok"])
            self.assertEqual(tav_calls, 1)
            self.assertTrue(any(a.get("skipped") == "quota_exhausted_until_reset" and a.get("provider") == "tavily" for a in r2["attempts"]))

            # Advancing to next UTC month automatically recovers Tavily
            clock.current = dt.datetime(2027, 1, 1, 0, 5, 0, tzinfo=dt.timezone.utc)
            r3 = gw.web_search("january query", intent="general", bypass_cache=True)
            self.assertTrue(r3["ok"])
            self.assertEqual(r3["provider_used"], "tavily")
            self.assertEqual(tav_calls, 2)

    def test_target_404_and_quality_rejection_never_trip_upstream_breakers(self) -> None:
        def mock_http(url, **kwargs):
            if "api.deepseek.com/v1/tools/fetch" in url:
                return {"ok": False, "status": 404, "body": "not found", "error": "HTTPError 404", "headers": {}}
            if "r.jina.ai" in url:
                return {"ok": True, "status": 200, "body": "Just a moment... Enable JavaScript and cookies to continue.", "headers": {}}
            return {"ok": False, "status": 403, "body": "blocked", "error": "HTTPError 403", "headers": {}}

        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(state_dir=Path(tmp), config=wg.load_routing_config(), creds={"DEEPSEEK_API_KEY": "sk-test"}, http_fn=mock_http)
            for idx in range(5):
                res = gw.web_fetch(f"https://hard-{idx}.example/", mode="auto")
                self.assertFalse(res["ok"])
                self.assertTrue(res["needs_browser"])
            q = gw.web_quota_status()
            self.assertFalse((q["breakers"].get("deepseek_fetch") or {}).get("active", False))
            self.assertFalse((q["breakers"].get("jina_l2") or {}).get("active", False))

    def test_brightdata_expired_session_self_heals_on_retry(self) -> None:
        bd_calls = 0

        def mock_http(url, **kwargs):
            nonlocal bd_calls
            if "mcp.brightdata.com" in url:
                body = kwargs.get("json_body") or {}
                if body.get("method") == "initialize":
                    return {"ok": True, "status": 200, "headers": {"mcp-session-id": f"sess-{bd_calls}"}, "body": "{}"}
                bd_calls += 1
                if bd_calls == 1:
                    return {"ok": False, "status": 404, "headers": {}, "body": "session expired", "error": "HTTPError 404: session expired"}
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {},
                    "body": json.dumps({"result": {"isError": False, "content": [{"text": "# Healed Page\n" + ("Clean extracted content. " * 10)}]}}),
                }
            return {"ok": False, "status": 403, "headers": {}, "body": "", "error": "HTTPError 403"}

        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(state_dir=Path(tmp), config=wg.load_routing_config(), creds={"BRIGHTDATA_API_TOKEN": "bd-tok-123"}, http_fn=mock_http)
            gw._bd_client.session_id = "stale-session"
            res = gw.web_fetch("https://cf-protected.example/", mode="contacts")
            self.assertTrue(res["ok"])
            self.assertEqual(res["provider_used"], "brightdata_fetch")
            self.assertEqual(bd_calls, 2)

    def test_firecrawl_v2_branding_map_and_reserve_floor_and_quota_override(self) -> None:
        def mock_http(url, **kwargs):
            if "api.firecrawl.dev/v2/scrape" in url:
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {},
                    "body": json.dumps(
                        {
                            "success": True,
                            "data": {
                                "branding": {"colors": {"primary": "#0F172A"}},
                                "markdown": "# Brand Kit\n" + ("Details. " * 25),
                                "metadata": {"title": "Brand Site"},
                            },
                        }
                    ),
                }
            if "api.firecrawl.dev/v2/map" in url:
                return {"ok": True, "status": 200, "headers": {}, "body": json.dumps({"success": True, "links": [{"url": "https://spa.example/pricing"}]})}
            return {"ok": False, "status": 403, "headers": {}, "body": "", "error": "HTTPError 403"}

        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(state_dir=Path(tmp), config=wg.load_routing_config(), creds=TEST_CREDS, http_fn=mock_http, caller_host="codex")
            r_brand = gw.web_fetch("https://brand.example/", mode="branding")
            self.assertTrue(r_brand["ok"])
            self.assertEqual(r_brand["branding"]["colors"]["primary"], "#0F172A")

            r_map = gw.web_map("https://spa.example/", use_firecrawl=True)
            self.assertTrue(r_map["ok"])
            self.assertEqual(r_map["urls"], ["https://spa.example/pricing"])
            self.assertEqual(gw.web_quota_status()["firecrawl_remaining"], 998.0)

            # Calibrate remaining to 200 via override -> hits reserve floor cleanly
            gw.storage.set_quota_override("firecrawl", 200.0)
            r_blk = gw.web_map("https://spa2.example/", use_firecrawl=True)
            self.assertFalse(r_blk["ok"])
            self.assertEqual(r_blk["attempts"][0]["blocked"], "firecrawl_reserve_floor")

            # Verify per-host attribution
            self.assertEqual(gw.web_quota_status()["hosts"]["codex"]["calls_ok"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)

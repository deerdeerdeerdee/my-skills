"""Unit tests for HTML-to-Markdown normalization, Shopify/B2B contact extraction, SPA/CF guards, and dead-site TUN short-circuit."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import web_gateway as wg  # noqa: E402


class HtmlExtractorsTests(unittest.TestCase):
    def test_shopify_strips_noise_and_extracts_contacts(self) -> None:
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
            gw = wg.WebGateway(state_dir=Path(tmp), config=wg.load_routing_config(), creds={}, http_fn=lambda u, **kw: {"ok": True, "status": 200, "body": shopify_html, "headers": {}})
            res = gw.web_fetch("https://sweetbox.co.uk/", mode="auto")
            self.assertTrue(res["ok"])
            self.assertEqual(res["provider_used"], "python_l1")
            self.assertNotIn("Accept all cookies", res["markdown"])
            self.assertEqual(res["contacts"]["cms"], "shopify")
            self.assertEqual(res["contacts"]["emails"], ["wholesale@sweetbox.co.uk"])
            self.assertEqual(res["contacts"]["whatsapp_handles"], ["447700900123"])
            self.assertEqual(res["contacts"]["social"]["instagram"], ["sweetboxuk"])

    def test_spa_shell_rejected_and_cloudflare_directory_fallback(self) -> None:
        spa_html = """<!doctype html><html><head><title>Expo</title></head><body>
        <div id="root"></div><script id="__NEXT_DATA__" type="application/json">{}</script></body></html>"""
        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(
                state_dir=Path(tmp),
                config=wg.load_routing_config(),
                creds={},
                http_fn=lambda u, **kw: (
                    {"ok": True, "status": 200, "body": spa_html, "headers": {}}
                    if "exhibitors.example" in u and "jina" not in u
                    else {"ok": False, "status": 404, "body": "", "error": "empty", "headers": {}}
                ),
            )
            res = gw.web_fetch("https://exhibitors.example.com/", mode="auto")
            self.assertFalse(res["ok"])
            self.assertTrue(res["needs_browser"])
            self.assertIn("is_spa_shell", res["quality_flags"])
            self.assertEqual(gw.web_quota_status()["cache_entries"], 0)

        jina_dir_md = (
            "# UK Bakery Exhibitors 2026\n\n"
            + ("Browse certified independent food packaging suppliers and box makers. " * 4)
            + "\n- [North Bake Ltd](https://northbake.co.uk)\n"
            + "- [Website](https://cotswoldbox.co.uk/trade)\n"
            + "- [Instagram](https://instagram.com/ukexpo)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(
                state_dir=Path(tmp),
                config=wg.load_routing_config(),
                creds={},
                http_fn=lambda u, **kw: (
                    {"ok": True, "status": 200, "body": jina_dir_md, "headers": {}}
                    if "r.jina.ai" in u
                    else {"ok": False, "status": 403, "body": "Just a moment...", "error": "HTTPError 403", "headers": {}}
                ),
            )
            res = gw.web_fetch("https://expo-host.co.uk/exhibitors", mode="directory")
            self.assertTrue(res["ok"])
            self.assertEqual(res["provider_used"], "jina_l2")
            self.assertEqual(len(res["items"]), 2)

    def test_dead_site_and_tun_fakeip_short_circuit(self) -> None:
        bd_calls = 0

        def mock_http(url, **kwargs):
            nonlocal bd_calls
            if "brightdata" in url:
                bd_calls += 1
                return {"ok": True, "status": 200, "body": "unexpected", "headers": {}}
            if "r.jina.ai" in url:
                return {"ok": False, "status": 422, "body": "", "error": "HTTPError 422: Domain 'fakeip-dead.invalid' could not be resolved", "headers": {}}
            return {"ok": False, "status": 0, "body": "", "error": "URLError(SSLEOFError('[SSL: UNEXPECTED_EOF_WHILE_READING]'))", "headers": {}}

        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(state_dir=Path(tmp), config=wg.load_routing_config(), creds={"BRIGHTDATA_API_TOKEN": "bd-x"}, http_fn=mock_http)
            for idx in range(4):
                rdns = gw.web_fetch(f"https://fakeip-dead-{idx}.invalid/", mode="contacts")
                self.assertFalse(rdns["ok"])
                self.assertTrue(rdns["dead_site"])
                self.assertFalse(rdns["needs_browser"])
            self.assertEqual(bd_calls, 0)
            q = gw.web_quota_status()
            self.assertFalse((q["breakers"].get("python_l1") or {}).get("active", False))
            self.assertFalse((q["breakers"].get("jina_l2") or {}).get("active", False))


if __name__ == "__main__":
    unittest.main(verbosity=2)

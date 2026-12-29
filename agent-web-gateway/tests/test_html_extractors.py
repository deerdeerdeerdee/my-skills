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

    def test_product_mode_html_extracts_images_jsonld_reviews_and_tables(self) -> None:
        html_doc = """<!doctype html><html><head><title>Solar Robots UAE | Narvec</title>
        <meta property="og:image" content="/_astro/og-hero.webp" />
        <script type="application/ld+json">
        {
          "@context": "https://schema.org",
          "@type": "Product",
          "name": "Row Cleaning Robot R1",
          "sku": "NRV-R1",
          "brand": {"@type": "Brand", "name": "Narvec"},
          "image": ["https://narvec.ae/_astro/so-row.webp"],
          "offers": {"@type": "Offer", "price": "1950", "priceCurrency": "AED", "availability": "https://schema.org/InStock"},
          "aggregateRating": {"@type": "AggregateRating", "ratingValue": "4.8", "reviewCount": "14"},
          "review": [{"@type": "Review", "reviewBody": "Black helical nylon roller cleans desert dust without scratching AR glass."}]
        }
        </script></head><body>
        <header><img src="/images/logo.svg" alt="logo" /></header>
        <main>
          <h1>Robots that fit a solar plant</h1>
          <h2>Row cleaning robot</h2>
          <img src="/_astro/so-row.webp" alt="Row cleaning robot" width="800" height="500" />
          <img src="/images/icon-arrow.png" alt="icon" width="16" height="16" />
          <p>Dry cleaning on a schedule for ground arrays, rooftops and carports across UAE solar plants.</p>
          <table><tr><th>Spec</th><th>Value</th></tr><tr><td>Brush length</td><td>1200 mm</td></tr><tr><td>OD</td><td>170 mm</td></tr></table>
          <a href="mailto:info@narvec.ae">info@narvec.ae</a>
        </main>
        <footer><img src="/images/footer-badge.png" alt="badge" /></footer>
        </body></html>"""
        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(
                state_dir=Path(tmp),
                config=wg.load_routing_config(),
                creds={},
                http_fn=lambda u, **kw: {"ok": True, "status": 200, "body": html_doc, "headers": {}},
            )
            # Default auto mode stays lightweight (no media key)
            res_auto = gw.web_fetch("https://narvec.ae/sites/solar-plants/", mode="auto")
            self.assertTrue(res_auto["ok"])
            self.assertNotIn("media", res_auto)

            # Product mode extracts media, JSON-LD, reviews, and spec tables
            res_prod = gw.web_fetch("https://narvec.ae/sites/solar-plants/", mode="product")
            self.assertTrue(res_prod["ok"])
            self.assertEqual(res_prod["media_coverage"], "html_full")
            self.assertFalse(res_prod["needs_visual_escalation"])
            media_urls = [m["url"] for m in res_prod["media"]]
            self.assertIn("https://narvec.ae/_astro/so-row.webp", media_urls)
            self.assertFalse(any("logo" in u or "icon" in u or "footer-badge" in u for u in media_urls))
            self.assertEqual(len(res_prod["structured_products"]), 1)
            prod = res_prod["structured_products"][0]
            self.assertEqual(prod["sku"], "NRV-R1")
            self.assertEqual(prod["price"], "1950")
            self.assertEqual(prod["availability"], "InStock")
            self.assertEqual(prod["rating_value"], "4.8")
            self.assertTrue(prod["review_excerpts"])
            self.assertEqual(len(res_prod["spec_tables"]), 1)
            self.assertEqual(res_prod["contacts"]["emails"], ["info@narvec.ae"])

            # Cache hit preserves multimodal fields cleanly
            res_cached = gw.web_fetch("https://narvec.ae/sites/solar-plants/", mode="product")
            self.assertTrue(res_cached["cache_hit"])
            self.assertEqual(res_cached["media_coverage"], "html_full")
            self.assertEqual(len(res_cached["structured_products"]), 1)

    def test_product_mode_markdown_jina_and_firecrawl_rawhtml_and_text_only(self) -> None:
        # 1) Jina Markdown fallback sends X-With-Images-Summary and extracts embedded markdown images
        seen_headers: dict[str, str] = {}

        def mock_jina(url, **kwargs):
            if "r.jina.ai" in url:
                seen_headers.update(kwargs.get("headers") or {})
                md = (
                    "# Solar Roller\n\n"
                    + ("High-density UV-stabilized PA612 helical brush roller for dry PV cleaning. " * 4)
                    + "\n![Black helical roller](https://cdn.example.com/black-roller.webp)\n"
                )
                return {"ok": True, "status": 200, "body": md, "headers": {}}
            return {"ok": False, "status": 403, "body": "Just a moment...", "error": "403", "headers": {}}

        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(state_dir=Path(tmp), config=wg.load_routing_config(), creds={}, http_fn=mock_jina)
            r = gw.web_fetch("https://shop.example.com/roller", mode="product")
            self.assertTrue(r["ok"])
            self.assertEqual(r["provider_used"], "jina_l2")
            self.assertEqual(seen_headers.get("X-With-Images-Summary"), "true")
            self.assertEqual(r["media_coverage"], "markdown_embedded")
            self.assertFalse(r["needs_visual_escalation"])
            self.assertEqual(r["media"][0]["url"], "https://cdn.example.com/black-roller.webp")

        # 2) Firecrawl v2 in product mode requests ["markdown", "rawHtml"] and parses HTML images
        fc_formats: list[str] = []

        def mock_fc(url, **kwargs):
            if "api.firecrawl.dev" in url:
                fc_formats.extend((kwargs.get("json_body") or {}).get("formats") or [])
                body = {
                    "data": {
                        "markdown": "# Brush\n\n" + ("Industrial solar cleaning roller brush. " * 6),
                        "rawHtml": '<html><body><main><h1>Brush</h1><img src="https://fc.example.com/p1.jpg" alt="Roller" /></main></body></html>',
                        "metadata": {"title": "Brush"},
                    }
                }
                import json as _json
                return {"ok": True, "status": 200, "body": _json.dumps(body), "headers": {}}
            return {"ok": False, "status": 403, "body": "blocked", "error": "403", "headers": {}}

        with tempfile.TemporaryDirectory() as tmp:
            cfg = wg.load_routing_config()
            cfg["fetch_routes"]["product"] = ["firecrawl_scrape"]
            gw = wg.WebGateway(state_dir=Path(tmp), config=cfg, creds={"FIRECRAWL_API_KEY": "fc-test"}, http_fn=mock_fc)
            r_fc = gw.web_fetch("https://fc.example.com/p1", mode="product")
            self.assertTrue(r_fc["ok"])
            self.assertEqual(fc_formats, ["markdown", "rawHtml"])
            self.assertEqual(r_fc["media_coverage"], "html_full")
            self.assertEqual(r_fc["media"][0]["url"], "https://fc.example.com/p1.jpg")

        # 3) Text-only provider (deepseek_fetch) honestly marks text_only_provider + needs_visual_escalation
        def mock_ds(url, **kwargs):
            import json as _json
            return {"ok": True, "status": 200, "body": _json.dumps({"title": "Item", "content": "Text only description. " * 12}), "headers": {}}

        with tempfile.TemporaryDirectory() as tmp:
            cfg = wg.load_routing_config()
            cfg["fetch_routes"]["product"] = ["deepseek_fetch"]
            gw = wg.WebGateway(state_dir=Path(tmp), config=cfg, creds={"DEEPSEEK_API_KEY": "ds-test"}, http_fn=mock_ds)
            r_ds = gw.web_fetch("https://ds.example.com/item", mode="product")
            self.assertTrue(r_ds["ok"])
            self.assertEqual(r_ds["media_coverage"], "text_only_provider")
            self.assertTrue(r_ds["needs_visual_escalation"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

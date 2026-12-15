"""Unit tests for lightweight PDF extraction, scanned PDF detection, binary blocking, zlib cache compression, and corrupt purge."""
from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import web_gateway as wg  # noqa: E402


def _build_minimal_pdf_bytes(text: str = "") -> bytes:
    """Create a valid 1-page PDF in memory using pure stdlib (no external fonts needed)."""
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream_body = f"BT /F1 12 Tf 50 750 Td ({safe}) Tj ET\n".encode("latin-1") if safe else b""
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream_body)} >>\nstream\n".encode("ascii") + stream_body + b"endstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(out)


class PdfAndStorageTests(unittest.TestCase):
    def test_text_pdf_extracted_and_cached_and_saved_on_request(self) -> None:
        pdf_text = "Official Regulatory Specification Section 4.2 Compliance Requirements for Export Packaging 2026 " * 3
        pdf_bytes = _build_minimal_pdf_bytes(pdf_text)

        def mock_http(url, **kwargs):
            return {
                "ok": True,
                "status": 200,
                "headers": {"content-type": "application/pdf"},
                "content_type": "application/pdf",
                "body": "",
                "raw_bytes": pdf_bytes,
                "is_pdf": True,
                "is_binary": False,
                "truncated_bytes": False,
                "error": "",
            }

        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(state_dir=Path(tmp), config=wg.load_routing_config(), creds={}, http_fn=mock_http)
            res = gw.web_fetch("https://gov.example/report.pdf", save_pdf=True)
            self.assertTrue(res["ok"])
            self.assertEqual(res["content_type"], "application/pdf")
            self.assertIn("Compliance Requirements", res["markdown"])
            self.assertEqual(res["pdf_meta"]["pdf_pages"], 1)
            self.assertFalse(res["pdf_meta"]["is_likely_scanned"])
            saved = Path(res["pdf_meta"]["local_pdf_path"])
            self.assertTrue(saved.is_file())
            self.assertEqual(saved.read_bytes(), pdf_bytes)

            # Second fetch without save_pdf hits compressed SQLite cache
            res2 = gw.web_fetch("https://gov.example/report.pdf")
            self.assertTrue(res2["cache_hit"])
            self.assertEqual(res2["content_type"], "application/pdf")

    def test_scanned_pdf_flags_multimodal_subagent_handoff(self) -> None:
        blank_pdf = _build_minimal_pdf_bytes("")

        def mock_http(url, **kwargs):
            return {
                "ok": True,
                "status": 200,
                "headers": {"content-type": "application/pdf"},
                "content_type": "application/pdf",
                "body": "",
                "raw_bytes": blank_pdf,
                "is_pdf": True,
                "is_binary": False,
                "truncated_bytes": False,
                "error": "",
            }

        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(state_dir=Path(tmp), config=wg.load_routing_config(), creds={}, http_fn=mock_http)
            res = gw.web_fetch("https://gov.example/scanned.pdf", save_pdf=True)
            self.assertTrue(res["ok"])
            self.assertTrue(res["pdf_meta"]["is_likely_scanned"])
            self.assertIn("pdf_likely_scanned", res["quality_flags"])
            self.assertEqual(res["recommended_action"], "delegate_multimodal_subagent_with_save_pdf")

    def test_binary_image_skipped_and_never_cached(self) -> None:
        def mock_http(url, **kwargs):
            return {
                "ok": False,
                "status": 200,
                "headers": {"content-type": "image/png"},
                "content_type": "image/png",
                "body": "",
                "raw_bytes": b"",
                "is_pdf": False,
                "is_binary": True,
                "error": "binary_content_skipped:image/png",
            }

        with tempfile.TemporaryDirectory() as tmp:
            gw = wg.WebGateway(state_dir=Path(tmp), config=wg.load_routing_config(), creds={}, http_fn=mock_http)
            res = gw.web_fetch("https://cdn.example/logo.png")
            self.assertFalse(res["ok"])
            self.assertTrue(res["is_binary"])
            self.assertFalse(res["needs_browser"])
            self.assertEqual(gw.web_quota_status()["cache_entries"], 0)

    def test_zlib_compression_and_corrupt_cache_purge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "web_gateway.db"
            st = wg.GatewayStorage(db_path)

            # Good large entry gets zlib-compressed
            good_payload = {"title": "Clean Doc", "full_markdown": ("# Clean Documentation\nSome text paragraph. " * 100)}
            st.cache_put("good_key", "fetch", "https://good.example/", "python_l1", good_payload, ttl_days=14)
            with st.connect() as conn:
                raw_stored = conn.execute("SELECT payload_json FROM cache_entries WHERE cache_key='good_key'").fetchone()[0]
                self.assertTrue(str(raw_stored).startswith("zlib:"))
            hit = st.cache_get("good_key")
            self.assertIsNotNone(hit)
            self.assertEqual(hit[0]["title"], "Clean Doc")

            # Inject legacy corrupt garbled PDF row directly
            corrupt_json = json.dumps({"title": "", "full_markdown": "%PDF-1.7\n" + ("\ufffd" * 1000)})
            with st.connect(write=True) as conn:
                conn.execute(
                    "INSERT INTO cache_entries VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("bad_pdf_key", "fetch", "https://bad.example/a.pdf", "python_l1", corrupt_json, "2026-12-01T00:00:00Z", "2027-01-01T00:00:00Z"),
                )
            # cache_get refuses garbled entry
            self.assertIsNone(st.cache_get("bad_pdf_key"))

            # purge_cache(mode='corrupt') removes bad row while preserving good row
            purged = st.purge_cache(mode="corrupt", vacuum=True)
            self.assertEqual(purged["deleted"], 1)
            self.assertIsNotNone(st.cache_get("good_key"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

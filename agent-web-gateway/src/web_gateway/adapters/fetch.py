"""Fetch & site-map adapters: Python L1 (HTML + lightweight PDF), Jina L2 (optional key), Keenable, BrightData, DeepSeek, Firecrawl v2."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any, Callable
import urllib.parse

from ..config import MCP_PROTOCOL_VERSION
from ..extractors import (
    detect_quality_flags,
    extract_domain,
    extract_pdf_markdown,
    parse_mcp_body,
    safe_json_loads,
    strip_untrusted_markers,
)


def fetch_python_l1(
    url: str,
    *,
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    save_pdf: bool = False,
    pdf_dir: Path | None = None,
    timeout_override: float | None = None,
) -> dict[str, Any]:
    net_cfg = config.get("network") or {}
    timeout = float(timeout_override or net_cfg.get("default_timeout_seconds", 15.0))
    max_text = int(net_cfg.get("max_text_bytes", 4 * 1024 * 1024))
    max_pdf = int(net_cfg.get("max_pdf_bytes", 10 * 1024 * 1024))
    max_pages = int(net_cfg.get("max_pdf_pages", 40))

    res = http_call(url, method="GET", timeout=timeout, max_bytes=max_text, max_pdf_bytes=max_pdf, allow_pdf=True)
    if res.get("is_binary") and not res.get("is_pdf"):
        return {
            "ok": False,
            "status": int(res.get("status") or 200),
            "raw_html": "",
            "is_markdown": False,
            "is_binary": True,
            "content_type": str(res.get("content_type") or ""),
            "credits": 0.0,
            "rmb": 0.0,
            "error": str(res.get("error") or "binary_content_skipped"),
        }

    if res.get("ok") and res.get("is_pdf"):
        pdf_bytes = res.get("raw_bytes") or b""
        extracted = extract_pdf_markdown(pdf_bytes, max_pages=max_pages)
        local_pdf_path = ""
        if save_pdf and pdf_dir is not None and pdf_bytes:
            pdf_dir.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]
            dst = pdf_dir / f"doc-{digest}.pdf"
            dst.write_bytes(pdf_bytes)
            local_pdf_path = str(dst)
        if not extracted.get("ok"):
            return {
                "ok": False,
                "status": int(res.get("status") or 200),
                "raw_html": "",
                "is_markdown": True,
                "is_pdf": True,
                "content_type": "application/pdf",
                "local_pdf_path": local_pdf_path,
                "credits": 0.0,
                "rmb": 0.0,
                "error": str(extracted.get("error") or "pdf_parse_error"),
            }
        return {
            "ok": True,
            "status": int(res.get("status") or 200),
            "raw_html": extracted["markdown"],
            "title": extracted.get("title") or "",
            "is_markdown": True,
            "is_pdf": True,
            "content_type": "application/pdf",
            "pdf_meta": {
                "pdf_pages": extracted["pdf_pages"],
                "extracted_pages": extracted["extracted_pages"],
                "chars_per_page": extracted["chars_per_page"],
                "is_likely_scanned": extracted["is_likely_scanned"],
                "truncated_bytes": bool(res.get("truncated_bytes")),
                "local_pdf_path": local_pdf_path,
            },
            "credits": 0.0,
            "rmb": 0.0,
            "error": "",
        }

    if not res.get("ok"):
        return {
            "ok": False,
            "status": int(res.get("status") or 0),
            "raw_html": res.get("body", ""),
            "is_markdown": False,
            "credits": 0.0,
            "rmb": 0.0,
            "error": res.get("error", "python_l1 failed"),
        }
    return {
        "ok": True,
        "status": int(res.get("status") or 200),
        "raw_html": res.get("body", ""),
        "is_markdown": False,
        "content_type": str(res.get("content_type") or ""),
        "credits": 0.0,
        "rmb": 0.0,
        "error": "",
    }


def fetch_jina_l2(
    url: str,
    *,
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    creds: dict[str, str] | None = None,
    timeout_override: float | None = None,
    want_media: bool = False,
) -> dict[str, Any]:
    timeout = float(timeout_override or (config.get("network") or {}).get("default_timeout_seconds", 15.0))
    headers: dict[str, str] = {}
    api_key = str((creds or {}).get("JINA_API_KEY") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if want_media:
        headers["X-With-Images-Summary"] = "true"
    res = http_call(f"https://r.jina.ai/{url}", method="GET", headers=headers or None, timeout=timeout)
    if not res.get("ok"):
        return {
            "ok": False,
            "status": int(res.get("status") or 0),
            "raw_html": "",
            "is_markdown": True,
            "credits": 0.0,
            "rmb": 0.0,
            "error": res.get("error", "jina failed"),
        }
    return {
        "ok": True,
        "status": int(res.get("status") or 200),
        "raw_html": res.get("body", ""),
        "is_markdown": True,
        "credits": 0.0,
        "rmb": 0.0,
        "error": "",
    }


def fetch_keenable(
    url: str,
    *,
    creds: dict[str, str],
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    force_refresh: bool = False,
    timeout_override: float | None = None,
) -> dict[str, Any]:
    key = creds.get("KEENABLE_API_KEY", "").strip()
    if not key:
        return {"ok": False, "skipped": "missing_key", "status": 0, "raw_html": "", "is_markdown": True, "error": "KEENABLE_API_KEY missing"}
    timeout = float(timeout_override or (config.get("network") or {}).get("fetch_l4_timeout_seconds", 20.0))
    payload: dict[str, Any] = {
        "urls": [url],
        "content": {"max_chars": 50000},
    }
    if force_refresh:
        payload["retrieval"] = {"max_age_hours": 0}
    res = http_call(
        "https://api.keenable.ai/v1/fetch",
        method="POST",
        headers={"X-API-Key": key},
        json_body=payload,
        timeout=timeout,
        follow_redirects=False,
    )
    if not res.get("ok"):
        return {
            "ok": False,
            "status": int(res.get("status") or 0),
            "raw_html": "",
            "is_markdown": True,
            "credits": 0.0,
            "rmb": 0.0,
            "error": res.get("error", "keenable fetch error"),
        }
    data, jerr = safe_json_loads(res.get("body", ""), "keenable_fetch")
    if data is None:
        return {"ok": False, "status": int(res.get("status") or 0), "raw_html": "", "is_markdown": True, "credits": 0.0, "rmb": 0.0, "error": jerr}
    results = data.get("results") or []
    page = results[0] if results and isinstance(results[0], dict) else {}
    if not page:
        return {"ok": False, "status": 200, "raw_html": "", "is_markdown": True, "credits": 0.0, "rmb": 0.0, "error": "empty content"}
    err_obj = page.get("error")
    if page.get("status") != "ok" or isinstance(err_obj, dict):
        err_code = str((err_obj or {}).get("code") or page.get("status") or "fetch_failed") if isinstance(err_obj, dict) else str(err_obj or "fetch_failed")
        err_msg = str((err_obj or {}).get("message") or err_code) if isinstance(err_obj, dict) else str(err_obj)
        err_status = int((err_obj or {}).get("status") or 0) if isinstance(err_obj, dict) else 0
        if err_status == 0 and err_code in ("invalid_url", "target_blocked", "no_content", "not_stored"):
            err_status = 422 if err_code == "invalid_url" else (403 if err_code == "target_blocked" else 404)
        return {
            "ok": False,
            "status": err_status,
            "raw_html": "",
            "is_markdown": True,
            "credits": 0.0,
            "rmb": 0.0,
            "error": f"{err_code}: {err_msg}",
        }
    content = str(page.get("content") or "")
    usage = page.get("usage") if isinstance(page.get("usage"), dict) else {}
    credits = float(usage.get("credits", 1.0)) if content.strip() else 0.0
    return {
        "ok": bool(content.strip()),
        "status": 200,
        "raw_html": content,
        "title": str(page.get("title") or ""),
        "is_markdown": True,
        "credits": credits,
        "rmb": 0.0,
        "error": "" if content.strip() else "empty content",
    }


class BrightDataSessionClient:
    """Bright Data MCP Rapid Mode client with automatic session expiration self-healing."""

    def __init__(self) -> None:
        self.session_id = ""
        self.req_id = 0

    def _init_session(self, mcp_url: str, timeout: float, http_call: Callable[..., dict[str, Any]]) -> tuple[bool, int, str]:
        self.req_id += 1
        init_res = http_call(
            mcp_url,
            method="POST",
            headers={"Accept": "application/json, text/event-stream"},
            json_body={
                "jsonrpc": "2.0",
                "id": self.req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "agent-web-gateway", "version": "1.0.0"},
                },
            },
            timeout=min(timeout, 15.0),
            follow_redirects=False,
        )
        if not init_res.get("ok"):
            return False, int(init_res.get("status") or 0), str(init_res.get("error") or "brightdata init error")
        self.session_id = str((init_res.get("headers") or {}).get("mcp-session-id") or "")
        return True, 200, ""

    def fetch(
        self,
        url: str,
        *,
        creds: dict[str, str],
        config: dict[str, Any],
        http_call: Callable[..., dict[str, Any]],
        timeout_override: float | None = None,
    ) -> dict[str, Any]:
        token = creds.get("BRIGHTDATA_API_TOKEN", "").strip()
        if not token:
            return {"ok": False, "skipped": "missing_key", "status": 0, "raw_html": "", "is_markdown": True, "error": "BRIGHTDATA_API_TOKEN missing"}
        mcp_url = f"https://mcp.brightdata.com/mcp?token={token}"
        timeout = float(timeout_override or (config.get("network") or {}).get("fetch_l4_timeout_seconds", 30.0))

        for attempt in range(2):
            if not self.session_id:
                ok_init, st_init, err_init = self._init_session(mcp_url, timeout, http_call)
                if not ok_init:
                    return {"ok": False, "status": st_init, "raw_html": "", "is_markdown": True, "error": err_init}

            self.req_id += 1
            call_headers = {"Accept": "application/json, text/event-stream"}
            if self.session_id:
                call_headers["Mcp-Session-Id"] = self.session_id
            call_res = http_call(
                mcp_url,
                method="POST",
                headers=call_headers,
                json_body={
                    "jsonrpc": "2.0",
                    "id": self.req_id,
                    "method": "tools/call",
                    "params": {"name": "web_fetch", "arguments": {"url": url}},
                },
                timeout=timeout,
                follow_redirects=False,
            )
            if not call_res.get("ok"):
                st = int(call_res.get("status") or 0)
                err = str(call_res.get("error") or "brightdata fetch error")
                if attempt == 0 and (st in (400, 404) or "session" in err.lower()):
                    self.session_id = ""
                    continue
                return {"ok": False, "status": st, "raw_html": "", "is_markdown": True, "error": err}

            try:
                msg = parse_mcp_body(call_res.get("body", ""))
            except (ValueError, json.JSONDecodeError) as exc:
                return {"ok": False, "status": int(call_res.get("status") or 200), "raw_html": "", "is_markdown": True, "error": f"brightdata invalid MCP body: {exc}"}
            result = msg.get("result", {})
            is_err = bool(result.get("isError"))
            contents = result.get("content", []) or []
            raw_text = strip_untrusted_markers("\n".join(c.get("text", "") for c in contents if isinstance(c, dict)))
            if is_err:
                if attempt == 0 and "session" in raw_text.lower():
                    self.session_id = ""
                    continue
                return {"ok": False, "status": 200, "raw_html": "", "is_markdown": True, "error": raw_text[:240]}
            title = ""
            md = raw_text
            try:
                parsed_json = json.loads(raw_text)
                md = str(parsed_json.get("markdown") or parsed_json.get("content") or raw_text)
                title = str(parsed_json.get("title") or "")
            except json.JSONDecodeError:
                pass
            return {"ok": True, "status": 200, "raw_html": md, "title": title, "is_markdown": True, "credits": 1.0, "rmb": 0.0, "error": ""}

        return {"ok": False, "status": 0, "raw_html": "", "is_markdown": True, "error": "brightdata session retry exhausted"}


def fetch_deepseek(
    url: str,
    *,
    creds: dict[str, str],
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    timeout_override: float | None = None,
) -> dict[str, Any]:
    key = creds.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        return {"ok": False, "skipped": "missing_key", "status": 0, "raw_html": "", "is_markdown": True, "error": "DEEPSEEK_API_KEY missing"}
    cost = float((config.get("budgets") or {}).get("deepseek_fetch_cost_rmb", 0.005))
    timeout = float(timeout_override or (config.get("network") or {}).get("default_timeout_seconds", 15.0))
    res = http_call(
        "https://api.deepseek.com/v1/tools/fetch",
        method="POST",
        headers={"Authorization": f"Bearer {key}"},
        json_body={"url": url},
        timeout=timeout,
        follow_redirects=False,
    )
    if not res.get("ok"):
        return {"ok": False, "status": int(res.get("status") or 0), "raw_html": "", "is_markdown": True, "credits": 0.0, "rmb": 0.0, "error": res.get("error", "deepseek fetch error")}
    data, jerr = safe_json_loads(res.get("body", ""), "deepseek_fetch")
    if data is None:
        return {"ok": False, "status": int(res.get("status") or 0), "raw_html": "", "is_markdown": True, "credits": 0.0, "rmb": 0.0, "error": jerr}
    content = str(data.get("content") or "")
    billed = cost if content.strip() else 0.0
    return {
        "ok": bool(content.strip()),
        "status": 200,
        "raw_html": content,
        "title": str(data.get("title") or ""),
        "is_markdown": True,
        "credits": 0.0,
        "rmb": billed,
        "error": "" if content.strip() else "empty content",
    }


def fetch_firecrawl_scrape_v2(
    url: str,
    *,
    creds: dict[str, str],
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    timeout_override: float | None = None,
    want_html: bool = False,
) -> dict[str, Any]:
    key = creds.get("FIRECRAWL_API_KEY", "").strip()
    if not key:
        return {"ok": False, "skipped": "missing_key", "status": 0, "raw_html": "", "is_markdown": True, "error": "FIRECRAWL_API_KEY missing"}
    timeout = float(timeout_override or (config.get("network") or {}).get("fetch_l4_timeout_seconds", 30.0))
    cost = float((config.get("budgets") or {}).get("firecrawl_scrape_cost_credits", 1.0))
    formats = ["markdown", "rawHtml"] if want_html else ["markdown"]
    res = http_call(
        "https://api.firecrawl.dev/v2/scrape",
        method="POST",
        headers={"Authorization": f"Bearer {key}"},
        json_body={"url": url, "formats": formats},
        timeout=timeout,
        follow_redirects=False,
    )
    if not res.get("ok"):
        return {"ok": False, "status": int(res.get("status") or 0), "raw_html": "", "is_markdown": True, "error": res.get("error", "firecrawl v2 scrape error")}
    data, jerr = safe_json_loads(res.get("body", ""), "firecrawl_scrape")
    if data is None:
        return {"ok": False, "status": int(res.get("status") or 0), "raw_html": "", "is_markdown": True, "error": jerr}
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    md = str((inner or {}).get("markdown") or "")
    extra_raw_html = str((inner or {}).get("rawHtml") or "")
    title = str(((inner or {}).get("metadata") or {}).get("title") or "")
    return {
        "ok": bool(md.strip()),
        "status": 200,
        "raw_html": md,
        "extra_raw_html": extra_raw_html,
        "title": title,
        "is_markdown": True,
        "credits": cost if md.strip() else 0.0,
        "rmb": 0.0,
        "error": "" if md.strip() else "empty markdown",
    }


def fetch_firecrawl_branding_v2(
    url: str,
    *,
    creds: dict[str, str],
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    timeout_override: float | None = None,
) -> dict[str, Any]:
    key = creds.get("FIRECRAWL_API_KEY", "").strip()
    if not key:
        return {"ok": False, "skipped": "missing_key", "status": 0, "branding": {}, "raw_html": "", "error": "FIRECRAWL_API_KEY missing"}
    timeout = float(timeout_override or (config.get("network") or {}).get("fetch_l4_timeout_seconds", 30.0))
    cost = float((config.get("budgets") or {}).get("firecrawl_scrape_cost_credits", 1.0))
    res = http_call(
        "https://api.firecrawl.dev/v2/scrape",
        method="POST",
        headers={"Authorization": f"Bearer {key}"},
        json_body={"url": url, "formats": ["branding", "markdown"]},
        timeout=timeout,
        follow_redirects=False,
    )
    if not res.get("ok"):
        return {"ok": False, "status": int(res.get("status") or 0), "branding": {}, "raw_html": "", "error": res.get("error", "firecrawl v2 branding error")}
    data, jerr = safe_json_loads(res.get("body", ""), "firecrawl_branding")
    if data is None:
        return {"ok": False, "status": int(res.get("status") or 0), "branding": {}, "raw_html": "", "error": jerr}
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    branding = (inner or {}).get("branding")
    if not isinstance(branding, dict):
        branding = {}
    md = str((inner or {}).get("markdown") or "")
    title = str(((inner or {}).get("metadata") or {}).get("title") or "")
    ok = bool(branding)
    return {
        "ok": ok,
        "status": 200,
        "branding": branding,
        "raw_html": md,
        "title": title,
        "credits": cost if ok else 0.0,
        "rmb": 0.0,
        "error": "" if ok else "empty branding payload",
    }


def map_local_zero_cost(
    url: str,
    *,
    search: str,
    limit: int,
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    timeout_override: float | None = None,
) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    base_dom = extract_domain(url)
    timeout = min(10.0, float(timeout_override or (config.get("network") or {}).get("default_timeout_seconds", 15.0)))
    seen: set[str] = set()
    found: list[str] = []
    sources: list[str] = []
    skip_exts = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".css", ".js", ".woff", ".woff2", ".ttf", ".eot", ".mp4", ".mp3", ".zip")

    def _add(candidate: str) -> None:
        cand = candidate.strip()
        if not cand or cand.startswith(("mailto:", "tel:", "javascript:", "#")):
            return
        full = urllib.parse.urljoin(url, cand).split("#", 1)[0]
        p = urllib.parse.urlparse(full)
        if p.scheme not in ("http", "https") or not p.netloc:
            return
        if extract_domain(full) != base_dom:
            return
        low_path = p.path.lower()
        if any(low_path.endswith(ext) for ext in skip_exts) and not search:
            return
        norm = full.rstrip("/") or origin
        if norm not in seen:
            seen.add(norm)
            found.append(norm)

    sitemap_urls: list[str] = []
    rob = http_call(f"{origin}/robots.txt", method="GET", timeout=min(5.0, timeout))
    if rob.get("ok") and rob.get("body"):
        for m in re.finditer(r"(?im)^sitemap:\s*(\S+)", rob["body"]):
            sm = m.group(1).strip()
            if sm and sm not in sitemap_urls:
                sitemap_urls.append(sm)
    default_sm = f"{origin}/sitemap.xml"
    if default_sm not in sitemap_urls:
        sitemap_urls.append(default_sm)

    fetched_sitemaps = 0
    queue = list(sitemap_urls[:3])
    visited_sm: set[str] = set()
    while queue and fetched_sitemaps < 4 and len(found) < max(limit * 4, 200):
        sm_url = queue.pop(0)
        if sm_url in visited_sm:
            continue
        visited_sm.add(sm_url)
        fetched_sitemaps += 1
        sm_res = http_call(sm_url, method="GET", timeout=min(8.0, timeout))
        if not sm_res.get("ok") or not sm_res.get("body"):
            continue
        body = sm_res["body"]
        locs = [m.group(1).strip() for m in re.finditer(r"<loc>\s*([^<]+?)\s*</loc>", body, re.I)]
        if not locs:
            continue
        if "<sitemapindex" in body.lower():
            for child in locs[:3]:
                if child not in visited_sm:
                    queue.append(child)
        else:
            if "sitemap" not in sources:
                sources.append("sitemap")
            for loc in locs:
                _add(loc)

    page = fetch_python_l1(url, config=config, http_call=http_call, timeout_override=timeout)
    if page.get("ok") and page.get("raw_html") and not page.get("is_pdf"):
        raw_html = str(page["raw_html"])
        flags = detect_quality_flags(raw_html, raw_html, status=int(page.get("status", 200)), is_markdown=False)
        if not any(f in ("is_cf_challenge", "is_blocked", "http_403", "http_429", "garbled_binary") for f in flags):
            before = len(found)
            for m in re.finditer(r'href=["\']([^"\']+)["\']', raw_html, re.I):
                _add(m.group(1))
            if len(found) > before:
                sources.append("homepage_links")

    terms = [t.lower() for t in re.split(r"\s+", search.strip()) if t]
    filtered = [u for u in found if all(t in u.lower() for t in terms)] if terms else found
    return {
        "ok": bool(filtered),
        "urls": filtered[:limit],
        "total_discovered": len(filtered),
        "sources": sources,
        "credits": 0.0,
        "error": "" if filtered else "no matching urls from sitemap/homepage",
    }


def map_firecrawl_v2(
    url: str,
    *,
    search: str,
    limit: int,
    creds: dict[str, str],
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    timeout_override: float | None = None,
) -> dict[str, Any]:
    key = creds.get("FIRECRAWL_API_KEY", "").strip()
    if not key:
        return {"ok": False, "skipped": "missing_key", "status": 0, "urls": [], "error": "FIRECRAWL_API_KEY missing"}
    timeout = float(timeout_override or (config.get("network") or {}).get("fetch_l4_timeout_seconds", 30.0))
    cost = float((config.get("budgets") or {}).get("firecrawl_map_cost_credits", 1.0))
    payload: dict[str, Any] = {"url": url, "limit": max(1, min(limit, 500))}
    if search.strip():
        payload["search"] = search.strip()
    res = http_call(
        "https://api.firecrawl.dev/v2/map",
        method="POST",
        headers={"Authorization": f"Bearer {key}"},
        json_body=payload,
        timeout=timeout,
        follow_redirects=False,
    )
    if not res.get("ok"):
        return {"ok": False, "status": int(res.get("status") or 0), "urls": [], "error": res.get("error", "firecrawl v2 map error")}
    data, jerr = safe_json_loads(res.get("body", ""), "firecrawl_map")
    if data is None:
        return {"ok": False, "status": int(res.get("status") or 0), "urls": [], "error": jerr}
    raw_links = data.get("links")
    if raw_links is None and isinstance(data.get("data"), dict):
        raw_links = data["data"].get("links")
    urls: list[str] = []
    seen: set[str] = set()
    for item in raw_links or []:
        u = item.get("url") if isinstance(item, dict) else str(item)
        u = str(u or "").strip()
        if u and u not in seen:
            seen.add(u)
            urls.append(u)
    ok = bool(urls)
    return {
        "ok": ok,
        "status": 200,
        "urls": urls[:limit],
        "total_discovered": len(urls),
        "credits": cost if ok else 0.0,
        "error": "" if ok else "empty links from firecrawl v2 map",
    }

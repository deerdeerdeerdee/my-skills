"""HTML-to-Markdown normalization, B2B contact/directory extractors, quality/garbled checks, and lightweight PDF extraction."""
from __future__ import annotations

import html
from html.parser import HTMLParser
import io
import json
import re
from typing import Any
import urllib.parse

BAD_EMAIL_DOMAINS = {
    "example.com",
    "domain.com",
    "email.com",
    "sentry.io",
    "sentry.wixpress.com",
    "wixpress.com",
    "shopify.com",
    "w3.org",
    "schema.org",
    "googleapis.com",
    "googleusercontent.com",
}
BAD_EMAIL_EXTS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".svg",
    ".css",
    ".js",
    ".woff",
    ".woff2",
    ".ico",
)
DIR_SKIP_DOMAINS = {
    "facebook.com",
    "instagram.com",
    "linkedin.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "pinterest.com",
    "wa.me",
    "whatsapp.com",
    "google.com",
    "maps.google.com",
    "googleapis.com",
    "apple.com",
    "cloudflare.com",
    "w3.org",
    "schema.org",
    "shopify.com",
    "cookiebot.com",
    "onetrust.com",
    "eventbrite.com",
    "vimeo.com",
    "zoom.us",
}
DIR_GENERIC_ANCHORS = {
    "visit website",
    "website",
    "web",
    "more info",
    "read more",
    "learn more",
    "view profile",
    "view details",
    "details",
    "link",
    "here",
    "click here",
    "find out more",
    "exhibitor website",
    "company website",
    "homepage",
}
IG_RESERVED = {"p", "reel", "reels", "explore", "accounts", "stories", "share", "tv", "direct"}
FB_RESERVED = {"sharer", "sharer.php", "share.php", "tr", "plugins", "pages", "groups", "events", "watch"}
VOID_HTML_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
ASSET_LINK_EXTS = (".css", ".js", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".woff", ".woff2", ".ico", ".map")


def extract_domain(url: str) -> str:
    try:
        netloc = urllib.parse.urlparse(url).netloc.lower()
        return netloc[4:] if netloc.startswith("www.") else netloc
    except Exception:
        return ""


def normalize_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    parsed = urllib.parse.urlparse(raw)
    scheme = parsed.scheme.lower() or "https"
    netloc = parsed.netloc.lower()
    path = parsed.path or "/"
    query = parsed.query
    return urllib.parse.urlunparse((scheme, netloc, path, "", query, ""))


def is_garbled_text(text: str) -> bool:
    """Detect raw PDF bytes, binary garbage, or high UTF-8 replacement character ratio."""
    if not text:
        return False
    sample = text[:16384]
    if sample.lstrip().startswith("%PDF-"):
        return True
    n = len(sample)
    if n < 32:
        return False
    repl = sample.count("\ufffd")
    if (repl / n) > 0.03:
        return True
    ctrl = sum(1 for ch in sample if ord(ch) < 32 and ch not in ("\n", "\r", "\t"))
    if (ctrl / n) > 0.02:
        return True
    return False


def extract_pdf_markdown(
    pdf_bytes: bytes,
    *,
    max_pages: int = 40,
    max_chars: int = 240000,
) -> dict[str, Any]:
    """Lightweight pure-Python PDF text extractor via pypdf with scanned-PDF detection."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        return {
            "ok": False,
            "error": f"pypdf_unavailable: {exc}",
            "title": "",
            "markdown": "",
            "pdf_pages": 0,
            "extracted_pages": 0,
            "chars_per_page": 0.0,
            "is_likely_scanned": False,
        }

    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        total_pages = len(reader.pages)
        meta = reader.metadata
        title = str(getattr(meta, "title", "") or "").strip()[:180] if meta else ""
        limit = min(total_pages, max(1, int(max_pages)))
        page_blocks: list[str] = []
        total_chars = 0
        extracted_pages = 0
        for idx in range(limit):
            raw_txt = (reader.pages[idx].extract_text() or "").strip()
            cleaned = re.sub(r"[ \t]+\n", "\n", raw_txt)
            cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
            extracted_pages += 1
            if cleaned:
                block = f"## Page {idx + 1}\n\n{cleaned}"
                if total_chars + len(block) > max_chars:
                    rem = max(0, max_chars - total_chars)
                    if rem > 200:
                        page_blocks.append(block[:rem] + "\n\n[... truncated at gateway max_chars limit ...]")
                    break
                page_blocks.append(block)
                total_chars += len(block)

        if total_pages > limit:
            page_blocks.append(
                f"\n> [Note: PDF has {total_pages} pages total; extracted first {limit} pages. "
                "For remaining pages or charts/tables, save PDF and delegate to a read-only multimodal subagent.]"
            )

        md = "\n\n".join(page_blocks).strip()
        chars_per_page = round(total_chars / max(1, extracted_pages), 1)
        is_likely_scanned = total_pages > 0 and chars_per_page < 80.0
        return {
            "ok": True,
            "error": "",
            "title": title,
            "markdown": md,
            "pdf_pages": total_pages,
            "extracted_pages": extracted_pages,
            "chars_per_page": chars_per_page,
            "is_likely_scanned": is_likely_scanned,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"pdf_parse_error: {exc}",
            "title": "",
            "markdown": "",
            "pdf_pages": 0,
            "extracted_pages": 0,
            "chars_per_page": 0.0,
            "is_likely_scanned": False,
        }


def _is_cookie_or_noise_attr(attrs_map: dict[str, str]) -> bool:
    style = (attrs_map.get("style") or "").lower().replace(" ", "")
    if "display:none" in style or "visibility:hidden" in style:
        return True
    if "hidden" in attrs_map:
        return True
    if (attrs_map.get("aria-hidden") or "").lower() == "true":
        return True
    ident = f"{attrs_map.get('id', '')} {attrs_map.get('class', '')} {attrs_map.get('role', '')}".lower()
    noise_tokens = ("cookie", "onetrust", "cookiebot", "gdpr", "consent-banner", "cc-window", "cybotcookiebot")
    return any(tok in ident for tok in noise_tokens)


MAX_HTML_NESTING_DEPTH = 512


class _MarkdownHTMLParser(HTMLParser):
    """Pure-stdlib HTML-to-Markdown converter preserving headings, lists, links, and tables with depth guard."""

    def __init__(self, base_url: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title = ""
        self._in_title = False
        self._chunks: list[str] = []
        self._tag_stack: list[str] = []
        self._skip_stack: list[tuple[int, str]] = []
        self._depth_exceeded = False
        self._link_href: str | None = None
        self._link_text: list[str] = []
        self._in_table = False
        self._table_rows: list[list[str]] = []
        self._current_row: list[str] = []
        self._current_cell: list[str] = []
        self._in_cell = False

    def _emit(self, text: str) -> None:
        if self._skip_stack:
            return
        if self._link_href is not None:
            self._link_text.append(text)
            return
        if self._in_cell:
            self._current_cell.append(text)
            return
        self._chunks.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._depth_exceeded:
            return
        t = tag.lower()
        attrs_map = {k.lower(): (v or "") for k, v in attrs}
        if t not in VOID_HTML_TAGS:
            self._tag_stack.append(t)
            if len(self._tag_stack) > MAX_HTML_NESTING_DEPTH:
                self._depth_exceeded = True
                return

        if self._skip_stack:
            return

        if t in ("script", "style", "noscript", "svg", "template", "iframe", "footer") or _is_cookie_or_noise_attr(attrs_map):
            if t not in VOID_HTML_TAGS:
                self._skip_stack.append((len(self._tag_stack), t))
            return

        if t == "title":
            self._in_title = True
            return

        if t in ("h1", "h2", "h3"):
            level = "#" * int(t[1])
            self._emit(f"\n\n{level} ")
        elif t in ("p", "div", "section", "article", "blockquote", "header", "nav", "main"):
            self._emit("\n")
        elif t == "br":
            self._emit("\n")
        elif t == "li":
            self._emit("\n- ")
        elif t == "table":
            self._in_table = True
            self._table_rows = []
            self._emit("\n")
        elif t == "tr" and self._in_table:
            self._current_row = []
        elif t in ("th", "td") and self._in_table:
            self._in_cell = True
            self._current_cell = []
        elif t == "a":
            href = (attrs_map.get("href") or "").strip()
            if href and not href.startswith(("#", "javascript:", "data:")):
                resolved = urllib.parse.urljoin(self.base_url, href) if self.base_url else href
                if not resolved.lower().split("?", 1)[0].endswith(ASSET_LINK_EXTS):
                    self._link_href = resolved
                    self._link_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in VOID_HTML_TAGS:
            return
        current_depth = len(self._tag_stack)
        if self._tag_stack:
            if self._tag_stack[-1] == t:
                self._tag_stack.pop()
            elif t in self._tag_stack:
                while self._tag_stack and self._tag_stack[-1] != t:
                    self._tag_stack.pop()
                if self._tag_stack:
                    self._tag_stack.pop()
        new_depth = len(self._tag_stack)

        if self._skip_stack:
            while self._skip_stack and self._skip_stack[-1][0] > new_depth:
                self._skip_stack.pop()
            if self._skip_stack or current_depth != new_depth:
                return

        if t == "title":
            self._in_title = False
            return

        if t == "a" and self._link_href is not None:
            label = re.sub(r"\s+", " ", "".join(self._link_text)).strip()
            href = self._link_href
            self._link_href = None
            self._link_text = []
            if label:
                rendered = f"[{label}]({href})" if href.startswith(("http://", "https://", "mailto:", "tel:")) else label
                self._emit(rendered)
            return

        if t in ("th", "td") and self._in_cell:
            cell_txt = re.sub(r"\s+", " ", "".join(self._current_cell)).strip().replace("|", "\\|")
            self._in_cell = False
            self._current_cell = []
            self._current_row.append(cell_txt)
        elif t == "tr" and self._in_table:
            if any(c for c in self._current_row):
                self._table_rows.append(self._current_row)
            self._current_row = []
        elif t == "table" and self._in_table:
            self._in_table = False
            if self._table_rows:
                width = max(len(r) for r in self._table_rows)
                lines = []
                for idx, r in enumerate(self._table_rows):
                    padded = r + [""] * (width - len(r))
                    lines.append("| " + " | ".join(padded) + " |")
                    if idx == 0:
                        lines.append("| " + " | ".join(["---"] * width) + " |")
                self._chunks.append("\n" + "\n".join(lines) + "\n")
            self._table_rows = []
        elif t in ("h1", "h2", "h3", "p", "li", "div", "section", "article"):
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        if self._depth_exceeded:
            return
        if self._in_title:
            self.title += data
            return
        if self._skip_stack:
            return
        cleaned = re.sub(r"data:image/[A-Za-z0-9+.-]+;base64,[A-Za-z0-9+/=]+", "", data)
        cleaned = re.sub(r"[ \t\r\f\v]+", " ", cleaned)
        if cleaned.strip():
            self._emit(cleaned)


def normalize_html_to_markdown(raw_html: str, *, base_url: str = "", is_markdown: bool = False) -> tuple[str, str]:
    """Normalize HTML or upstream Markdown into compact, Agent-friendly Markdown + title."""
    if is_markdown:
        text = re.sub(r"data:image/[A-Za-z0-9+.-]+;base64,[A-Za-z0-9+/=]+", "", raw_html)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        m_title = re.search(r"^(?:Title:|#\s+)(.+)$", text, re.M)
        title = m_title.group(1).strip()[:180] if m_title else ""
        return title, text

    parser = _MarkdownHTMLParser(base_url=base_url)
    parser.feed(raw_html)
    parser.close()
    title = re.sub(r"\s+", " ", html.unescape(parser.title)).strip()[:180]
    joined = "".join(parser._chunks)
    lines = [re.sub(r" {2,}", " ", ln).strip() for ln in joined.splitlines()]
    compact = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return title, compact


def _is_valid_email(addr: str) -> bool:
    low = addr.lower().strip()
    if "@" not in low:
        return False
    domain = low.split("@", 1)[1]
    if domain in BAD_EMAIL_DOMAINS:
        return False
    if low.endswith(BAD_EMAIL_EXTS):
        return False
    if any(tok in domain for tok in ("sentry", "wixpress", "example.")):
        return False
    return True


def extract_contacts(raw_html: str, *, base_url: str = "", clean_md: str = "") -> dict[str, Any]:
    """Extract B2B buyer contact details, key subpages, CMS fingerprint, and buying signals."""
    scan_html = re.sub(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw_html, flags=re.S | re.I)
    combined = scan_html + "\n" + clean_md

    emails: list[str] = []
    seen_emails: set[str] = set()
    for m in re.findall(r"mailto:([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,12})", scan_html, re.I):
        low = m.lower()
        if _is_valid_email(low) and low not in seen_emails:
            seen_emails.add(low)
            emails.append(low)
    for m in re.findall(r"\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,12})\b", combined):
        low = m.lower()
        if _is_valid_email(low) and low not in seen_emails:
            seen_emails.add(low)
            emails.append(low)

    wa_handles = sorted(
        {
            num
            for num in re.findall(
                r"(?:wa\.me/|api\.whatsapp\.com/send\?[^\s\"'<>]*phone=|whatsapp\.com/send\?[^\s\"'<>]*phone=)(\+?[0-9]{7,15})",
                scan_html,
                re.I,
            )
        }
    )[:10]

    phones = sorted(
        {
            p.strip().rstrip(")")
            for p in re.findall(r"tel:([+0-9 ()-]{7,22})", scan_html, re.I)
            if sum(ch.isdigit() for ch in p) >= 7
        }
    )[:10]

    social: dict[str, list[str]] = {"instagram": [], "facebook": [], "linkedin": []}
    for handle in re.findall(r"https?://(?:www\.)?instagram\.com/([A-Za-z0-9._]{2,35})/?", scan_html, re.I):
        if handle.lower() not in IG_RESERVED and handle not in social["instagram"]:
            social["instagram"].append(handle)
    for slug in re.findall(r"https?://(?:www\.)?facebook\.com/([A-Za-z0-9.\-_]{3,80})/?", scan_html, re.I):
        if slug.lower() not in FB_RESERVED and slug not in social["facebook"]:
            social["facebook"].append(slug)
    for path_part in re.findall(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/((?:company|in)/[A-Za-z0-9\-_%]{2,80})/?", scan_html, re.I):
        if path_part not in social["linkedin"]:
            social["linkedin"].append(path_part)

    raw_hrefs = re.findall(r"""href\s*=\s*["']([^"']+)["']""", scan_html, re.I)
    raw_md_links = re.findall(r"""\]\((https?://[^)\s]+|/[^)\s]+)\)""", clean_md)
    subpages: list[str] = []
    seen_subpages: set[str] = set()
    subpage_kw = ("/contact", "/about", "/wholesale", "/trade", "/corporate", "/stockists", "/sitemap.xml", "/enquir", "/inquir")
    for link in raw_hrefs + raw_md_links:
        low_link = link.lower().strip()
        if not low_link or low_link.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        path_only = urllib.parse.urlparse(low_link).path
        if path_only.endswith(ASSET_LINK_EXTS) or any(noise in path_only for noise in ("/wp-content/", "/wp-includes/", "/cdn-cgi/")):
            continue
        if any(kw in path_only for kw in subpage_kw):
            resolved = urllib.parse.urljoin(base_url, link.strip()) if base_url else link.strip()
            if resolved not in seen_subpages:
                seen_subpages.add(resolved)
                subpages.append(resolved)

    low_raw = raw_html.lower()
    cms = "unknown"
    if "cdn.shopify.com" in low_raw or "shopify.theme" in low_raw:
        cms = "shopify"
    elif "woocommerce" in low_raw:
        cms = "woocommerce"
    elif "wp-content/" in low_raw or "wp-includes/" in low_raw:
        cms = "wordpress"
    elif "static.wixstatic.com" in low_raw:
        cms = "wix"
    elif "squarespace-cdn" in low_raw:
        cms = "squarespace"
    elif "mage/cookies" in low_raw:
        cms = "magento"

    haystack = (clean_md + "\n" + scan_html).lower()
    signal_defs = (
        ("wholesale", ("wholesale", "trade account", "trade enquiry")),
        ("corporate_gifting", ("corporate gift", "corporate gifting", "branded gift")),
        ("plastic_free", ("plastic free", "plastic-free", "zero plastic")),
        ("compostable", ("compostable", "biodegradable", "recyclable packaging")),
        ("letterbox", ("letterbox", "postal box", "postal cake")),
        ("stockists", ("stockist", "where to buy")),
        ("custom_packaging", ("bespoke", "custom box", "custom packaging", "custom print")),
    )
    signals = [name for name, kws in signal_defs if any(k in haystack for k in kws)]

    return {
        "emails": emails[:15],
        "whatsapp_handles": wa_handles,
        "phones": phones,
        "social": {k: v[:5] for k, v in social.items()},
        "key_subpages": subpages[:12],
        "signals": signals,
        "cms": cms,
    }


def extract_directory_items(raw_html: str, *, base_url: str = "", clean_md: str = "") -> list[dict[str, str]]:
    """Extract structured merchant directory entries from HTML exhibitor/stockist pages."""
    base_domain = extract_domain(base_url) if base_url else ""
    items: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    cleaned = re.sub(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw_html, flags=re.S | re.I)
    row_blocks = re.findall(r"<tr[^>]*>(.*?)</tr>", cleaned, flags=re.S | re.I)
    consumed_links: set[str] = set()

    def _add_candidate(name: str, href: str) -> None:
        resolved = urllib.parse.urljoin(base_url, href.strip()) if base_url else href.strip()
        if not resolved.startswith(("http://", "https://")):
            return
        dom = extract_domain(resolved)
        if not dom or dom == base_domain or dom in DIR_SKIP_DOMAINS:
            return
        path_low = urllib.parse.urlparse(resolved).path.lower()
        if path_low.endswith(ASSET_LINK_EXTS):
            return
        norm_url = normalize_url(resolved)
        if norm_url in seen_urls:
            return
        seen_urls.add(norm_url)
        items.append({"name": name.strip()[:160], "url": resolved, "domain": dom})

    for row in row_blocks:
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, flags=re.S | re.I)
        links = re.findall(r"""<a[^>]+href=["']([^"']+)["'][^>]*>(.*?)</a>""", row, flags=re.S | re.I)
        first_cell_text = ""
        if cells:
            first_cell_text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", cells[0]))).strip()
        for href, raw_anchor in links:
            consumed_links.add(href.strip())
            anchor = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw_anchor))).strip()
            name = first_cell_text if (not anchor or anchor.lower() in DIR_GENERIC_ANCHORS) else anchor
            _add_candidate(name or extract_domain(href), href)

    for href, raw_anchor in re.findall(r"""<a[^>]+href=["']([^"']+)["'][^>]*>(.*?)</a>""", cleaned, flags=re.S | re.I):
        if href.strip() in consumed_links:
            continue
        anchor = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw_anchor))).strip()
        if not anchor or anchor.lower() in DIR_GENERIC_ANCHORS:
            anchor = extract_domain(href)
        _add_candidate(anchor, href)

    md_source = clean_md or raw_html
    for raw_anchor, href in re.findall(r"\[([^\]]{1,160})\]\((https?://[^)\s]+)\)", md_source):
        anchor = re.sub(r"\s+", " ", html.unescape(raw_anchor)).strip()
        if not anchor or anchor.lower() in DIR_GENERIC_ANCHORS:
            anchor = extract_domain(href)
        _add_candidate(anchor, href)

    return items[:200]


def detect_quality_flags(raw_html: str, clean_md: str, *, status: int = 200, is_markdown: bool = False) -> list[str]:
    flags: list[str] = []
    if status == 403:
        flags.append("http_403")
    elif status == 429:
        flags.append("http_429")
    elif status >= 500:
        flags.append("http_5xx")

    if is_garbled_text(raw_html) or is_garbled_text(clean_md):
        flags.append("garbled_binary")

    low = raw_html.lower()
    cf_markers = (
        "cf-browser-verification",
        "just a moment...",
        "attention required! | cloudflare",
        "__cf_chl_",
        "verify you are human",
        "enable javascript and cookies to continue",
    )
    if any(m in low for m in cf_markers):
        flags.append("is_cf_challenge")

    spa_markers = ('id="root"', "id='root'", 'id="app"', "id='app'", "__next_data__", "data-reactroot", "ng-app")
    if (not is_markdown) and any(m in low for m in spa_markers) and len(clean_md.strip()) < 150:
        flags.append("is_spa_shell")

    if not clean_md.strip():
        flags.append("empty_body")
    elif len(clean_md.strip()) < 150 and "is_spa_shell" not in flags and "is_cf_challenge" not in flags:
        flags.append("thin_content")
    return flags


MEDIA_NOISE_TOKENS = (
    "logo",
    "favicon",
    "icon",
    "sprite",
    "spacer",
    "pixel",
    "1x1",
    "blank.gif",
    "gravatar",
    "avatar",
    "emoji",
    "flag",
    "cookie",
    "onetrust",
    "consent",
    "badge",
    "trustpilot-stars",
    "payment-",
    "visa.",
    "mastercard.",
    "paypal.",
    "facebook.com/tr",
    "doubleclick.net",
    "google-analytics",
    "bat.bing.com",
)
MEDIA_SKIP_EXTS = (".svg", ".ico", ".gif")


def _is_noisy_media_url(url: str, alt: str = "", width: str = "", height: str = "") -> bool:
    low = (url or "").strip().lower()
    if not low or low.startswith(("data:", "javascript:", "blob:", "#")):
        return True
    path_only = urllib.parse.urlparse(low).path
    if any(path_only.endswith(ext) for ext in MEDIA_SKIP_EXTS):
        return True
    if any(tok in low for tok in MEDIA_NOISE_TOKENS):
        return True
    alt_low = (alt or "").strip().lower()
    if alt_low in ("logo", "icon", "close", "menu", "search", "cart", "avatar"):
        return True
    for dim in (width, height):
        try:
            d = int(re.sub(r"[^0-9]", "", str(dim or "")))
            if 0 < d < 64:
                return True
        except ValueError:
            pass
    return False


def _pick_best_srcset_url(srcset: str) -> str:
    best_url = ""
    best_score = -1.0
    for part in (srcset or "").split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        cand = tokens[0].strip()
        score = 1.0
        if len(tokens) >= 2:
            m = re.match(r"(\d+(?:\.\d+)?)(w|x)$", tokens[1].strip().lower())
            if m:
                val = float(m.group(1))
                score = val if m.group(2) == "w" else val * 1000.0
        if score >= best_score:
            best_score = score
            best_url = cand
    return best_url


class _MediaHTMLParser(HTMLParser):
    """Extract main-content product/equipment images + nearest headings + JSON-LD blocks in one pass."""

    def __init__(self, base_url: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.media: list[dict[str, str]] = []
        self.og_images: list[str] = []
        self.json_ld_raw: list[str] = []
        self._seen_urls: set[str] = set()
        self._tag_stack: list[str] = []
        self._skip_depth: int | None = None
        self._in_heading = False
        self._heading_buf: list[str] = []
        self._last_heading = ""
        self._in_json_ld = False
        self._json_ld_buf: list[str] = []

    def _add_media(self, raw_src: str, alt: str, kind_hint: str, width: str = "", height: str = "") -> None:
        src = (raw_src or "").strip()
        if not src:
            return
        resolved = urllib.parse.urljoin(self.base_url, src) if self.base_url else src
        if not resolved.startswith(("http://", "https://")):
            return
        if _is_noisy_media_url(resolved, alt=alt, width=width, height=height):
            return
        if resolved in self._seen_urls:
            return
        self._seen_urls.add(resolved)
        self.media.append(
            {
                "url": resolved,
                "alt": re.sub(r"\s+", " ", (alt or "")).strip()[:160],
                "nearest_heading": self._last_heading[:120],
                "kind_hint": kind_hint,
            }
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        if t not in VOID_HTML_TAGS:
            self._tag_stack.append(t)
        if t == "script":
            stype = (amap.get("type") or "").lower()
            if "ld+json" in stype:
                self._in_json_ld = True
                self._json_ld_buf = []
            return
        if t == "meta":
            prop = (amap.get("property") or amap.get("name") or "").lower()
            if prop in ("og:image", "og:image:secure_url", "twitter:image"):
                content = (amap.get("content") or "").strip()
                if content:
                    self.og_images.append(content)
            return

        if self._skip_depth is not None:
            return
        if t in ("nav", "footer", "aside", "noscript", "template") or _is_cookie_or_noise_attr(amap):
            if t not in VOID_HTML_TAGS:
                self._skip_depth = len(self._tag_stack)
            return

        if t in ("h1", "h2", "h3", "h4"):
            self._in_heading = True
            self._heading_buf = []
        elif t == "img":
            src = (
                amap.get("data-src")
                or amap.get("data-lazy-src")
                or amap.get("data-original")
                or amap.get("src")
                or ""
            ).strip()
            if (not src or src.startswith("data:")) and amap.get("srcset"):
                src = _pick_best_srcset_url(amap.get("srcset", ""))
            alt = amap.get("alt") or amap.get("title") or ""
            in_header = "header" in self._tag_stack
            kind = "header_image" if in_header else "product_or_equipment"
            if not in_header:
                self._add_media(src, alt, kind, width=amap.get("width", ""), height=amap.get("height", ""))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "script" and self._in_json_ld:
            self._in_json_ld = False
            raw = "".join(self._json_ld_buf).strip()
            if raw:
                self.json_ld_raw.append(raw)
            self._json_ld_buf = []
        if t in ("h1", "h2", "h3", "h4") and self._in_heading:
            self._in_heading = False
            txt = re.sub(r"\s+", " ", "".join(self._heading_buf)).strip()
            if txt:
                self._last_heading = txt
            self._heading_buf = []
        if t in VOID_HTML_TAGS:
            return
        if self._tag_stack:
            if self._tag_stack[-1] == t:
                self._tag_stack.pop()
            elif t in self._tag_stack:
                while self._tag_stack and self._tag_stack[-1] != t:
                    self._tag_stack.pop()
                if self._tag_stack:
                    self._tag_stack.pop()
        if self._skip_depth is not None and len(self._tag_stack) < self._skip_depth:
            self._skip_depth = None

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._json_ld_buf.append(data)
            return
        if self._skip_depth is not None:
            return
        if self._in_heading:
            self._heading_buf.append(data)


def _walk_json_ld_nodes(obj: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(obj, dict):
        out.append(obj)
        if isinstance(obj.get("@graph"), list):
            for child in obj["@graph"]:
                out.extend(_walk_json_ld_nodes(child))
        if isinstance(obj.get("itemListElement"), list):
            for child in obj["itemListElement"]:
                if isinstance(child, dict) and isinstance(child.get("item"), dict):
                    out.extend(_walk_json_ld_nodes(child["item"]))
                else:
                    out.extend(_walk_json_ld_nodes(child))
    elif isinstance(obj, list):
        for item in obj:
            out.extend(_walk_json_ld_nodes(item))
    return out


def _extract_structured_products_from_json_ld(json_ld_raw: list[str], *, base_url: str = "") -> list[dict[str, Any]]:
    products: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for block in json_ld_raw[:15]:
        try:
            parsed = json.loads(block)
        except json.JSONDecodeError:
            continue
        for node in _walk_json_ld_nodes(parsed):
            ntype = node.get("@type")
            types = [str(ntype).lower()] if isinstance(ntype, str) else [str(x).lower() for x in (ntype or []) if x]
            if not any(t in ("product", "individualproduct", "productgroup") for t in types):
                continue
            name = str(node.get("name") or "").strip()[:180]
            sku = str(node.get("sku") or node.get("mpn") or "").strip()[:80]
            key = f"{name.lower()}|{sku.lower()}"
            if not name or key in seen_keys:
                continue
            seen_keys.add(key)

            brand_raw = node.get("brand")
            brand = (
                str(brand_raw.get("name") or "").strip()
                if isinstance(brand_raw, dict)
                else str(brand_raw or "").strip()
            )[:80]

            offers = node.get("offers")
            offer_obj: dict[str, Any] = {}
            if isinstance(offers, dict):
                offer_obj = offers
            elif isinstance(offers, list):
                for o in offers:
                    if isinstance(o, dict):
                        offer_obj = o
                        break
            price = str(offer_obj.get("price") or offer_obj.get("lowPrice") or "").strip()
            high_price = str(offer_obj.get("highPrice") or "").strip()
            currency = str(offer_obj.get("priceCurrency") or "").strip().upper()
            avail_raw = str(offer_obj.get("availability") or "").strip()
            availability = avail_raw.rsplit("/", 1)[-1] if avail_raw else ""

            agg = node.get("aggregateRating") if isinstance(node.get("aggregateRating"), dict) else {}
            rating_val = agg.get("ratingValue")
            review_cnt = agg.get("reviewCount") or agg.get("ratingCount")

            rev_raw = node.get("review")
            rev_list = rev_raw if isinstance(rev_raw, list) else ([rev_raw] if isinstance(rev_raw, dict) else [])
            review_excerpts: list[str] = []
            for rv in rev_list[:5]:
                if not isinstance(rv, dict):
                    continue
                body = re.sub(r"\s+", " ", str(rv.get("reviewBody") or rv.get("description") or "")).strip()
                if body:
                    review_excerpts.append(body[:200])

            imgs_raw = node.get("image")
            img_list: list[str] = []
            if isinstance(imgs_raw, str):
                img_list = [imgs_raw]
            elif isinstance(imgs_raw, list):
                for im in imgs_raw[:5]:
                    if isinstance(im, str):
                        img_list.append(im)
                    elif isinstance(im, dict) and im.get("url"):
                        img_list.append(str(im["url"]))
            elif isinstance(imgs_raw, dict) and imgs_raw.get("url"):
                img_list = [str(imgs_raw["url"])]
            img_urls = [urllib.parse.urljoin(base_url, u.strip()) for u in img_list if u and not u.strip().startswith("data:")]

            entry: dict[str, Any] = {
                "source": "json_ld_product",
                "name": name,
            }
            if sku:
                entry["sku"] = sku
            if brand:
                entry["brand"] = brand
            if price:
                entry["price"] = f"{price}-{high_price}" if (high_price and high_price != price) else price
            if currency:
                entry["currency"] = currency
            if availability:
                entry["availability"] = availability
            if rating_val is not None:
                entry["rating_value"] = str(rating_val)
            if review_cnt is not None:
                entry["review_count"] = str(review_cnt)
            if review_excerpts:
                entry["review_excerpts"] = review_excerpts
            if img_urls:
                entry["images"] = img_urls[:5]
            desc = re.sub(r"\s+", " ", str(node.get("description") or "")).strip()
            if desc:
                entry["description_excerpt"] = desc[:240]
            products.append(entry)
            if len(products) >= 12:
                break
    return products


def _extract_images_from_markdown(md: str, *, base_url: str = "", max_images: int = 15) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    last_heading = ""
    for line in (md or "").splitlines():
        s = line.strip()
        m_head = re.match(r"^#{1,4}\s+(.+)$", s)
        if m_head:
            last_heading = m_head.group(1).strip()[:120]
            continue
        for alt, raw_url in re.findall(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)", s):
            resolved = urllib.parse.urljoin(base_url, raw_url.strip()) if base_url else raw_url.strip()
            if not resolved.startswith(("http://", "https://")):
                continue
            if _is_noisy_media_url(resolved, alt=alt):
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            out.append(
                {
                    "url": resolved,
                    "alt": re.sub(r"\s+", " ", alt).strip()[:160],
                    "nearest_heading": last_heading,
                    "kind_hint": "markdown_image",
                }
            )
            if len(out) >= max_images:
                return out
    return out


def _extract_spec_tables_from_markdown(md: str, *, max_tables: int = 5, max_rows: int = 12) -> list[dict[str, Any]]:
    tables: list[dict[str, Any]] = []
    last_heading = ""
    lines = (md or "").splitlines()
    i = 0
    while i < len(lines) and len(tables) < max_tables:
        s = lines[i].strip()
        m_head = re.match(r"^#{1,4}\s+(.+)$", s)
        if m_head:
            last_heading = m_head.group(1).strip()[:120]
            i += 1
            continue
        if s.startswith("|") and s.endswith("|") and i + 1 < len(lines) and re.match(r"^\|[\s:\-|]+\|$", lines[i + 1].strip()):
            rows: list[list[str]] = []
            header = [c.strip() for c in s.strip("|").split("|")]
            rows.append(header)
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|") and lines[i].strip().endswith("|"):
                if len(rows) < max_rows + 1:
                    rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            if len(rows) >= 2:
                tables.append({"heading": last_heading, "rows": rows})
            continue
        i += 1
    return tables


def extract_page_media_and_product_intel(
    raw_html: str,
    *,
    base_url: str = "",
    clean_md: str = "",
    is_markdown: bool = False,
    provider: str = "",
    max_images: int = 15,
) -> dict[str, Any]:
    """Unified multimodal page extractor: product images + JSON-LD specs/prices/reviews + Markdown spec tables."""
    media: list[dict[str, str]] = []
    structured_products: list[dict[str, Any]] = []
    spec_tables = _extract_spec_tables_from_markdown(clean_md)
    media_coverage = "empty"

    if not is_markdown and raw_html:
        parser = _MediaHTMLParser(base_url=base_url)
        try:
            parser.feed(raw_html)
            parser.close()
        except Exception:
            pass
        structured_products = _extract_structured_products_from_json_ld(parser.json_ld_raw, base_url=base_url)
        media = list(parser.media[:max_images])
        seen_urls = {m["url"] for m in media}
        # Merge JSON-LD product images and og:image fallbacks
        for prod in structured_products:
            for img_u in prod.get("images") or []:
                if len(media) >= max_images:
                    break
                if img_u not in seen_urls and not _is_noisy_media_url(img_u, alt=prod.get("name", "")):
                    seen_urls.add(img_u)
                    media.append(
                        {
                            "url": img_u,
                            "alt": str(prod.get("name") or "")[:160],
                            "nearest_heading": str(prod.get("name") or "")[:120],
                            "kind_hint": "json_ld_product_image",
                        }
                    )
        for og in parser.og_images:
            if len(media) >= max_images:
                break
            resolved = urllib.parse.urljoin(base_url, og) if base_url else og
            if resolved not in seen_urls and not _is_noisy_media_url(resolved):
                seen_urls.add(resolved)
                media.append({"url": resolved, "alt": "", "nearest_heading": "", "kind_hint": "og_image"})
        media_coverage = "html_full" if media else "html_empty"
    else:
        media = _extract_images_from_markdown(clean_md or raw_html, base_url=base_url, max_images=max_images)
        if media:
            media_coverage = "markdown_embedded"
        elif provider == "deepseek_fetch":
            media_coverage = "text_only_provider"
        else:
            media_coverage = "empty"

    return {
        "media_coverage": media_coverage,
        "needs_visual_escalation": len(media) == 0,
        "media": media[:max_images],
        "structured_products": structured_products,
        "spec_tables": spec_tables,
    }


def slice_markdown(full_md: str, *, max_chars: int = 12000, offset: int = 0) -> tuple[str, bool, int | None]:
    safe_offset = max(0, int(offset))
    safe_max = max(100, int(max_chars))
    chunk = full_md[safe_offset : safe_offset + safe_max]
    truncated = (safe_offset + safe_max) < len(full_md)
    next_offset = (safe_offset + safe_max) if truncated else None
    return chunk, truncated, next_offset


def parse_mcp_body(body: str) -> dict[str, Any]:
    text = body.strip()
    if text.startswith("{"):
        return json.loads(text)
    payloads: list[str] = []
    for line in text.splitlines():
        if line.startswith("data:"):
            candidate = line[5:].strip()
            if candidate and candidate != "[DONE]":
                payloads.append(candidate)
    for raw_json in reversed(payloads):
        try:
            return json.loads(raw_json)
        except json.JSONDecodeError:
            continue
    raise ValueError(f"Unrecognized MCP payload: {text[:200]}")


def safe_json_loads(body: str, provider: str) -> tuple[dict[str, Any] | None, str]:
    try:
        parsed = json.loads(body)
        if not isinstance(parsed, dict):
            return None, f"{provider} returned non-object JSON"
        return parsed, ""
    except json.JSONDecodeError as exc:
        return None, f"{provider} invalid JSON: {exc}"


def strip_untrusted_markers(text: str) -> str:
    cleaned = text
    m_begin = re.search(r"=====UNTRUSTED_[0-9a-f]+_BEGIN=====", cleaned)
    if m_begin:
        cleaned = cleaned[m_begin.end() :].strip()
    m_end = re.search(r"=====UNTRUSTED_[0-9a-f]+_END=====", cleaned)
    if m_end:
        cleaned = cleaned[: m_end.start()].strip()
    return cleaned

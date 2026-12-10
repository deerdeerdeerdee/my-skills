# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "pyyaml>=6.0.2",
# ]
# ///
"""Cross-agent unified web search, HTML-to-Markdown normalization, quota ledger, and stdio MCP gateway."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime as dt
import hashlib
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import sys
import time
import tomllib
from typing import Any, Callable, Mapping
import urllib.error
import urllib.parse
import urllib.request

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT = SCRIPTS_DIR.parent
DEFAULT_ROUTING_PATH = SCRIPTS_DIR / "search-routing.json"

MCP_PROTOCOL_VERSION = "2024-11-05"
GATEWAY_CRED_KEYS = (
    "EXA_API_KEY",
    "TAVILY_API_KEY",
    "BRIGHTDATA_API_TOKEN",
    "FIRECRAWL_API_KEY",
    "DEEPSEEK_API_KEY",
    "FIRECRAWL_CREDITS_REMAINING",
)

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

_IPV4_PATCHED = False
_ORIG_GETADDRINFO = socket.getaddrinfo


def install_ipv4_first_dns() -> None:
    """Prefer IPv4 addresses while keeping IPv6 fallback so TUN Fake-IPv6 never causes SSL EOF."""
    global _IPV4_PATCHED
    if _IPV4_PATCHED:
        return

    def _ipv4_first(
        host: Any,
        port: Any,
        family: int = 0,
        type: int = 0,
        proto: int = 0,
        flags: int = 0,
    ):
        res = _ORIG_GETADDRINFO(host, port, family, type, proto, flags)
        if family != 0:
            return res
        v4 = [row for row in res if row[0] == socket.AF_INET]
        return v4 if v4 else res

    socket.getaddrinfo = _ipv4_first
    _IPV4_PATCHED = True


def configure_utf8_stdio() -> None:
    """Configure UTF-8 stdio streams without failing on piped buffers."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def format_utc(ts: dt.datetime | None = None) -> str:
    target = (ts or utc_now()).astimezone(dt.timezone.utc).replace(microsecond=0)
    return target.isoformat().replace("+00:00", "Z")


def parse_utc(text: str) -> dt.datetime | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def month_key_utc(ts: dt.datetime | None = None) -> str:
    return (ts or utc_now()).astimezone(dt.timezone.utc).strftime("%Y-%m")


def get_state_dir(override: str | Path | None = None, *, home_dir: Path | None = None) -> Path:
    if override:
        return Path(override)
    for var in ("WEB_GATEWAY_HOME", "SOHO_STATE_DIR"):
        env_dir = os.environ.get(var, "").strip()
        if env_dir:
            return Path(env_dir)
    return (home_dir or Path.home()) / ".web-gateway"


def _find_template(filename: str, *, state_dir: Path | None = None) -> Path:
    if filename == "search-routing.json":
        env_rt = os.environ.get("WEB_GATEWAY_ROUTING", "").strip()
        if env_rt and Path(env_rt).is_file():
            return Path(env_rt)
    candidates: list[Path] = []
    if state_dir is not None:
        candidates.append(Path(state_dir) / filename)
    candidates.extend(
        [
            SCRIPTS_DIR / "web_gateway_data" / "templates" / filename,
            SCRIPTS_DIR.parent / "templates" / filename,
            SCRIPTS_DIR / filename,
        ]
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"Template not found: {filename} (checked {', '.join(str(c) for c in candidates)})")


def load_routing_config(path: Path | None = None, *, state_dir: Path | None = None) -> dict[str, Any]:
    target = Path(path) if path else _find_template("search-routing.json", state_dir=state_dir)
    return json.loads(target.read_text(encoding="utf-8"))


def _mask_secret(val: str) -> str:
    if not val:
        return "<EMPTY>"
    if len(val) <= 8:
        return f"****(len:{len(val)})"
    return f"{val[:4]}****{val[-4:]}(len:{len(val)})"


def _scrub_text(text: str, secrets: list[str] | None = None) -> str:
    cleaned = re.sub(r"token=[^\s&\"']+", "token=****", text)
    for sec in secrets or []:
        if sec and len(sec) >= 8:
            cleaned = cleaned.replace(sec, "****")
    return cleaned


def load_dotenv_map(env_path: Path | None = None) -> dict[str, str]:
    target = env_path or (get_state_dir() / ".env")
    out: dict[str, str] = {}
    if not target.is_file():
        return out
    for raw_line in target.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def load_credentials(
    *,
    env_path: Path | None = None,
    dsh_cred_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    state_dir: str | Path | None = None,
    home_dir: Path | None = None,
    include_home: bool = True,
) -> dict[str, str]:
    """Load credentials read-only from .env layers, env, and optional ~/.dsh/.credentials.yaml."""
    env_map = env if env is not None else os.environ
    dotenv: dict[str, str] = {}
    if env_path is not None:
        dotenv.update(load_dotenv_map(Path(env_path)))
    else:
        candidates: list[Path] = [Path.cwd() / ".env"]
        if include_home:
            candidates.append((home_dir or Path.home()) / ".web-gateway" / ".env")
        if state_dir is not None:
            candidates.append(Path(state_dir) / ".env")
        explicit_env_file = str(env_map.get("WEB_GATEWAY_ENV") or "").strip()
        if explicit_env_file:
            candidates.append(Path(explicit_env_file))
        seen_paths: set[str] = set()
        for cand in candidates:
            try:
                key = str(cand.resolve()).lower()
            except OSError:
                key = str(cand).lower()
            if key in seen_paths:
                continue
            seen_paths.add(key)
            dotenv.update(load_dotenv_map(cand))

    creds: dict[str, str] = {}
    for k in GATEWAY_CRED_KEYS:
        val = str(env_map.get(k) or dotenv.get(k) or "").strip()
        if val:
            creds[k] = val

    if not creds.get("DEEPSEEK_API_KEY") and (dsh_cred_path is not None or include_home):
        cred_file = Path(dsh_cred_path) if dsh_cred_path is not None else ((home_dir or Path.home()) / ".dsh" / ".credentials.yaml")
        if cred_file.is_file():
            try:
                loaded = yaml.safe_load(cred_file.read_text(encoding="utf-8", errors="replace")) or {}
                refs = loaded.get("refs", {}) if isinstance(loaded, dict) else {}
                ds_key = str(refs.get("DEEPSEEK_API_KEY") or "").strip()
                if ds_key:
                    creds["DEEPSEEK_API_KEY"] = ds_key
            except Exception:
                pass
    return creds


def resolve_transport(
    url: str,
    *,
    registry_proxies_fn: Callable[[], dict[str, str]] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[urllib.request.OpenerDirector, str]:
    """4-level proxy-agnostic transport resolver (never hardcodes any proxy vendor or port)."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return urllib.request.build_opener(urllib.request.ProxyHandler({})), "local_direct"

    env_map = env if env is not None else os.environ
    explicit = ""
    for var in (
        "WEB_GATEWAY_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        candidate = str(env_map.get(var) or "").strip()
        if candidate:
            explicit = candidate
            break
    if explicit:
        return (
            urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": explicit, "https": explicit})
            ),
            "env_proxy",
        )

    reg_fn = registry_proxies_fn or getattr(urllib.request, "getproxies_registry", None)
    if callable(reg_fn):
        try:
            reg = reg_fn() or {}
            if reg.get("https") or reg.get("http"):
                return (
                    urllib.request.build_opener(urllib.request.ProxyHandler(reg)),
                    "wininet_system_proxy",
                )
        except Exception:
            pass

    install_ipv4_first_dns()
    return urllib.request.build_opener(urllib.request.ProxyHandler({})), "tun_ipv4_first"


def tcp_probe(host: str, port: int, timeout_s: float = 0.3) -> tuple[bool, float, str]:
    t0 = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True, round((time.perf_counter() - t0) * 1000, 1), ""
    except OSError as exc:
        return False, round((time.perf_counter() - t0) * 1000, 1), repr(exc)


def http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float = 15.0,
    secrets: list[str] | None = None,
    registry_proxies_fn: Callable[[], dict[str, str]] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    opener, mode = resolve_transport(url, registry_proxies_fn=registry_proxies_fn, env=env)
    req_headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AgentWebGateway/1.0"}
    if headers:
        req_headers.update(headers)
    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    t0 = time.perf_counter()
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            elapsed = round((time.perf_counter() - t0) * 1000, 1)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return {
                "ok": True,
                "status": int(resp.status),
                "latency_ms": elapsed,
                "headers": resp_headers,
                "body": raw,
                "transport_mode": mode,
                "error": "",
            }
    except urllib.error.HTTPError as exc:
        elapsed = round((time.perf_counter() - t0) * 1000, 1)
        err_body = exc.read().decode("utf-8", "replace")[:800] if exc.fp else ""
        return {
            "ok": False,
            "status": int(exc.code),
            "latency_ms": elapsed,
            "headers": {},
            "body": _scrub_text(err_body, secrets),
            "transport_mode": mode,
            "error": _scrub_text(f"HTTPError {exc.code}: {err_body[:240]}", secrets),
        }
    except Exception as exc:  # noqa: BLE001
        elapsed = round((time.perf_counter() - t0) * 1000, 1)
        return {
            "ok": False,
            "status": 0,
            "latency_ms": elapsed,
            "headers": {},
            "body": "",
            "transport_mode": mode,
            "error": _scrub_text(repr(exc), secrets),
        }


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


class _MarkdownHTMLParser(HTMLParser):
    """Pure-stdlib HTML-to-Markdown converter preserving headings, lists, links, and tables."""

    def __init__(self, base_url: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title = ""
        self._in_title = False
        self._chunks: list[str] = []
        self._tag_stack: list[str] = []
        self._skip_stack: list[tuple[int, str]] = []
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
        t = tag.lower()
        attrs_map = {k.lower(): (v or "") for k, v in attrs}
        if t not in VOID_HTML_TAGS:
            self._tag_stack.append(t)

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
    # Strip <script>/<style>/<svg> before scanning so JS assets/CSS hashes never pollute contacts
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

    # Prefer row context when inside <tr><td>...</td><td><a href=...>Visit</a></td></tr>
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


def slice_markdown(full_md: str, *, max_chars: int = 12000, offset: int = 0) -> tuple[str, bool, int | None]:
    safe_offset = max(0, int(offset))
    safe_max = max(100, int(max_chars))
    chunk = full_md[safe_offset : safe_offset + safe_max]
    truncated = (safe_offset + safe_max) < len(full_md)
    next_offset = (safe_offset + safe_max) if truncated else None
    return chunk, truncated, next_offset


def _parse_mcp_body(body: str) -> dict[str, Any]:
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


def _safe_json_loads(body: str, provider: str) -> tuple[dict[str, Any] | None, str]:
    try:
        parsed = json.loads(body)
        if not isinstance(parsed, dict):
            return None, f"{provider} returned non-object JSON"
        return parsed, ""
    except json.JSONDecodeError as exc:
        return None, f"{provider} invalid JSON: {exc}"


def _strip_untrusted_markers(text: str) -> str:
    cleaned = text
    m_begin = re.search(r"=====UNTRUSTED_[0-9a-f]+_BEGIN=====", cleaned)
    if m_begin:
        cleaned = cleaned[m_begin.end() :].strip()
    m_end = re.search(r"=====UNTRUSTED_[0-9a-f]+_END=====", cleaned)
    if m_end:
        cleaned = cleaned[: m_end.start()].strip()
    return cleaned


class WebGateway:
    """Unified search/extraction gateway with SQLite cache, circuit breaker, budgets, and adapters."""

    def __init__(
        self,
        *,
        state_dir: str | Path | None = None,
        db_path: str | Path | None = None,
        config: dict[str, Any] | None = None,
        routing_path: str | Path | None = None,
        creds: dict[str, str] | None = None,
        http_fn: Callable[..., dict[str, Any]] | None = None,
        tcp_probe_fn: Callable[[str, int, float], tuple[bool, float, str]] | None = None,
        now_fn: Callable[[], dt.datetime] | None = None,
    ) -> None:
        self.state_dir = get_state_dir(state_dir)
        self.db_path = Path(db_path) if db_path else (self.state_dir / "web_gateway.db")
        self.config = config if config is not None else load_routing_config(Path(routing_path) if routing_path else None, state_dir=self.state_dir)
        self.creds = creds if creds is not None else load_credentials(state_dir=self.state_dir)
        self._secrets = [v for k, v in self.creds.items() if k != "FIRECRAWL_CREDITS_REMAINING" and v]
        self._http_fn = http_fn or http_request
        self._tcp_probe_fn = tcp_probe_fn or tcp_probe
        self._now_fn = now_fn or utc_now
        self._bd_session_id = ""
        self._bd_req_id = 0
        self._init_db()

    @contextmanager
    def _connect(self) -> Any:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cache_entries (
                    cache_key TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    url_or_query TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS provider_usage (
                    month_utc TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    calls_ok INTEGER NOT NULL DEFAULT 0,
                    calls_fail INTEGER NOT NULL DEFAULT 0,
                    credits_used REAL NOT NULL DEFAULT 0.0,
                    rmb_used REAL NOT NULL DEFAULT 0.0,
                    cache_hits INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (month_utc, provider)
                );
                CREATE TABLE IF NOT EXISTS provider_health (
                    provider TEXT PRIMARY KEY,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    cooldown_until_utc TEXT NOT NULL DEFAULT ''
                );
                """
            )

    @staticmethod
    def _make_cache_key(kind: str, canonical_payload: dict[str, Any]) -> str:
        raw = json.dumps({"kind": kind, **canonical_payload}, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _cache_get(self, cache_key: str) -> tuple[dict[str, Any], str] | None:
        now_dt = self._now_fn()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT provider, payload_json, expires_at_utc FROM cache_entries WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            exp = parse_utc(row["expires_at_utc"])
            if exp is None or exp <= now_dt:
                return None
            return json.loads(row["payload_json"]), str(row["provider"])

    def _cache_put(self, cache_key: str, kind: str, url_or_query: str, provider: str, payload: dict[str, Any], ttl_days: int) -> None:
        now_dt = self._now_fn()
        exp_dt = now_dt + dt.timedelta(days=max(1, int(ttl_days)))
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cache_entries(cache_key, kind, url_or_query, provider, payload_json, created_at_utc, expires_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    provider = excluded.provider,
                    payload_json = excluded.payload_json,
                    created_at_utc = excluded.created_at_utc,
                    expires_at_utc = excluded.expires_at_utc
                """,
                (
                    cache_key,
                    kind,
                    url_or_query[:500],
                    provider,
                    json.dumps(payload, ensure_ascii=False),
                    format_utc(now_dt),
                    format_utc(exp_dt),
                ),
            )

    def _record_usage(
        self,
        provider: str,
        *,
        ok: bool = False,
        fail: bool = False,
        credits: float = 0.0,
        rmb: float = 0.0,
        cache_hit: bool = False,
    ) -> None:
        m_key = month_key_utc(self._now_fn())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO provider_usage(month_utc, provider, calls_ok, calls_fail, credits_used, rmb_used, cache_hits)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(month_utc, provider) DO UPDATE SET
                    calls_ok = provider_usage.calls_ok + excluded.calls_ok,
                    calls_fail = provider_usage.calls_fail + excluded.calls_fail,
                    credits_used = ROUND(provider_usage.credits_used + excluded.credits_used, 6),
                    rmb_used = ROUND(provider_usage.rmb_used + excluded.rmb_used, 6),
                    cache_hits = provider_usage.cache_hits + excluded.cache_hits
                """,
                (m_key, provider, 1 if ok else 0, 1 if fail else 0, float(credits), float(rmb), 1 if cache_hit else 0),
            )

    def _get_breaker_cooldown(self, provider: str) -> str | None:
        now_dt = self._now_fn()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT consecutive_failures, cooldown_until_utc FROM provider_health WHERE provider = ?",
                (provider,),
            ).fetchone()
            if not row:
                return None
            until = parse_utc(row["cooldown_until_utc"])
            if until and until > now_dt:
                return str(row["cooldown_until_utc"])
            return None

    def _record_health(self, provider: str, *, ok: bool, error: str = "") -> None:
        cb_cfg = self.config.get("circuit_breaker", {})
        threshold = int(cb_cfg.get("failure_threshold", 3))
        cooldown_s = int(cb_cfg.get("cooldown_seconds", 600))
        now_dt = self._now_fn()
        with self._connect() as conn:
            if ok:
                conn.execute(
                    """
                    INSERT INTO provider_health(provider, consecutive_failures, last_error, cooldown_until_utc)
                    VALUES (?, 0, '', '')
                    ON CONFLICT(provider) DO UPDATE SET
                        consecutive_failures = 0,
                        last_error = '',
                        cooldown_until_utc = ''
                    """,
                    (provider,),
                )
                return
            row = conn.execute(
                "SELECT consecutive_failures FROM provider_health WHERE provider = ?",
                (provider,),
            ).fetchone()
            prev = int(row["consecutive_failures"]) if row else 0
            nxt = prev + 1
            until_str = format_utc(now_dt + dt.timedelta(seconds=cooldown_s)) if nxt >= threshold else ""
            conn.execute(
                """
                INSERT INTO provider_health(provider, consecutive_failures, last_error, cooldown_until_utc)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(provider) DO UPDATE SET
                    consecutive_failures = excluded.consecutive_failures,
                    last_error = excluded.last_error,
                    cooldown_until_utc = excluded.cooldown_until_utc
                """,
                (provider, nxt, _scrub_text(error, self._secrets)[:400], until_str),
            )

    def _monthly_usage_map(self, month_utc: str | None = None) -> dict[str, dict[str, Any]]:
        target_m = month_utc or month_key_utc(self._now_fn())
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT provider, calls_ok, calls_fail, credits_used, rmb_used, cache_hits FROM provider_usage WHERE month_utc = ?",
                (target_m,),
            ).fetchall()
            return {
                str(r["provider"]): {
                    "calls_ok": int(r["calls_ok"]),
                    "calls_fail": int(r["calls_fail"]),
                    "credits_used": float(r["credits_used"]),
                    "rmb_used": float(r["rmb_used"]),
                    "cache_hits": int(r["cache_hits"]),
                }
                for r in rows
            }

    def _deepseek_rmb_used(self, month_utc: str | None = None) -> float:
        usage = self._monthly_usage_map(month_utc)
        return round(
            sum(float(usage.get(k, {}).get("rmb_used", 0.0)) for k in ("deepseek", "deepseek_fetch")),
            4,
        )

    def _firecrawl_remaining(self, month_utc: str | None = None) -> float:
        budgets = self.config.get("budgets", {})
        allowance = float(budgets.get("firecrawl_monthly_allowance", 1000))
        usage = self._monthly_usage_map(month_utc)
        used = sum(
            float(usage.get(k, {}).get("credits_used", 0.0))
            for k in ("firecrawl_scrape", "firecrawl_map", "firecrawl_branding")
        )
        baseline = self.creds.get("FIRECRAWL_CREDITS_REMAINING", "").strip()
        if baseline:
            try:
                return max(0.0, float(baseline) - used)
            except ValueError:
                pass
        return max(0.0, allowance - used)

    def _http_call(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        return self._http_fn(
            url,
            method=method,
            headers=headers,
            json_body=json_body,
            timeout=timeout,
            secrets=self._secrets,
        )

    # ---- Search Adapters ----

    def _search_searxng(self, query: str, *, intent: str, limit: int) -> dict[str, Any]:
        net_cfg = self.config.get("network", {})
        base = str(net_cfg.get("searxng_url") or "http://127.0.0.1:8888").rstrip("/")
        parsed = urllib.parse.urlparse(base)
        host = parsed.hostname or "127.0.0.1"
        port = int(parsed.port or (443 if parsed.scheme == "https" else 80))
        probe_s = max(0.05, float(net_cfg.get("searxng_probe_timeout_ms", 300)) / 1000.0)
        ok_tcp, _, tcp_err = self._tcp_probe_fn(host, port, probe_s)
        if not ok_tcp:
            return {"ok": False, "skipped": "wsl_offline", "items": [], "error": f"SearXNG offline ({tcp_err})"}

        lang = "zh" if intent == "zh_supply" else "en"
        qs = urllib.parse.urlencode({"q": query, "format": "json", "language": lang})
        timeout = float(net_cfg.get("default_timeout_seconds", 15.0))
        res = self._http_call(f"{base}/search?{qs}", method="GET", timeout=timeout)
        if not res["ok"]:
            return {"ok": False, "items": [], "error": res.get("error", "searxng HTTP error")}
        data, jerr = _safe_json_loads(res["body"], "searxng")
        if data is None:
            return {"ok": False, "items": [], "error": jerr}
        raw_items = data.get("results", []) or []
        items = [
            {
                "rank": i + 1,
                "title": str(it.get("title") or ""),
                "url": str(it.get("url") or ""),
                "domain": extract_domain(str(it.get("url") or "")),
                "snippet": str(it.get("content") or "")[:320],
                "engines": it.get("engines") or [],
            }
            for i, it in enumerate(raw_items[:limit])
            if it.get("url")
        ]
        return {"ok": bool(items), "items": items, "credits": 0.0, "rmb": 0.0, "error": "" if items else "empty results"}

    def _search_exa(self, query: str, *, similar_url: str | None = None, limit: int = 10) -> dict[str, Any]:
        key = self.creds.get("EXA_API_KEY", "").strip()
        if not key:
            return {"ok": False, "skipped": "missing_key", "items": [], "error": "EXA_API_KEY missing"}
        timeout = float(self.config.get("network", {}).get("default_timeout_seconds", 15.0))
        if similar_url:
            endpoint = "https://api.exa.ai/findSimilar"
            payload: dict[str, Any] = {"url": similar_url, "numResults": min(limit, 20), "excludeSourceDomain": True}
        else:
            endpoint = "https://api.exa.ai/search"
            payload = {"query": query, "numResults": min(limit, 20)}
        res = self._http_call(endpoint, method="POST", headers={"x-api-key": key}, json_body=payload, timeout=timeout)
        if not res["ok"]:
            return {"ok": False, "items": [], "error": res.get("error", "exa error")}
        data, jerr = _safe_json_loads(res["body"], "exa")
        if data is None:
            return {"ok": False, "items": [], "error": jerr}
        raw_items = data.get("results", []) or []
        items = [
            {
                "rank": i + 1,
                "title": str(it.get("title") or ""),
                "url": str(it.get("url") or ""),
                "domain": extract_domain(str(it.get("url") or "")),
                "snippet": str(it.get("text") or "")[:320],
            }
            for i, it in enumerate(raw_items[:limit])
            if it.get("url")
        ]
        return {"ok": bool(items), "items": items, "credits": 1.0 if items else 0.0, "rmb": 0.0, "error": "" if items else "empty results"}

    def _search_tavily(self, query: str, *, limit: int = 10) -> dict[str, Any]:
        key = self.creds.get("TAVILY_API_KEY", "").strip()
        if not key:
            return {"ok": False, "skipped": "missing_key", "items": [], "error": "TAVILY_API_KEY missing"}
        timeout = float(self.config.get("network", {}).get("default_timeout_seconds", 15.0))
        res = self._http_call(
            "https://api.tavily.com/search",
            method="POST",
            json_body={"api_key": key, "query": query, "max_results": min(limit, 15), "search_depth": "basic"},
            timeout=timeout,
        )
        if not res["ok"]:
            return {"ok": False, "items": [], "error": res.get("error", "tavily error")}
        data, jerr = _safe_json_loads(res["body"], "tavily")
        if data is None:
            return {"ok": False, "items": [], "error": jerr}
        raw_items = data.get("results", []) or []
        items = [
            {
                "rank": i + 1,
                "title": str(it.get("title") or ""),
                "url": str(it.get("url") or ""),
                "domain": extract_domain(str(it.get("url") or "")),
                "snippet": str(it.get("content") or "")[:320],
                "score": it.get("score"),
            }
            for i, it in enumerate(raw_items[:limit])
            if it.get("url")
        ]
        return {"ok": bool(items), "items": items, "credits": 1.0 if items else 0.0, "rmb": 0.0, "error": "" if items else "empty results"}

    def _search_deepseek(self, query: str, *, limit: int = 10) -> dict[str, Any]:
        key = self.creds.get("DEEPSEEK_API_KEY", "").strip()
        if not key:
            return {"ok": False, "skipped": "missing_key", "items": [], "error": "DEEPSEEK_API_KEY missing"}
        budgets = self.config.get("budgets", {})
        cap = float(budgets.get("deepseek_monthly_rmb_cap", 20.0))
        cost = float(budgets.get("deepseek_search_cost_rmb", 0.005))
        if self._deepseek_rmb_used() >= cap:
            return {"ok": False, "blocked": "deepseek_rmb_cap_reached", "items": [], "error": f"DeepSeek monthly cap ¥{cap:.2f} reached"}
        timeout = float(self.config.get("network", {}).get("default_timeout_seconds", 15.0))
        # Official DeepSeek query max length is 128 Unicode characters
        q_trim = query.strip()[:128]
        res = self._http_call(
            "https://api.deepseek.com/v1/tools/search",
            method="POST",
            headers={"Authorization": f"Bearer {key}"},
            json_body={"query": q_trim, "count": max(1, min(limit, 50)), "need_content": False},
            timeout=timeout,
        )
        if not res["ok"]:
            return {"ok": False, "items": [], "error": res.get("error", "deepseek search error")}
        data, jerr = _safe_json_loads(res["body"], "deepseek")
        if data is None:
            return {"ok": False, "items": [], "error": jerr}
        raw_items = data.get("results", []) or []
        items = [
            {
                "rank": i + 1,
                "title": str(it.get("title") or ""),
                "url": str(it.get("url") or ""),
                "domain": extract_domain(str(it.get("url") or "")),
                "snippet": str(it.get("snippet") or it.get("summary") or "")[:320],
                "rerank_score": it.get("rerank_score"),
                "authority": it.get("authority"),
            }
            for i, it in enumerate(raw_items[:limit])
            if it.get("url")
        ]
        # DeepSeek charges only on HTTP 200 with non-empty results
        billed = cost if items else 0.0
        return {"ok": bool(items), "items": items, "credits": 0.0, "rmb": billed, "error": "" if items else "empty results"}

    # ---- Fetch Adapters ----

    def _fetch_python_l1(self, url: str) -> dict[str, Any]:
        timeout = float(self.config.get("network", {}).get("default_timeout_seconds", 15.0))
        res = self._http_call(url, method="GET", timeout=timeout)
        if not res["ok"]:
            return {
                "ok": False,
                "status": res["status"],
                "raw_html": res.get("body", ""),
                "is_markdown": False,
                "credits": 0.0,
                "rmb": 0.0,
                "error": res.get("error", "python_l1 failed"),
            }
        return {"ok": True, "status": res["status"], "raw_html": res["body"], "is_markdown": False, "credits": 0.0, "rmb": 0.0, "error": ""}

    def _fetch_jina_l2(self, url: str) -> dict[str, Any]:
        timeout = float(self.config.get("network", {}).get("default_timeout_seconds", 15.0))
        res = self._http_call(f"https://r.jina.ai/{url}", method="GET", timeout=timeout)
        if not res["ok"]:
            return {"ok": False, "status": res["status"], "raw_html": "", "is_markdown": True, "credits": 0.0, "rmb": 0.0, "error": res.get("error", "jina failed")}
        return {"ok": True, "status": res["status"], "raw_html": res["body"], "is_markdown": True, "credits": 0.0, "rmb": 0.0, "error": ""}

    def _fetch_brightdata_l4(self, url: str) -> dict[str, Any]:
        token = self.creds.get("BRIGHTDATA_API_TOKEN", "").strip()
        if not token:
            return {"ok": False, "skipped": "missing_key", "status": 0, "raw_html": "", "is_markdown": True, "error": "BRIGHTDATA_API_TOKEN missing"}
        mcp_url = f"https://mcp.brightdata.com/mcp?token={token}"
        timeout = float(self.config.get("network", {}).get("fetch_l4_timeout_seconds", 30.0))
        if not self._bd_session_id:
            self._bd_req_id += 1
            init_res = self._http_call(
                mcp_url,
                method="POST",
                headers={"Accept": "application/json, text/event-stream"},
                json_body={
                    "jsonrpc": "2.0",
                    "id": self._bd_req_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "agent-web-gateway", "version": "1.0"},
                    },
                },
                timeout=min(timeout, 15.0),
            )
            if not init_res["ok"]:
                return {"ok": False, "status": init_res["status"], "raw_html": "", "is_markdown": True, "error": init_res.get("error", "brightdata init error")}
            self._bd_session_id = str((init_res.get("headers") or {}).get("mcp-session-id") or "")

        self._bd_req_id += 1
        call_headers = {"Accept": "application/json, text/event-stream"}
        if self._bd_session_id:
            call_headers["Mcp-Session-Id"] = self._bd_session_id
        call_res = self._http_call(
            mcp_url,
            method="POST",
            headers=call_headers,
            json_body={
                "jsonrpc": "2.0",
                "id": self._bd_req_id,
                "method": "tools/call",
                "params": {"name": "web_fetch", "arguments": {"url": url}},
            },
            timeout=timeout,
        )
        if not call_res["ok"]:
            return {"ok": False, "status": call_res["status"], "raw_html": "", "is_markdown": True, "error": call_res.get("error", "brightdata fetch error")}
        try:
            msg = _parse_mcp_body(call_res["body"])
        except (ValueError, json.JSONDecodeError) as exc:
            return {"ok": False, "status": call_res["status"], "raw_html": "", "is_markdown": True, "error": f"brightdata invalid MCP body: {exc}"}
        result = msg.get("result", {})
        is_err = bool(result.get("isError"))
        contents = result.get("content", []) or []
        raw_text = _strip_untrusted_markers("\n".join(c.get("text", "") for c in contents if isinstance(c, dict)))
        if is_err:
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

    def _fetch_deepseek(self, url: str) -> dict[str, Any]:
        key = self.creds.get("DEEPSEEK_API_KEY", "").strip()
        if not key:
            return {"ok": False, "skipped": "missing_key", "status": 0, "raw_html": "", "is_markdown": True, "error": "DEEPSEEK_API_KEY missing"}
        budgets = self.config.get("budgets", {})
        cap = float(budgets.get("deepseek_monthly_rmb_cap", 20.0))
        cost = float(budgets.get("deepseek_fetch_cost_rmb", 0.005))
        if self._deepseek_rmb_used() >= cap:
            return {"ok": False, "blocked": "deepseek_rmb_cap_reached", "status": 0, "raw_html": "", "is_markdown": True, "error": f"DeepSeek monthly cap ¥{cap:.2f} reached"}
        timeout = float(self.config.get("network", {}).get("default_timeout_seconds", 15.0))
        res = self._http_call(
            "https://api.deepseek.com/v1/tools/fetch",
            method="POST",
            headers={"Authorization": f"Bearer {key}"},
            json_body={"url": url},
            timeout=timeout,
        )
        if not res["ok"]:
            return {"ok": False, "status": res["status"], "raw_html": "", "is_markdown": True, "credits": 0.0, "rmb": 0.0, "error": res.get("error", "deepseek fetch error")}
        data, jerr = _safe_json_loads(res["body"], "deepseek_fetch")
        if data is None:
            return {"ok": False, "status": res["status"], "raw_html": "", "is_markdown": True, "credits": 0.0, "rmb": 0.0, "error": jerr}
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

    def _fetch_firecrawl_l4(self, url: str) -> dict[str, Any]:
        budgets = self.config.get("budgets", {})
        floor = float(budgets.get("firecrawl_reserve_floor_credits", 200))
        remaining = self._firecrawl_remaining()
        if remaining <= floor:
            return {
                "ok": False,
                "blocked": "firecrawl_reserve_floor",
                "status": 0,
                "raw_html": "",
                "is_markdown": True,
                "error": f"Firecrawl remaining ({remaining:.0f}) <= reserve floor ({floor:.0f})",
            }
        key = self.creds.get("FIRECRAWL_API_KEY", "").strip()
        if not key:
            return {"ok": False, "skipped": "missing_key", "status": 0, "raw_html": "", "is_markdown": True, "error": "FIRECRAWL_API_KEY missing"}
        timeout = float(self.config.get("network", {}).get("fetch_l4_timeout_seconds", 30.0))
        res = self._http_call(
            "https://api.firecrawl.dev/v1/scrape",
            method="POST",
            headers={"Authorization": f"Bearer {key}"},
            json_body={"url": url, "formats": ["markdown"]},
            timeout=timeout,
        )
        if not res["ok"]:
            return {"ok": False, "status": res["status"], "raw_html": "", "is_markdown": True, "error": res.get("error", "firecrawl scrape error")}
        data, jerr = _safe_json_loads(res["body"], "firecrawl_scrape")
        if data is None:
            return {"ok": False, "status": res["status"], "raw_html": "", "is_markdown": True, "error": jerr}
        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        md = str((inner or {}).get("markdown") or "")
        title = str(((inner or {}).get("metadata") or {}).get("title") or "")
        return {"ok": bool(md.strip()), "status": 200, "raw_html": md, "title": title, "is_markdown": True, "credits": 1.0 if md.strip() else 0.0, "rmb": 0.0, "error": "" if md.strip() else "empty markdown"}

    def _fetch_firecrawl_branding(self, url: str) -> dict[str, Any]:
        budgets = self.config.get("budgets", {})
        floor = float(budgets.get("firecrawl_reserve_floor_credits", 200))
        remaining = self._firecrawl_remaining()
        if remaining <= floor:
            return {
                "ok": False,
                "blocked": "firecrawl_reserve_floor",
                "status": 0,
                "branding": {},
                "raw_html": "",
                "error": f"Firecrawl remaining ({remaining:.0f}) <= reserve floor ({floor:.0f})",
            }
        key = self.creds.get("FIRECRAWL_API_KEY", "").strip()
        if not key:
            return {"ok": False, "skipped": "missing_key", "status": 0, "branding": {}, "raw_html": "", "error": "FIRECRAWL_API_KEY missing"}
        timeout = float(self.config.get("network", {}).get("fetch_l4_timeout_seconds", 30.0))
        res = self._http_call(
            "https://api.firecrawl.dev/v1/scrape",
            method="POST",
            headers={"Authorization": f"Bearer {key}"},
            json_body={"url": url, "formats": ["branding", "markdown"]},
            timeout=timeout,
        )
        if not res["ok"]:
            return {"ok": False, "status": res["status"], "branding": {}, "raw_html": "", "error": res.get("error", "firecrawl branding error")}
        data, jerr = _safe_json_loads(res["body"], "firecrawl_branding")
        if data is None:
            return {"ok": False, "status": res["status"], "branding": {}, "raw_html": "", "error": jerr}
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
            "credits": 1.0 if ok else 0.0,
            "rmb": 0.0,
            "error": "" if ok else "empty branding payload",
        }

    def _map_local_zero_cost(self, url: str, *, search: str = "", limit: int = 50) -> dict[str, Any]:
        parsed = urllib.parse.urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        base_dom = extract_domain(url)
        timeout = min(10.0, float(self.config.get("network", {}).get("default_timeout_seconds", 15.0)))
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

        # 1. robots.txt + sitemap.xml (free)
        sitemap_urls: list[str] = []
        rob = self._http_call(f"{origin}/robots.txt", method="GET", timeout=min(5.0, timeout))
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
            sm_res = self._http_call(sm_url, method="GET", timeout=min(8.0, timeout))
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

        # 2. Homepage internal links via python_l1 (free)
        page = self._fetch_python_l1(url)
        if page.get("ok") and page.get("raw_html"):
            raw_html = str(page["raw_html"])
            flags = detect_quality_flags(raw_html, raw_html, status=int(page.get("status", 200)), is_markdown=False)
            if not any(f in ("is_cf_challenge", "is_blocked", "http_403", "http_429") for f in flags):
                before = len(found)
                for m in re.finditer(r'href=["\']([^"\']+)["\']', raw_html, re.I):
                    _add(m.group(1))
                if len(found) > before:
                    sources.append("homepage_links")

        terms = [t.lower() for t in re.split(r"\s+", search.strip()) if t]
        if terms:
            filtered = [u for u in found if all(t in u.lower() for t in terms)]
        else:
            filtered = found

        return {
            "ok": bool(filtered),
            "urls": filtered[:limit],
            "total_discovered": len(filtered),
            "sources": sources,
            "credits": 0.0,
            "error": "" if filtered else "no matching urls from sitemap/homepage",
        }

    def _map_firecrawl(self, url: str, *, search: str = "", limit: int = 50) -> dict[str, Any]:
        budgets = self.config.get("budgets", {})
        floor = float(budgets.get("firecrawl_reserve_floor_credits", 200))
        remaining = self._firecrawl_remaining()
        if remaining <= floor:
            return {
                "ok": False,
                "blocked": "firecrawl_reserve_floor",
                "urls": [],
                "error": f"Firecrawl remaining ({remaining:.0f}) <= reserve floor ({floor:.0f})",
            }
        key = self.creds.get("FIRECRAWL_API_KEY", "").strip()
        if not key:
            return {"ok": False, "skipped": "missing_key", "urls": [], "error": "FIRECRAWL_API_KEY missing"}
        timeout = float(self.config.get("network", {}).get("fetch_l4_timeout_seconds", 30.0))
        payload: dict[str, Any] = {"url": url, "limit": max(1, min(limit, 500))}
        if search.strip():
            payload["search"] = search.strip()
        res = self._http_call(
            "https://api.firecrawl.dev/v1/map",
            method="POST",
            headers={"Authorization": f"Bearer {key}"},
            json_body=payload,
            timeout=timeout,
        )
        if not res["ok"]:
            return {"ok": False, "urls": [], "error": res.get("error", "firecrawl map error")}
        data, jerr = _safe_json_loads(res["body"], "firecrawl_map")
        if data is None:
            return {"ok": False, "urls": [], "error": jerr}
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
            "urls": urls[:limit],
            "total_discovered": len(urls),
            "credits": 1.0 if ok else 0.0,
            "error": "" if ok else "empty links from firecrawl map",
        }

    # ---- Public 5-Tool Contract ----

    def web_search(
        self,
        query: str,
        *,
        intent: str = "google_serp",
        market: str = "UK",
        limit: int = 10,
        fresh: bool = False,
    ) -> dict[str, Any]:
        q_clean = str(query or "").strip()
        if not q_clean:
            return {"ok": False, "provider_used": "", "cache_hit": False, "items": [], "error": "empty query"}
        safe_limit = max(1, min(int(limit), 20))
        routes_cfg = self.config.get("search_routes", {})
        route = list(routes_cfg.get(intent) or routes_cfg.get("general") or ["tavily", "deepseek"])

        cache_key = self._make_cache_key("search", {"q": q_clean.lower(), "intent": intent, "market": market.upper(), "limit": safe_limit})
        if not fresh:
            hit = self._cache_get(cache_key)
            if hit is not None:
                payload, provider = hit
                self._record_usage(provider, cache_hit=True)
                return {**payload, "provider_used": provider, "cache_hit": True, "cost_estimate": {"credits": 0.0, "rmb": 0.0}}

        attempts: list[dict[str, Any]] = []
        ttl_days = int((self.config.get("cache_ttl_days") or {}).get("search", 7))

        for provider in route:
            cooldown = self._get_breaker_cooldown(provider)
            if cooldown:
                attempts.append({"provider": provider, "skipped": "circuit_breaker", "cooldown_until_utc": cooldown})
                continue

            if provider == "searxng":
                out = self._search_searxng(q_clean, intent=intent, limit=safe_limit)
            elif provider == "exa":
                out = self._search_exa(q_clean, limit=safe_limit)
            elif provider == "exa_similar":
                seed_url = q_clean if q_clean.startswith(("http://", "https://")) else f"https://{q_clean}"
                out = self._search_exa(q_clean, similar_url=seed_url, limit=safe_limit)
            elif provider == "tavily":
                out = self._search_tavily(q_clean, limit=safe_limit)
            elif provider == "deepseek":
                out = self._search_deepseek(q_clean, limit=safe_limit)
            else:
                attempts.append({"provider": provider, "skipped": "unknown_provider"})
                continue

            if out.get("skipped") or out.get("blocked"):
                attempts.append({k: v for k, v in out.items() if k in ("skipped", "blocked", "error")} | {"provider": provider})
                continue

            if out.get("ok") and out.get("items"):
                credits = float(out.get("credits", 0.0))
                rmb = float(out.get("rmb", 0.0))
                self._record_health(provider, ok=True)
                self._record_usage(provider, ok=True, credits=credits, rmb=rmb)
                payload = {
                    "ok": True,
                    "intent": intent,
                    "market": market.upper(),
                    "query": q_clean,
                    "items": out["items"],
                    "quality_flags": [],
                    "attempts": attempts + [{"provider": provider, "ok": True, "count": len(out["items"])}],
                }
                self._cache_put(cache_key, "search", q_clean, provider, payload, ttl_days)
                return {**payload, "provider_used": provider, "cache_hit": False, "cost_estimate": {"credits": credits, "rmb": rmb}}

            err_msg = str(out.get("error") or "empty or failed")
            self._record_health(provider, ok=False, error=err_msg)
            self._record_usage(provider, fail=True)
            attempts.append({"provider": provider, "ok": False, "error": err_msg})

        return {
            "ok": False,
            "provider_used": "",
            "cache_hit": False,
            "cost_estimate": {"credits": 0.0, "rmb": 0.0},
            "quality_flags": ["all_providers_failed"],
            "items": [],
            "attempts": attempts,
            "error": "all search providers failed or skipped",
        }

    def web_maps_search(self, query: str, *, market: str = "UK", limit: int = 20) -> dict[str, Any]:
        """Route Google Maps queries to ephemeral read-only TaskSpace without burning paid credits."""
        q_clean = str(query or "").strip()
        if not q_clean:
            return {"ok": False, "needs_browser": False, "items": [], "error": "empty query"}
        encoded = urllib.parse.quote_plus(f"{q_clean} {market}".strip() if market and market.upper() not in q_clean.upper() else q_clean)
        maps_url = f"https://www.google.com/maps/search/{encoded}"
        return {
            "ok": True,
            "provider_used": "browser_handoff",
            "cache_hit": False,
            "cost_estimate": {"credits": 0.0, "rmb": 0.0},
            "needs_browser": True,
            "recommended_action": "ephemeral_readonly_taskspace",
            "maps_url": maps_url,
            "market": market.upper(),
            "limit": max(1, min(int(limit), 50)),
            "items": [],
            "notes": "SerpApi shelved on +86 SMS verification; use an ephemeral read-only browser TaskSpace to inspect maps_url cleanly.",
        }

    def web_fetch(
        self,
        url: str,
        *,
        mode: str = "auto",
        max_chars: int = 12000,
        offset: int = 0,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        norm_url = normalize_url(url)
        if not norm_url:
            return {"ok": False, "provider_used": "", "cache_hit": False, "markdown": "", "error": "invalid url"}

        safe_mode = mode if mode in ("auto", "markdown", "contacts", "directory", "branding") else "auto"
        routes_cfg = self.config.get("fetch_routes", {})
        route = list(routes_cfg.get(safe_mode) or routes_cfg.get("auto") or ["python_l1", "jina_l2", "brightdata_fetch"])

        cache_key = self._make_cache_key("fetch", {"url": norm_url, "mode": safe_mode})
        if not force_refresh:
            hit = self._cache_get(cache_key)
            if hit is not None:
                cached, provider = hit
                self._record_usage(provider, cache_hit=True)
                full_md = str(cached.get("full_markdown") or "")
                chunk, truncated, next_offset = slice_markdown(full_md, max_chars=max_chars, offset=offset)
                resp_cached: dict[str, Any] = {
                    "ok": True,
                    "provider_used": provider,
                    "cache_hit": True,
                    "status_code": 200,
                    "dead_site": False,
                    "cost_estimate": {"credits": 0.0, "rmb": 0.0},
                    "quality_flags": cached.get("quality_flags", []),
                    "needs_browser": False,
                    "truncated": truncated,
                    "next_offset": next_offset,
                    "total_chars": len(full_md),
                    "title": cached.get("title", ""),
                    "markdown": chunk,
                    "contacts": cached.get("contacts", {}),
                    "items": cached.get("items", []),
                    "attempts": [{"provider": "sqlite_cache", "ok": True}],
                }
                if safe_mode == "branding":
                    resp_cached["branding"] = cached.get("branding", {})
                return resp_cached

        if safe_mode == "branding":
            ttl_days = int((self.config.get("cache_ttl_days") or {}).get("fetch", 14))
            cooldown = self._get_breaker_cooldown("firecrawl_branding")
            if cooldown:
                return {
                    "ok": False,
                    "provider_used": "",
                    "cache_hit": False,
                    "branding": {},
                    "markdown": "",
                    "attempts": [{"provider": "firecrawl_branding", "skipped": "circuit_breaker", "cooldown_until_utc": cooldown}],
                    "error": f"firecrawl_branding circuit breaker active until {cooldown}",
                }
            raw_out = self._fetch_firecrawl_branding(norm_url)
            if raw_out.get("blocked") or raw_out.get("skipped"):
                return {
                    "ok": False,
                    "provider_used": "",
                    "cache_hit": False,
                    "branding": {},
                    "markdown": "",
                    "blocked": raw_out.get("blocked", ""),
                    "attempts": [{k: v for k, v in raw_out.items() if k in ("skipped", "blocked", "error")} | {"provider": "firecrawl_branding"}],
                    "error": str(raw_out.get("error") or "branding skipped/blocked"),
                }
            if not raw_out.get("ok"):
                err_msg = str(raw_out.get("error") or "branding fetch failed")
                self._record_health("firecrawl_branding", ok=False, error=err_msg)
                self._record_usage("firecrawl_branding", fail=True)
                return {
                    "ok": False,
                    "provider_used": "",
                    "cache_hit": False,
                    "branding": {},
                    "markdown": "",
                    "attempts": [{"provider": "firecrawl_branding", "ok": False, "error": err_msg}],
                    "error": err_msg,
                }
            credits = float(raw_out.get("credits", 1.0))
            full_md = str(raw_out.get("raw_html") or "")
            title = str(raw_out.get("title") or "")
            branding = raw_out.get("branding") or {}
            self._record_health("firecrawl_branding", ok=True)
            self._record_usage("firecrawl_branding", ok=True, credits=credits, rmb=0.0)
            self._cache_put(
                cache_key,
                "fetch",
                norm_url,
                "firecrawl_branding",
                {"title": title, "full_markdown": full_md, "branding": branding, "contacts": {}, "items": [], "quality_flags": []},
                ttl_days,
            )
            chunk, truncated, next_offset = slice_markdown(full_md, max_chars=max_chars, offset=offset)
            return {
                "ok": True,
                "provider_used": "firecrawl_branding",
                "cache_hit": False,
                "status_code": 200,
                "dead_site": False,
                "cost_estimate": {"credits": credits, "rmb": 0.0},
                "quality_flags": [],
                "needs_browser": False,
                "truncated": truncated,
                "next_offset": next_offset,
                "total_chars": len(full_md),
                "title": title,
                "branding": branding,
                "markdown": chunk,
                "contacts": {},
                "items": [],
                "attempts": [{"provider": "firecrawl_branding", "ok": True}],
            }

        attempts: list[dict[str, Any]] = []
        ttl_key = "directory" if safe_mode == "directory" else "fetch"
        ttl_days = int((self.config.get("cache_ttl_days") or {}).get(ttl_key, 14))
        last_flags: list[str] = []

        for provider in route:
            cooldown = self._get_breaker_cooldown(provider)
            if cooldown:
                attempts.append({"provider": provider, "skipped": "circuit_breaker", "cooldown_until_utc": cooldown})
                continue

            if provider == "python_l1":
                raw_out = self._fetch_python_l1(norm_url)
            elif provider == "jina_l2":
                raw_out = self._fetch_jina_l2(norm_url)
            elif provider == "brightdata_fetch":
                raw_out = self._fetch_brightdata_l4(norm_url)
            elif provider == "deepseek_fetch":
                raw_out = self._fetch_deepseek(norm_url)
            elif provider == "firecrawl_scrape":
                raw_out = self._fetch_firecrawl_l4(norm_url)
            else:
                attempts.append({"provider": provider, "skipped": "unknown_provider"})
                continue

            if raw_out.get("skipped") or raw_out.get("blocked"):
                attempts.append({k: v for k, v in raw_out.items() if k in ("skipped", "blocked", "error")} | {"provider": provider})
                continue

            if not raw_out.get("ok"):
                err_msg = str(raw_out.get("error") or "fetch error")
                st = int(raw_out.get("status") or 0)
                err_low = err_msg.lower()
                is_dns_dead = any(
                    m in err_low
                    for m in (
                        "getaddrinfo failed",
                        "name or service not known",
                        "nodename nor servname",
                        "no address associated with hostname",
                        "could not be resolved",
                        "doesn't resolve",
                        "err_name_not_resolved",
                        "could not resolve host",
                        "nxdomain",
                    )
                )
                if (provider == "python_l1" and (st in (404, 410) or (st == 0 and is_dns_dead))) or (
                    provider in ("jina_l2", "brightdata_fetch") and is_dns_dead
                ):
                    self._record_usage(provider, fail=True)
                    dead_flag = f"http_{st}" if st in (404, 410) else "dns_error"
                    return {
                        "ok": False,
                        "provider_used": provider,
                        "cache_hit": False,
                        "status_code": st,
                        "dead_site": True,
                        "cost_estimate": {"credits": 0.0, "rmb": 0.0},
                        "quality_flags": [dead_flag],
                        "needs_browser": False,
                        "truncated": False,
                        "next_offset": None,
                        "total_chars": 0,
                        "title": "",
                        "markdown": "",
                        "contacts": {},
                        "items": [],
                        "attempts": attempts + [{"provider": provider, "ok": False, "status": st, "dead_site": True, "error": err_msg}],
                        "error": f"target site missing/unreachable ({st or 'dns_error'}): {err_msg}",
                    }
                is_target_ssl_or_block = provider == "python_l1" and (
                    st in (403, 429) or "ssleoferror" in err_low or "unexpected_eof_while_reading" in err_low
                )
                if is_target_ssl_or_block:
                    self._record_usage(provider, fail=True)
                    attempts.append({"provider": provider, "ok": False, "status": st, "error": err_msg})
                    continue
                self._record_health(provider, ok=False, error=err_msg)
                self._record_usage(provider, fail=True)
                attempts.append({"provider": provider, "ok": False, "status": st, "error": err_msg})
                continue

            raw_body = str(raw_out.get("raw_html") or "")
            is_md = bool(raw_out.get("is_markdown", False))
            parsed_title, full_md = normalize_html_to_markdown(raw_body, base_url=norm_url, is_markdown=is_md)
            title = str(raw_out.get("title") or parsed_title)
            flags = detect_quality_flags(raw_body, full_md, status=int(raw_out.get("status", 200)), is_markdown=is_md)
            contacts = extract_contacts(raw_body, base_url=norm_url, clean_md=full_md) if safe_mode in ("auto", "contacts") else {}
            items = extract_directory_items(raw_body, base_url=norm_url, clean_md=full_md) if safe_mode == "directory" else []

            blocking_flags = {"is_spa_shell", "is_cf_challenge", "is_blocked", "empty_body", "http_403", "http_429", "http_5xx"}
            has_usable_payload = (len(full_md.strip()) >= 150) or bool(contacts.get("emails")) or bool(items)
            if any(f in blocking_flags for f in flags) or not has_usable_payload:
                last_flags = flags or ["thin_content"]
                if provider != "python_l1":
                    self._record_health(provider, ok=False, error=f"quality_rejected:{','.join(last_flags)}")
                self._record_usage(provider, fail=True)
                attempts.append({"provider": provider, "ok": False, "quality_flags": last_flags, "error": "rejected by quality guard"})
                continue

            credits = float(raw_out.get("credits", 0.0))
            rmb = float(raw_out.get("rmb", 0.0))
            self._record_health(provider, ok=True)
            self._record_usage(provider, ok=True, credits=credits, rmb=rmb)
            cached_payload = {
                "title": title,
                "full_markdown": full_md,
                "contacts": contacts,
                "items": items,
                "quality_flags": flags,
            }
            self._cache_put(cache_key, "fetch", norm_url, provider, cached_payload, ttl_days)
            chunk, truncated, next_offset = slice_markdown(full_md, max_chars=max_chars, offset=offset)
            return {
                "ok": True,
                "provider_used": provider,
                "cache_hit": False,
                "status_code": int(raw_out.get("status") or 200),
                "dead_site": False,
                "cost_estimate": {"credits": credits, "rmb": rmb},
                "quality_flags": flags,
                "needs_browser": False,
                "truncated": truncated,
                "next_offset": next_offset,
                "total_chars": len(full_md),
                "title": title,
                "markdown": chunk,
                "contacts": contacts,
                "items": items,
                "attempts": attempts + [{"provider": provider, "ok": True, "chars": len(full_md)}],
            }

        return {
            "ok": False,
            "provider_used": "",
            "cache_hit": False,
            "status_code": 0,
            "dead_site": False,
            "cost_estimate": {"credits": 0.0, "rmb": 0.0},
            "quality_flags": last_flags or ["all_providers_failed"],
            "needs_browser": True,
            "recommended_action": "ephemeral_readonly_taskspace",
            "truncated": False,
            "next_offset": None,
            "total_chars": 0,
            "title": "",
            "markdown": "",
            "contacts": {},
            "items": [],
            "attempts": attempts,
            "error": "all fetch layers failed or returned challenge/empty shell; escalate to ephemeral read-only browser TaskSpace",
        }

    def web_map(
        self,
        url: str,
        *,
        search: str = "",
        limit: int = 50,
        use_firecrawl: bool = False,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        norm_url = normalize_url(url)
        if not norm_url:
            return {"ok": False, "provider_used": "", "cache_hit": False, "urls": [], "error": "invalid url"}

        safe_limit = max(1, min(int(limit or 50), 200))
        search_clean = str(search or "").strip()
        cache_key = self._make_cache_key(
            "map",
            {"url": norm_url, "search": search_clean.lower(), "limit": safe_limit, "use_firecrawl": bool(use_firecrawl)},
        )
        ttl_days = int((self.config.get("cache_ttl_days") or {}).get("fetch", 14))

        if not force_refresh:
            hit = self._cache_get(cache_key)
            if hit is not None:
                cached, provider = hit
                self._record_usage(provider, cache_hit=True)
                return {
                    "ok": True,
                    "provider_used": provider,
                    "cache_hit": True,
                    "cost_estimate": {"credits": 0.0, "rmb": 0.0},
                    "urls": cached.get("urls", [])[:safe_limit],
                    "total_discovered": int(cached.get("total_discovered", len(cached.get("urls", [])))),
                    "sources": cached.get("sources", []),
                    "attempts": [{"provider": "sqlite_cache", "ok": True}],
                }

        attempts: list[dict[str, Any]] = []
        route = ["firecrawl_map"] if use_firecrawl else ["python_map_l1", "firecrawl_map"]

        for provider in route:
            if provider == "python_map_l1":
                out = self._map_local_zero_cost(norm_url, search=search_clean, limit=safe_limit)
                if out.get("ok") and out.get("urls"):
                    self._record_usage(provider, ok=True, credits=0.0, rmb=0.0)
                    payload = {
                        "urls": out["urls"],
                        "total_discovered": out.get("total_discovered", len(out["urls"])),
                        "sources": out.get("sources", []),
                    }
                    self._cache_put(cache_key, "map", norm_url, provider, payload, ttl_days)
                    return {
                        "ok": True,
                        "provider_used": provider,
                        "cache_hit": False,
                        "cost_estimate": {"credits": 0.0, "rmb": 0.0},
                        "urls": out["urls"],
                        "total_discovered": payload["total_discovered"],
                        "sources": payload["sources"],
                        "attempts": attempts + [{"provider": provider, "ok": True, "count": len(out["urls"])}],
                    }
                self._record_usage(provider, fail=True)
                attempts.append({"provider": provider, "ok": False, "error": out.get("error", "no urls found")})
            elif provider == "firecrawl_map":
                cooldown = self._get_breaker_cooldown(provider)
                if cooldown:
                    attempts.append({"provider": provider, "skipped": "circuit_breaker", "cooldown_until_utc": cooldown})
                    continue
                out = self._map_firecrawl(norm_url, search=search_clean, limit=safe_limit)
                if out.get("blocked") or out.get("skipped"):
                    attempts.append({k: v for k, v in out.items() if k in ("skipped", "blocked", "error")} | {"provider": provider})
                    continue
                if out.get("ok") and out.get("urls"):
                    credits = float(out.get("credits", 1.0))
                    self._record_health(provider, ok=True)
                    self._record_usage(provider, ok=True, credits=credits, rmb=0.0)
                    payload = {
                        "urls": out["urls"],
                        "total_discovered": out.get("total_discovered", len(out["urls"])),
                        "sources": ["firecrawl_map"],
                    }
                    self._cache_put(cache_key, "map", norm_url, provider, payload, ttl_days)
                    return {
                        "ok": True,
                        "provider_used": provider,
                        "cache_hit": False,
                        "cost_estimate": {"credits": credits, "rmb": 0.0},
                        "urls": out["urls"],
                        "total_discovered": payload["total_discovered"],
                        "sources": ["firecrawl_map"],
                        "attempts": attempts + [{"provider": provider, "ok": True, "count": len(out["urls"])}],
                    }
                err_msg = str(out.get("error") or "firecrawl map failed")
                self._record_health(provider, ok=False, error=err_msg)
                self._record_usage(provider, fail=True)
                attempts.append({"provider": provider, "ok": False, "error": err_msg})

        return {
            "ok": False,
            "provider_used": "",
            "cache_hit": False,
            "cost_estimate": {"credits": 0.0, "rmb": 0.0},
            "urls": [],
            "total_discovered": 0,
            "sources": [],
            "attempts": attempts,
            "error": "all site-map layers failed or blocked; inspect target URL directly",
        }

    def web_quota_status(self, *, month_utc: str | None = None) -> dict[str, Any]:
        target_m = month_utc or month_key_utc(self._now_fn())
        usage = self._monthly_usage_map(target_m)
        budgets = self.config.get("budgets", {})
        ds_cap = float(budgets.get("deepseek_monthly_rmb_cap", 20.0))
        ds_warn_ratio = float(budgets.get("deepseek_warn_ratio", 0.8))
        ds_used = self._deepseek_rmb_used(target_m)
        fc_floor = float(budgets.get("firecrawl_reserve_floor_credits", 200))
        fc_remaining = self._firecrawl_remaining(target_m)

        total_hits = sum(int(v.get("cache_hits", 0)) for v in usage.values())
        total_ok = sum(int(v.get("calls_ok", 0)) for v in usage.values())
        hit_rate = round((total_hits / (total_hits + total_ok)) * 100.0, 1) if (total_hits + total_ok) > 0 else 0.0

        now_dt = self._now_fn()
        breakers: dict[str, dict[str, Any]] = {}
        with self._connect() as conn:
            for r in conn.execute("SELECT provider, consecutive_failures, last_error, cooldown_until_utc FROM provider_health").fetchall():
                until = parse_utc(r["cooldown_until_utc"])
                breakers[str(r["provider"])] = {
                    "consecutive_failures": int(r["consecutive_failures"]),
                    "last_error": str(r["last_error"]),
                    "cooldown_until_utc": str(r["cooldown_until_utc"]),
                    "active": bool(until and until > now_dt),
                }
            cache_count = int(conn.execute("SELECT COUNT(*) FROM cache_entries").fetchone()[0])

        status = {
            "exists": True,
            "month_utc": target_m,
            "cache_entries": cache_count,
            "cache_hits": total_hits,
            "live_calls_ok": total_ok,
            "cache_hit_rate_pct": hit_rate,
            "deepseek_rmb_used": ds_used,
            "deepseek_rmb_cap": ds_cap,
            "deepseek_warn": ds_used >= (ds_cap * ds_warn_ratio),
            "deepseek_blocked": ds_used >= ds_cap,
            "firecrawl_remaining": round(fc_remaining, 1),
            "firecrawl_reserve_floor": fc_floor,
            "firecrawl_blocked": fc_remaining <= fc_floor,
            "providers": usage,
            "breakers": breakers,
        }
        status["summary_line"] = _format_summary_line(status, self.config)
        return status


def _format_summary_line(status: dict[str, Any], config: dict[str, Any]) -> str:
    if not status.get("exists"):
        return ""
    usage = status.get("providers") or {}
    budgets = config.get("budgets") or {}
    bd_used = int(float((usage.get("brightdata_fetch") or {}).get("credits_used", 0)))
    bd_allow = int(budgets.get("brightdata_monthly_allowance", 5000))
    tav_used = int(float((usage.get("tavily") or {}).get("credits_used", 0)))
    tav_allow = int(budgets.get("tavily_monthly_allowance", 1000))
    exa_calls = int((usage.get("exa") or {}).get("calls_ok", 0)) + int((usage.get("exa_similar") or {}).get("calls_ok", 0))
    ds_used = float(status.get("deepseek_rmb_used", 0.0))
    ds_cap = float(status.get("deepseek_rmb_cap", 20.0))
    fc_rem = int(round(float(status.get("firecrawl_remaining", 1000))))
    hit_pct = float(status.get("cache_hit_rate_pct", 0.0))

    parts = [
        f"本月搜索网关：缓存命中 `{hit_pct:.0f}%`",
        f"BrightData `{bd_used}/{bd_allow}`",
        f"Tavily `{tav_used}/{tav_allow}`",
        f"Exa `{exa_calls}次`",
        f"DeepSeek `¥{ds_used:.2f}/¥{ds_cap:.0f}`",
        f"Firecrawl 保留余量 `{fc_rem}`",
    ]
    alerts: list[str] = []
    if status.get("deepseek_blocked"):
        alerts.append("DeepSeek已熔断")
    elif status.get("deepseek_warn"):
        alerts.append("DeepSeek超80%预警")
    active_breakers = [p for p, b in (status.get("breakers") or {}).items() if b.get("active")]
    if active_breakers:
        alerts.append("冷却中:" + ",".join(active_breakers))
    if alerts:
        parts.append("⚠ " + "；".join(alerts))
    return " · ".join(parts)


def summarize_gateway_health(
    state_dir: str | Path | None = None,
    *,
    month_utc: str | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only health summary helper for daily-patrol and weekly-review (never writes if DB missing)."""
    target_dir = get_state_dir(state_dir)
    db_file = target_dir / "web_gateway.db"
    if not db_file.is_file():
        return {"exists": False, "summary_line": ""}
    gw = WebGateway(state_dir=target_dir, db_path=db_file, config=config, creds={})
    return gw.web_quota_status(month_utc=month_utc)


def format_health_line(state_dir: str | Path | None = None, *, month_utc: str | None = None) -> str:
    return str(summarize_gateway_health(state_dir, month_utc=month_utc).get("summary_line") or "")


# ---- Stdio MCP Contract ----

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "web_search",
        "description": "Search the web using calibrated multi-provider routing (SearXNG/Exa/Tavily/DeepSeek) with SQLite 7d cache and circuit breaker.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query or seed URL for lookalike intent."},
                "intent": {
                    "type": "string",
                    "enum": ["google_serp", "lookalike", "company_verify", "general", "zh_supply"],
                    "default": "google_serp",
                },
                "market": {"type": "string", "default": "UK"},
                "limit": {"type": "integer", "default": 10},
                "fresh": {"type": "boolean", "default": False},
            },
            "required": ["query"],
        },
    },
    {
        "name": "web_maps_search",
        "description": "Prepare local business Google Maps discovery route (returns ephemeral browser TaskSpace guidance with zero paid API cost).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "market": {"type": "string", "default": "UK"},
                "limit": {"type": "integer", "default": 20},
            },
            "required": ["query"],
        },
    },
    {
        "name": "web_fetch",
        "description": "Fetch a URL through L1 Python -> L2 Jina -> L4 Bright Data/Firecrawl fallback, normalize to Markdown + B2B contacts/directory items, or extract design branding (colors/fonts/logo) with mode='branding'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "mode": {"type": "string", "enum": ["auto", "markdown", "contacts", "directory", "branding"], "default": "auto"},
                "max_chars": {"type": "integer", "default": 12000},
                "offset": {"type": "integer", "default": 0},
                "force_refresh": {"type": "boolean", "default": False},
            },
            "required": ["url"],
        },
    },
    {
        "name": "web_map",
        "description": "Discover internal URLs on a website: zero-cost robots.txt/sitemap.xml + homepage links first, with quota-guarded Firecrawl /v1/map fallback.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "search": {"type": "string", "description": "Optional keyword filter for subpage URLs (e.g. wholesale, contact)"},
                "limit": {"type": "integer", "default": 50},
                "use_firecrawl": {"type": "boolean", "default": False, "description": "Skip local probe and query Firecrawl /v1/map directly (respects 200-credit reserve floor)"},
                "force_refresh": {"type": "boolean", "default": False},
            },
            "required": ["url"],
        },
    },
    {
        "name": "web_quota_status",
        "description": "Report monthly provider usage, cache hit rate, DeepSeek RMB cap status, Firecrawl reserve floor, and active circuit breakers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "month_utc": {"type": "string", "description": "Optional YYYY-MM filter"},
            },
        },
    },
]


def handle_mcp_request(gateway: WebGateway, msg: dict[str, Any]) -> dict[str, Any] | None:
    """Handle one JSON-RPC 2.0 MCP message deterministically."""
    req_id = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if req_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": str(params.get("protocolVersion") or MCP_PROTOCOL_VERSION),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agent-web-gateway", "version": "1.0.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            if tool_name == "web_search":
                out = gateway.web_search(
                    str(args.get("query") or ""),
                    intent=str(args.get("intent") or "google_serp"),
                    market=str(args.get("market") or "UK"),
                    limit=int(args.get("limit") or 10),
                    fresh=bool(args.get("fresh", False)),
                )
            elif tool_name == "web_maps_search":
                out = gateway.web_maps_search(
                    str(args.get("query") or ""),
                    market=str(args.get("market") or "UK"),
                    limit=int(args.get("limit") or 20),
                )
            elif tool_name == "web_fetch":
                out = gateway.web_fetch(
                    str(args.get("url") or ""),
                    mode=str(args.get("mode") or "auto"),
                    max_chars=int(args.get("max_chars") or 12000),
                    offset=int(args.get("offset") or 0),
                    force_refresh=bool(args.get("force_refresh", False)),
                )
            elif tool_name == "web_map":
                out = gateway.web_map(
                    str(args.get("url") or ""),
                    search=str(args.get("search") or ""),
                    limit=int(args.get("limit") or 50),
                    use_firecrawl=bool(args.get("use_firecrawl", False)),
                    force_refresh=bool(args.get("force_refresh", False)),
                )
            elif tool_name == "web_quota_status":
                out = gateway.web_quota_status(month_utc=args.get("month_utc"))
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": f"Unknown tool: {tool_name}"}, ensure_ascii=False)}],
                        "isError": True,
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                    "isError": False,
                },
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                },
            }

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def run_mcp_stdio(gateway: WebGateway) -> int:
    configure_utf8_stdio()
    reconf_in = getattr(sys.stdin, "reconfigure", None)
    if callable(reconf_in):
        try:
            reconf_in(encoding="utf-8", errors="replace")
        except Exception:
            pass
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        if isinstance(msg, dict):
            resp = handle_mcp_request(gateway, msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    return 0



# ---- Machine Bootstrap, Host MCP Installation & Doctor ----

def _format_env_line(key: str, value: str) -> str:
    clean = value.replace("\r", "").replace("\n", "").strip()
    if any(ch in clean for ch in (" ", "#", "\t")):
        escaped = clean.replace('"', '\"')
        return f'{key}="{escaped}"'
    return f"{key}={clean}"


def init_gateway_home(
    *,
    state_dir: str | Path | None = None,
    from_env: str | Path | None = None,
    from_db: str | Path | None = None,
    with_searxng: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Initialize machine-wide ~/.web-gateway home, optionally importing ONLY gateway keys & SQLite DB."""
    target_dir = get_state_dir(state_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    created: list[str] = []
    skipped: list[str] = []

    example_path = target_dir / ".env.example"
    example_body = (
        "# Agent Web Gateway credentials (never commit to Git)\n"
        "# Recurring free pools ($0, no credit card):\n"
        "EXA_API_KEY=\n"
        "TAVILY_API_KEY=\n"
        "BRIGHTDATA_API_TOKEN=\n"
        "# Optional metered/fallback providers:\n"
        "DEEPSEEK_API_KEY=\n"
        "FIRECRAWL_API_KEY=\n"
        "FIRECRAWL_CREDITS_REMAINING=1000\n"
    )
    if force or not example_path.exists():
        example_path.write_text(example_body, encoding="utf-8")
        created.append(str(example_path))
    else:
        skipped.append(str(example_path))

    env_target = target_dir / ".env"
    existing_env = load_dotenv_map(env_target) if env_target.is_file() else {}
    imported_keys: list[str] = []
    if from_env:
        src_env_path = Path(from_env)
        if not src_env_path.is_file():
            raise FileNotFoundError(f"Source .env file not found: {src_env_path}")
        src_map = load_dotenv_map(src_env_path)
        merged = dict(existing_env)
        for k in GATEWAY_CRED_KEYS:
            val = str(src_map.get(k) or "").strip()
            if val and (force or not merged.get(k)):
                merged[k] = val
                imported_keys.append(k)
        lines = ["# Managed by agent-web-gateway init"]
        for k in GATEWAY_CRED_KEYS:
            if merged.get(k):
                lines.append(_format_env_line(k, merged[k]))
        for k, v in merged.items():
            if k not in GATEWAY_CRED_KEYS and v:
                lines.append(_format_env_line(k, v))
        env_target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        created.append(str(env_target))
    elif not env_target.exists():
        env_target.write_text("# Add your web-gateway API keys here (see .env.example)\n", encoding="utf-8")
        created.append(str(env_target))

    routing_target = target_dir / "search-routing.json"
    if force or not routing_target.exists():
        src_routing = _find_template("search-routing.json", state_dir=None)
        routing_target.write_text(src_routing.read_text(encoding="utf-8"), encoding="utf-8")
        created.append(str(routing_target))
    else:
        skipped.append(str(routing_target))

    db_copied = False
    db_target = target_dir / "web_gateway.db"
    if from_db:
        src_db_path = Path(from_db)
        if not src_db_path.is_file():
            raise FileNotFoundError(f"Source SQLite DB not found: {src_db_path}")
        same_file = src_db_path.resolve() == db_target.resolve()
        if not same_file and (force or not db_target.exists()):
            shutil.copy2(src_db_path, db_target)
            db_copied = True
            created.append(str(db_target))
        else:
            skipped.append(str(db_target))

    if with_searxng:
        sx_dir = target_dir / "searxng"
        sx_dir.mkdir(parents=True, exist_ok=True)
        compose_dst = sx_dir / "docker-compose.yml"
        settings_dst = sx_dir / "searxng-settings.yml"
        src_compose = _find_template("docker-compose.searxng.yml")
        src_settings = _find_template("searxng-settings.yml")
        if force or not compose_dst.exists():
            compose_dst.write_text(src_compose.read_text(encoding="utf-8"), encoding="utf-8")
            created.append(str(compose_dst))
        else:
            skipped.append(str(compose_dst))
        if force or not settings_dst.exists():
            raw_settings = src_settings.read_text(encoding="utf-8")
            generated_secret = secrets.token_hex(32)
            raw_settings = raw_settings.replace("REPLACE_WITH_RANDOM_HEX", generated_secret)
            settings_dst.write_text(raw_settings, encoding="utf-8")
            created.append(str(settings_dst))
        else:
            skipped.append(str(settings_dst))

    loaded_creds = load_credentials(state_dir=target_dir, include_home=False)
    return {
        "ok": True,
        "state_dir": str(target_dir),
        "created": created,
        "skipped": skipped,
        "imported_keys": imported_keys,
        "db_copied": db_copied,
        "credentials_masked": {k: _mask_secret(v) for k, v in loaded_creds.items() if k != "FIRECRAWL_CREDITS_REMAINING"},
    }


def _resolve_gateway_command(command: str | None = None, command_args: list[str] | None = None) -> tuple[str, list[str]]:
    if command:
        return str(command), list(command_args or [])
    which_bin = shutil.which("web-gateway")
    if which_bin:
        return which_bin, []
    argv0 = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if argv0 and argv0.stem.lower() in {"web-gateway", "wgate"} and argv0.exists():
        return str(argv0.resolve()), []
    return sys.executable, [str(Path(__file__).resolve())]


def _upsert_codex_mcp_toml(raw_text: str, cmd: str, mcp_args: list[str]) -> str:
    section_block = "\n".join(
        [
            '[mcp_servers."web-gateway"]',
            'type = "stdio"',
            f"command = {json.dumps(cmd)}",
            f"args = {json.dumps(mcp_args)}",
            "startup_timeout_sec = 20",
        ]
    )
    lines = raw_text.splitlines()
    out: list[str] = []
    i = 0
    replaced = False
    header_re = re.compile(r"^\s*\[(.+)\]\s*(?:#.*)?$")
    while i < len(lines):
        m = header_re.match(lines[i])
        if m:
            sect = m.group(1).strip()
            norm_sect = sect.replace('"', "").replace("'", "")
            is_wg = norm_sect == "mcp_servers.web-gateway" or norm_sect.startswith("mcp_servers.web-gateway.")
            if is_wg:
                if not replaced:
                    out.append(section_block)
                    replaced = True
                i += 1
                while i < len(lines) and not header_re.match(lines[i]):
                    i += 1
                continue
        out.append(lines[i])
        i += 1

    if not replaced:
        if out and out[-1].strip():
            out.append("")
        out.append(section_block)

    result = "\n".join(out).rstrip() + "\n"
    tomllib.loads(result)
    return result


def _format_dsh_mcp_item(cmd: str, mcp_args: list[str], indent: str = "    ") -> list[str]:
    cmd_norm = cmd.replace("\\", "/")
    lines = [
        f"{indent}- id: mcp-web-gateway",
        f'{indent}  name: "@deepseek-ai/dsh-mcp-client"',
        f"{indent}  config:",
        f"{indent}    transport: stdio",
        f"{indent}    serverName: web-gateway",
        f"{indent}    command: {json.dumps(cmd_norm, ensure_ascii=False)}",
    ]
    if mcp_args:
        lines.append(f"{indent}    args:")
        for arg in mcp_args:
            lines.append(f"{indent}      - {json.dumps(str(arg).replace(chr(92), '/'), ensure_ascii=False)}")
    else:
        lines.append(f"{indent}    args: []")
    lines.append(f"{indent}    failOnStartupError: false")
    return lines


def _upsert_dsh_cordis_patch(raw_text: str, cmd: str, mcp_args: list[str]) -> str:
    """Surgically upsert mcp-web-gateway into a DSH cordis.patch.yml without mangling comments or quoted keys."""
    lines = raw_text.splitlines()
    item_re = re.compile(r"^([ \t]*)- id:\s*mcp-web-gateway\s*(?:#.*)?$")
    out: list[str] = []
    i = 0
    replaced = False

    while i < len(lines):
        m = item_re.match(lines[i])
        if m:
            indent = m.group(1)
            indent_len = len(indent)
            if not replaced:
                out.extend(_format_dsh_mcp_item(cmd, mcp_args, indent=indent))
                replaced = True
            i += 1
            while i < len(lines):
                ln = lines[i]
                stripped = ln.lstrip(" \t")
                cur_indent = len(ln) - len(stripped)
                if stripped and (cur_indent < indent_len or (cur_indent == indent_len and stripped.startswith("-"))):
                    break
                i += 1
            continue
        out.append(lines[i])
        i += 1

    if not replaced:
        # Try inserting into an existing `- insert:` block that already hosts `@deepseek-ai/dsh-mcp-client`
        insert_idx: int | None = None
        insert_indent = "    "
        j = 0
        while j < len(out):
            if re.match(r"^- insert:\s*(?:#.*)?$", out[j]):
                block_start = j + 1
                k = block_start
                has_mcp = False
                detected_indent: str | None = None
                while k < len(out):
                    ln = out[k]
                    if ln and not ln[0].isspace():
                        break
                    if "@deepseek-ai/dsh-mcp-client" in ln:
                        has_mcp = True
                    m_sub = re.match(r"^([ \t]+)- id:", ln)
                    if m_sub and detected_indent is None:
                        detected_indent = m_sub.group(1)
                    k += 1
                if has_mcp:
                    insert_idx = k
                    if detected_indent:
                        insert_indent = detected_indent
                    break
                j = k
                continue
            j += 1

        if insert_idx is not None:
            new_item = _format_dsh_mcp_item(cmd, mcp_args, indent=insert_indent)
            out = out[:insert_idx] + new_item + out[insert_idx:]
        else:
            if out and out[-1].strip():
                pass
            out.append("- insert:")
            out.extend(_format_dsh_mcp_item(cmd, mcp_args, indent="    "))

    result = "\n".join(out).rstrip() + "\n"
    if yaml is not None:
        parsed = yaml.safe_load(result)
        if not isinstance(parsed, list):
            raise ValueError("Expected YAML list root in DSH cordis.patch.yml")
    return result


def install_mcp_configs(
    *,
    targets: list[str] | tuple[str, ...] = ("agy", "claude", "codex", "dsh"),
    command: str | None = None,
    command_args: list[str] | None = None,
    state_dir: str | Path | None = None,
    custom_state_dir_arg: str | Path | None = None,
    dry_run: bool = False,
    agy_config: str | Path | None = None,
    claude_config: str | Path | None = None,
    codex_config: str | Path | None = None,
    dsh_dir: str | Path | None = None,
    dsh_profiles: list[str] | tuple[str, ...] = ("desktop", "web", "headless"),
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Install or update web-gateway stdio MCP entry across Antigravity, Claude Code, Codex, and DeepSeek Harness with backups."""
    home = home_dir or Path.home()
    sdir = get_state_dir(state_dir, home_dir=home)
    cmd, base_args = _resolve_gateway_command(command=command, command_args=command_args)
    mcp_args = list(base_args)
    if custom_state_dir_arg:
        mcp_args.extend(["--state-dir", str(custom_state_dir_arg)])
    mcp_args.append("mcp")

    target_paths = {
        "agy": Path(agy_config) if agy_config else (home / ".gemini" / "config" / "mcp_config.json"),
        "claude": Path(claude_config) if claude_config else (home / ".claude.json"),
        "codex": Path(codex_config) if codex_config else (home / ".codex" / "config.toml"),
    }
    dsh_root = Path(dsh_dir) if dsh_dir else (home / ".dsh")
    stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
    backup_dir = sdir / "backups"
    results: dict[str, Any] = {}

    for tgt in targets:
        if tgt == "dsh":
            profiles_root = dsh_root / "profiles"
            if not profiles_root.is_dir():
                results["dsh"] = {
                    "ok": True,
                    "skipped": True,
                    "reason": "dsh profiles directory not found",
                    "path": str(profiles_root),
                    "profiles": {},
                }
                continue
            prof_results: dict[str, Any] = {}
            for prof in dsh_profiles:
                pdir = profiles_root / prof
                cfg_path = pdir / "cordis.patch.yml"
                if not pdir.is_dir() and not cfg_path.is_file():
                    prof_results[prof] = {"ok": True, "skipped": True, "path": str(cfg_path)}
                    continue
                backup_path = ""
                was_existing = cfg_path.is_file()
                raw = cfg_path.read_text(encoding="utf-8") if was_existing else ""
                new_raw = _upsert_dsh_cordis_patch(raw, cmd, mcp_args)
                if not dry_run:
                    cfg_path.parent.mkdir(parents=True, exist_ok=True)
                    if was_existing:
                        backup_dir.mkdir(parents=True, exist_ok=True)
                        bkp = backup_dir / f"dsh-{prof}-{cfg_path.name}.{stamp}.bak"
                        shutil.copy2(cfg_path, bkp)
                        backup_path = str(bkp)
                    cfg_path.write_text(new_raw, encoding="utf-8")
                prof_results[prof] = {
                    "ok": True,
                    "path": str(cfg_path),
                    "existed": was_existing,
                    "backup": backup_path,
                    "dry_run": dry_run,
                    "entry": {"command": cmd.replace("\\", "/"), "args": mcp_args},
                }
            results["dsh"] = {
                "ok": all(v.get("ok") for v in prof_results.values()),
                "dry_run": dry_run,
                "profiles": prof_results,
            }
            continue

        if tgt not in target_paths:
            results[tgt] = {"ok": False, "error": f"Unknown target: {tgt}"}
            continue
        cfg_path = target_paths[tgt]
        backup_path = ""
        was_existing = cfg_path.is_file()
        raw = cfg_path.read_text(encoding="utf-8") if was_existing else ""

        if tgt in ("agy", "claude"):
            data = json.loads(raw) if raw.strip() else {}
            if not isinstance(data, dict):
                raise ValueError(f"Expected JSON object in {cfg_path}")
            servers = data.setdefault("mcpServers", {})
            entry: dict[str, Any] = {"command": cmd, "args": mcp_args}
            if tgt == "claude":
                entry = {"type": "stdio", "command": cmd, "args": mcp_args, "env": {}}
            servers["web-gateway"] = entry
            new_raw = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        else:
            new_raw = _upsert_codex_mcp_toml(raw, cmd, mcp_args)

        if not dry_run:
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            if was_existing:
                backup_dir.mkdir(parents=True, exist_ok=True)
                bkp = backup_dir / f"{tgt}-{cfg_path.name}.{stamp}.bak"
                shutil.copy2(cfg_path, bkp)
                backup_path = str(bkp)
            cfg_path.write_text(new_raw, encoding="utf-8")

        results[tgt] = {
            "ok": True,
            "path": str(cfg_path),
            "existed": was_existing,
            "backup": backup_path,
            "dry_run": dry_run,
            "entry": {"command": cmd, "args": mcp_args},
        }

    return {
        "ok": all(v.get("ok") for v in results.values()),
        "dry_run": dry_run,
        "command": cmd,
        "args": mcp_args,
        "targets": results,
    }


def _inspect_mcp_targets(
    *,
    agy_config: str | Path | None = None,
    claude_config: str | Path | None = None,
    codex_config: str | Path | None = None,
    dsh_dir: str | Path | None = None,
    dsh_profiles: list[str] | tuple[str, ...] = ("desktop", "web", "headless"),
    home_dir: Path | None = None,
) -> dict[str, Any]:
    home = home_dir or Path.home()
    paths = {
        "agy": Path(agy_config) if agy_config else (home / ".gemini" / "config" / "mcp_config.json"),
        "claude": Path(claude_config) if claude_config else (home / ".claude.json"),
        "codex": Path(codex_config) if codex_config else (home / ".codex" / "config.toml"),
    }
    out: dict[str, Any] = {}
    for name, p in paths.items():
        if not p.is_file():
            out[name] = {"exists": False, "configured": False, "path": str(p)}
            continue
        try:
            if p.suffix == ".toml":
                parsed = tomllib.loads(p.read_text(encoding="utf-8"))
                entry = (parsed.get("mcp_servers") or {}).get("web-gateway")
            else:
                parsed = json.loads(p.read_text(encoding="utf-8"))
                entry = (parsed.get("mcpServers") or {}).get("web-gateway")
            out[name] = {
                "exists": True,
                "configured": isinstance(entry, dict),
                "path": str(p),
                "command": entry.get("command") if isinstance(entry, dict) else None,
                "args": entry.get("args") if isinstance(entry, dict) else None,
            }
        except Exception as exc:
            out[name] = {"exists": True, "configured": False, "path": str(p), "error": str(exc)}

    dsh_root = Path(dsh_dir) if dsh_dir else (home / ".dsh")
    dsh_info: dict[str, Any] = {}
    for prof in dsh_profiles:
        p = dsh_root / "profiles" / prof / "cordis.patch.yml"
        if not p.is_file():
            dsh_info[prof] = {"exists": False, "configured": False, "path": str(p)}
            continue
        try:
            raw = p.read_text(encoding="utf-8")
            configured = bool(re.search(r"(?m)^[ \t]*- id:\s*mcp-web-gateway\b", raw))
            dsh_info[prof] = {"exists": True, "configured": configured, "path": str(p)}
        except Exception as exc:
            dsh_info[prof] = {"exists": True, "configured": False, "path": str(p), "error": str(exc)}
    out["dsh"] = {
        "exists": any(v.get("exists") for v in dsh_info.values()),
        "configured": all(v.get("configured") for v in dsh_info.values() if v.get("exists")) and any(v.get("exists") for v in dsh_info.values()),
        "profiles": dsh_info,
    }
    return out


def run_doctor(
    *,
    state_dir: str | Path | None = None,
    agy_config: str | Path | None = None,
    claude_config: str | Path | None = None,
    codex_config: str | Path | None = None,
    dsh_dir: str | Path | None = None,
    tcp_probe_fn: Callable[[str, int, float], tuple[bool, float, str]] | None = None,
    home_dir: Path | None = None,
    include_home: bool = True,
) -> dict[str, Any]:
    """Non-destructive diagnostic check for state home, routing, transport, credentials, SearXNG, and MCP mounts."""
    target_dir = get_state_dir(state_dir, home_dir=home_dir)
    routing_file = _find_template("search-routing.json", state_dir=target_dir)
    config = load_routing_config(routing_file)
    creds = load_credentials(state_dir=target_dir, home_dir=home_dir, include_home=include_home)
    _, transport_mode = resolve_transport("https://example.com")

    sx_url = str((config.get("network") or {}).get("searxng_url") or "http://127.0.0.1:8888")
    sx_parsed = urllib.parse.urlparse(sx_url)
    sx_host = sx_parsed.hostname or "127.0.0.1"
    sx_port = sx_parsed.port or 8888
    probe_ms = float((config.get("network") or {}).get("searxng_probe_timeout_ms", 300)) / 1000.0
    probe_fn = tcp_probe_fn or tcp_probe
    sx_ok, sx_lat, sx_err = probe_fn(sx_host, sx_port, probe_ms)

    health = summarize_gateway_health(target_dir, config=config)
    mcp = _inspect_mcp_targets(
        agy_config=agy_config,
        claude_config=claude_config,
        codex_config=codex_config,
        dsh_dir=dsh_dir,
        home_dir=home_dir,
    )
    return {
        "ok": True,
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "state_dir": str(target_dir),
        "routing_file": str(routing_file),
        "transport_probe_mode": transport_mode,
        "searxng": {"url": sx_url, "reachable": sx_ok, "latency_ms": sx_lat, "error": sx_err},
        "credentials_masked": {k: _mask_secret(v) for k, v in creds.items() if k != "FIRECRAWL_CREDITS_REMAINING"},
        "db_exists": (target_dir / "web_gateway.db").is_file(),
        "quota_summary": health,
        "mcp_targets": mcp,
    }


def main() -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Unified local cross-agent web search, HTML-to-Markdown extraction, and quota-governed MCP gateway")
    parser.add_argument("--state-dir", help="Optional state directory override")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_search = sub.add_parser("search", help="Run routed web search")
    p_search.add_argument("--query", required=True)
    p_search.add_argument("--intent", default="google_serp", choices=["google_serp", "lookalike", "company_verify", "general", "zh_supply"])
    p_search.add_argument("--market", default="UK")
    p_search.add_argument("--limit", type=int, default=10)
    p_search.add_argument("--fresh", action="store_true")

    p_maps = sub.add_parser("maps", help="Prepare Google Maps browser handoff URL")
    p_maps.add_argument("--query", required=True)
    p_maps.add_argument("--market", default="UK")
    p_maps.add_argument("--limit", type=int, default=20)

    p_fetch = sub.add_parser("fetch", help="Fetch and normalize URL to Markdown, contacts, directory, or branding")
    p_fetch.add_argument("--url", required=True)
    p_fetch.add_argument("--mode", default="auto", choices=["auto", "markdown", "contacts", "directory", "branding"])
    p_fetch.add_argument("--max-chars", type=int, default=12000)
    p_fetch.add_argument("--offset", type=int, default=0)
    p_fetch.add_argument("--force-refresh", action="store_true")

    p_map = sub.add_parser("map", help="Discover internal URLs on a website (zero-cost sitemap/links first, Firecrawl /v1/map fallback)")
    p_map.add_argument("--url", required=True)
    p_map.add_argument("--search", default="")
    p_map.add_argument("--limit", type=int, default=50)
    p_map.add_argument("--use-firecrawl", action="store_true")
    p_map.add_argument("--force-refresh", action="store_true")

    p_quota = sub.add_parser("quota", help="Show monthly quota, cache hit rate, and breaker status")
    p_quota.add_argument("--month", default=None)

    sub.add_parser("health", help="Print masked credential readiness and one-line health summary")

    p_purge = sub.add_parser("cache-purge", help="Purge expired (or all) cache entries")
    p_purge.add_argument("--all", action="store_true")

    p_init = sub.add_parser("init", help="Initialize ~/.web-gateway home, templates, optional key/DB migration & SearXNG")
    p_init.add_argument("--from-env", default="")
    p_init.add_argument("--from-db", default="")
    p_init.add_argument("--with-searxng", action="store_true")
    p_init.add_argument("--force", action="store_true")

    p_inst = sub.add_parser("install-mcp", help="Mount web-gateway stdio MCP into Antigravity, Claude Code, Codex, and/or DeepSeek Harness")
    p_inst.add_argument("--targets", default="agy,claude,codex,dsh", help="Comma-separated: agy,claude,codex,dsh")
    p_inst.add_argument("--all", action="store_true", help="Install into all 4 supported hosts (agy,claude,codex,dsh)")
    p_inst.add_argument("--dsh-profiles", default="desktop,web,headless", help="Comma-separated DSH profiles: desktop,web,headless")
    p_inst.add_argument("--command", default="")
    p_inst.add_argument("--mcp-state-dir", default="", help="Optional fixed --state-dir arg embedded into MCP args")
    p_inst.add_argument("--dry-run", action="store_true")

    sub.add_parser("doctor", help="Diagnose gateway home, routing, transport, SearXNG, DB quota, and MCP configs")

    sub.add_parser("mcp", help="Run 5-tool JSON-RPC 2.0 MCP server on stdin/stdout")

    args = parser.parse_args()
    if args.cmd == "init":
        res = init_gateway_home(
            state_dir=args.state_dir,
            from_env=args.from_env or None,
            from_db=args.from_db or None,
            with_searxng=bool(args.with_searxng),
            force=bool(args.force),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "install-mcp":
        tgts = ("agy", "claude", "codex", "dsh") if args.all else [t.strip().lower() for t in str(args.targets).split(",") if t.strip()]
        dsh_profs = [p.strip() for p in str(args.dsh_profiles).split(",") if p.strip()] or ["desktop", "web", "headless"]
        res = install_mcp_configs(
            targets=tgts,
            command=args.command or None,
            state_dir=args.state_dir,
            custom_state_dir_arg=args.mcp_state_dir or None,
            dry_run=bool(args.dry_run),
            dsh_profiles=dsh_profs,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "doctor":
        res = run_doctor(state_dir=args.state_dir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    gw = WebGateway(state_dir=args.state_dir)

    if args.cmd == "mcp":
        return run_mcp_stdio(gw)
    if args.cmd == "search":
        res = gw.web_search(args.query, intent=args.intent, market=args.market, limit=args.limit, fresh=args.fresh)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "maps":
        res = gw.web_maps_search(args.query, market=args.market, limit=args.limit)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "fetch":
        res = gw.web_fetch(args.url, mode=args.mode, max_chars=args.max_chars, offset=args.offset, force_refresh=args.force_refresh)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "map":
        res = gw.web_map(
            args.url,
            search=args.search,
            limit=args.limit,
            use_firecrawl=bool(args.use_firecrawl),
            force_refresh=bool(args.force_refresh),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "quota":
        res = gw.web_quota_status(month_utc=args.month)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "health":
        res = gw.web_quota_status()
        res["credentials_masked"] = {k: _mask_secret(v) for k, v in gw.creds.items() if k != "FIRECRAWL_CREDITS_REMAINING"}
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "cache-purge":
        now_str = format_utc(gw._now_fn())
        with gw._connect() as conn:
            if args.all:
                cur = conn.execute("DELETE FROM cache_entries")
            else:
                cur = conn.execute("DELETE FROM cache_entries WHERE expires_at_utc <= ?", (now_str,))
            print(json.dumps({"ok": True, "deleted": cur.rowcount}, ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

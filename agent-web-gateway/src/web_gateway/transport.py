"""Proxy-agnostic transport, IPv4-first DNS, SSRF protection, and bounded streaming HTTP client."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import time
from typing import Any, Callable, Mapping
import urllib.error
import urllib.parse
import urllib.request

from .config import scrub_text

_IPV4_PATCHED = False
_ORIG_GETADDRINFO = socket.getaddrinfo

# RFC 2544 benchmark range used by Windows TUN Fake-IP resolvers (never block as private SSRF)
_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")

_BINARY_CONTENT_PREFIXES = (
    "image/",
    "audio/",
    "video/",
    "font/",
)
_BINARY_CONTENT_EXACT = {
    "application/octet-stream",
    "application/zip",
    "application/x-zip-compressed",
    "application/gzip",
    "application/x-gzip",
    "application/x-tar",
    "application/x-rar-compressed",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/msword",
    "application/wasm",
}
_BINARY_MAGIC_PREFIXES = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"PK\x03\x04",
    b"\x1f\x8b\x08",
    b"Rar!\x1a\x07",
    b"\x00asm",
    b"wOFF",
    b"wOF2",
)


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


def detect_system_proxy(
    *,
    registry_proxies_fn: Callable[[], dict[str, str]] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Dynamically detect local proxy URL from env or OS registry without hardcoding vendor/port."""
    env_map = env if env is not None else os.environ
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
            return candidate, "env_proxy"

    reg_fn = registry_proxies_fn or getattr(urllib.request, "getproxies_registry", None)
    if callable(reg_fn):
        try:
            reg = reg_fn() or {}
            cand = str(reg.get("https") or reg.get("http") or "").strip()
            if cand:
                if "://" not in cand:
                    cand = "http://" + cand
                return cand, "wininet_system_proxy"
        except Exception:
            pass
    return "", "none"


def is_disallowed_target_url(url: str, *, allow_local: bool = False) -> tuple[bool, str]:
    """Validate URL scheme and block localhost/private/link-local SSRF targets unless allow_local=True."""
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return True, "malformed url"
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return True, f"disallowed scheme: {scheme or 'none'}"
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return True, "missing hostname"
    if allow_local:
        return False, ""
    if host in ("localhost", "localhost.localdomain", "ip6-localhost", "metadata.google.internal") or host.endswith(
        (".local", ".internal", ".localhost")
    ):
        return True, f"ssrf_blocked_host:{host}"
    try:
        ip_obj = ipaddress.ip_address(host)
        if ip_obj in _FAKE_IP_NET:
            return False, ""
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            return True, f"ssrf_blocked_ip:{host}"
    except ValueError:
        pass
    return False, ""


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, allow_local: bool = False, max_redirects: int = 5) -> None:
        super().__init__()
        self._allow_local = allow_local
        self.max_redirections = max_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        blocked, reason = is_disallowed_target_url(newurl, allow_local=self._allow_local)
        if blocked:
            raise urllib.error.URLError(f"redirect blocked ({reason}): {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError(f"redirect_blocked_for_api_call (HTTP {code}): {newurl}")


def resolve_transport(
    url: str,
    *,
    registry_proxies_fn: Callable[[], dict[str, str]] | None = None,
    env: Mapping[str, str] | None = None,
    allow_local: bool = False,
    follow_redirects: bool = True,
) -> tuple[urllib.request.OpenerDirector, str]:
    """4-level proxy-agnostic transport resolver (never hardcodes any proxy vendor or port)."""
    redir: urllib.request.HTTPRedirectHandler = (
        _SafeRedirectHandler(allow_local=allow_local) if follow_redirects else _NoRedirectHandler()
    )
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), redir), "local_direct"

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
                urllib.request.ProxyHandler({"http": explicit, "https": explicit}),
                redir,
            ),
            "env_proxy",
        )

    reg_fn = registry_proxies_fn or getattr(urllib.request, "getproxies_registry", None)
    if callable(reg_fn):
        try:
            reg = reg_fn() or {}
            if reg.get("https") or reg.get("http"):
                return (
                    urllib.request.build_opener(urllib.request.ProxyHandler(reg), redir),
                    "wininet_system_proxy",
                )
        except Exception:
            pass

    install_ipv4_first_dns()
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), redir), "tun_ipv4_first"


def tcp_probe(host: str, port: int, timeout_s: float = 0.3) -> tuple[bool, float, str]:
    t0 = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True, round((time.perf_counter() - t0) * 1000, 1), ""
    except OSError as exc:
        return False, round((time.perf_counter() - t0) * 1000, 1), repr(exc)


def _sniff_content_kind(content_type: str, head: bytes) -> tuple[bool, bool]:
    """Return (is_pdf, is_non_pdf_binary) from Content-Type header and leading magic bytes."""
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct == "application/pdf" or head.startswith(b"%PDF-"):
        return True, False
    if any(ct.startswith(pref) for pref in _BINARY_CONTENT_PREFIXES) or ct in _BINARY_CONTENT_EXACT:
        return False, True
    if any(head.startswith(magic) for magic in _BINARY_MAGIC_PREFIXES):
        return False, True
    if head and b"\x00" in head[:512]:
        return False, True
    return False, False


def _read_bounded(resp: Any, *, max_bytes: int, chunk_size: int = 65536) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    total = 0
    truncated = False
    while True:
        remaining = max_bytes - total
        if remaining <= 0:
            peek = resp.read(1)
            if peek:
                truncated = True
            break
        piece = resp.read(min(chunk_size, remaining))
        if not piece:
            break
        chunks.append(piece)
        total += len(piece)
    return b"".join(chunks), truncated


def _detect_charset(content_type: str, head_bytes: bytes) -> str:
    """Resolve response charset from Content-Type header or HTML <meta charset>, defaulting to utf-8."""
    m = re.search(r";\s*charset\s*=\s*\"?([^\s;\"]+)", content_type or "", re.I)
    if m:
        declared = m.group(1).strip().lower()
        if declared in ("gb2312", "gbk", "gb_2312-80"):
            return "gb18030"
        return declared
    ascii_head = head_bytes[:2048].decode("ascii", "ignore")
    m_meta = re.search(r"<meta[^>]+charset\s*=\s*[\"']?\s*([a-zA-Z0-9._-]+)", ascii_head, re.I)
    if m_meta:
        declared = m_meta.group(1).strip().lower()
        if declared in ("gb2312", "gbk", "gb_2312-80"):
            return "gb18030"
        return declared
    return "utf-8"


def decode_response_bytes(raw_bytes: bytes, content_type: str = "") -> tuple[str, str]:
    """Decode bytes using declared/meta charset (GB18030/UTF-8/etc.), falling back safely to UTF-8."""
    charset = _detect_charset(content_type, raw_bytes[:2048])
    try:
        return raw_bytes.decode(charset, "replace"), charset
    except LookupError:
        return raw_bytes.decode("utf-8", "replace"), "utf-8"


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
    max_bytes: int = 4 * 1024 * 1024,
    max_pdf_bytes: int = 10 * 1024 * 1024,
    allow_local: bool = False,
    allow_pdf: bool = False,
    follow_redirects: bool = True,
) -> dict[str, Any]:
    blocked, block_reason = is_disallowed_target_url(url, allow_local=allow_local)
    if blocked:
        return {
            "ok": False,
            "status": 0,
            "latency_ms": 0.0,
            "headers": {},
            "content_type": "",
            "body": "",
            "raw_bytes": b"",
            "is_pdf": False,
            "is_binary": False,
            "truncated_bytes": False,
            "transport_mode": "blocked",
            "error": block_reason,
        }

    opener, mode = resolve_transport(
        url,
        registry_proxies_fn=registry_proxies_fn,
        env=env,
        allow_local=allow_local,
        follow_redirects=follow_redirects,
    )
    req_headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AgentWebGateway/2.0"}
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
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            ct = str(resp_headers.get("content-type") or "")
            final_url = str(getattr(resp, "geturl", lambda: url)() or url)
            head = resp.read(2048)
            is_pdf, is_binary = _sniff_content_kind(ct, head)
            if is_binary:
                elapsed = round((time.perf_counter() - t0) * 1000, 1)
                return {
                    "ok": False,
                    "status": int(resp.status),
                    "latency_ms": elapsed,
                    "headers": resp_headers,
                    "content_type": ct,
                    "final_url": final_url,
                    "body": "",
                    "raw_bytes": b"",
                    "is_pdf": False,
                    "is_binary": True,
                    "truncated_bytes": False,
                    "transport_mode": mode,
                    "error": f"binary_content_skipped:{ct or 'octet-stream'}",
                }
            if is_pdf:
                if not allow_pdf:
                    elapsed = round((time.perf_counter() - t0) * 1000, 1)
                    return {
                        "ok": False,
                        "status": int(resp.status),
                        "latency_ms": elapsed,
                        "headers": resp_headers,
                        "content_type": ct or "application/pdf",
                        "final_url": final_url,
                        "body": "",
                        "raw_bytes": b"",
                        "is_pdf": True,
                        "is_binary": True,
                        "truncated_bytes": False,
                        "transport_mode": mode,
                        "error": "pdf_content_not_allowed",
                    }
                cap = max(len(head), int(max_pdf_bytes))
                rest, trunc = _read_bounded(resp, max_bytes=cap - len(head))
                pdf_bytes = head + rest
                elapsed = round((time.perf_counter() - t0) * 1000, 1)
                return {
                    "ok": True,
                    "status": int(resp.status),
                    "latency_ms": elapsed,
                    "headers": resp_headers,
                    "content_type": ct or "application/pdf",
                    "final_url": final_url,
                    "body": "",
                    "raw_bytes": pdf_bytes,
                    "bytes_read": len(pdf_bytes),
                    "is_pdf": True,
                    "is_binary": False,
                    "truncated_bytes": trunc,
                    "transport_mode": mode,
                    "error": "",
                }

            cap = max(len(head), int(max_bytes))
            rest, trunc = _read_bounded(resp, max_bytes=cap - len(head))
            raw_bytes = head + rest
            raw_text, detected_charset = decode_response_bytes(raw_bytes, ct)
            elapsed = round((time.perf_counter() - t0) * 1000, 1)
            return {
                "ok": True,
                "status": int(resp.status),
                "latency_ms": elapsed,
                "headers": resp_headers,
                "content_type": ct,
                "charset": detected_charset,
                "final_url": final_url,
                "body": raw_text,
                "raw_bytes": b"",
                "bytes_read": len(raw_bytes),
                "is_pdf": False,
                "is_binary": False,
                "truncated_bytes": trunc,
                "transport_mode": mode,
                "error": "",
            }
    except urllib.error.HTTPError as exc:
        elapsed = round((time.perf_counter() - t0) * 1000, 1)
        err_body = exc.read(1024).decode("utf-8", "replace")[:800] if exc.fp else ""
        return {
            "ok": False,
            "status": int(exc.code),
            "latency_ms": elapsed,
            "headers": {},
            "content_type": "",
            "body": scrub_text(err_body, secrets),
            "raw_bytes": b"",
            "is_pdf": False,
            "is_binary": False,
            "truncated_bytes": False,
            "transport_mode": mode,
            "error": scrub_text(f"HTTPError {exc.code}: {err_body[:240]}", secrets),
        }
    except Exception as exc:  # noqa: BLE001
        elapsed = round((time.perf_counter() - t0) * 1000, 1)
        return {
            "ok": False,
            "status": 0,
            "latency_ms": elapsed,
            "headers": {},
            "content_type": "",
            "body": "",
            "raw_bytes": b"",
            "is_pdf": False,
            "is_binary": False,
            "truncated_bytes": False,
            "transport_mode": mode,
            "error": scrub_text(repr(exc), secrets),
        }

"""Zero-code generic REST JSON search & fetch adapters driven declaratively by ChannelSpec.http."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable
import urllib.parse

from ..extractors import extract_domain, safe_json_loads
from ..registry import ChannelSpec


class SlidingWindowLimiter:
    """Thread-safe monotonic sliding-window QPS limiter."""

    def __init__(self, max_per_second: int = 5) -> None:
        self.max_per_second = max(0, int(max_per_second))
        self._lock = threading.Lock()
        self._starts: list[float] = []

    def acquire(self) -> None:
        if self.max_per_second <= 0:
            return
        while True:
            wait_s = 0.0
            with self._lock:
                now = time.monotonic()
                while self._starts and (now - self._starts[0]) >= 1.0:
                    self._starts.pop(0)
                if len(self._starts) < self.max_per_second:
                    self._starts.append(now)
                    return
                wait_s = max(0.01, 1.005 - (now - self._starts[0]))
            time.sleep(wait_s)


_LIMITERS_LOCK = threading.Lock()
_CHANNEL_LIMITERS: dict[str, SlidingWindowLimiter] = {}


def acquire_channel_qps(channel_id: str, qps: int) -> None:
    if qps <= 0:
        return
    with _LIMITERS_LOCK:
        lim = _CHANNEL_LIMITERS.get(channel_id)
        if lim is None:
            lim = SlidingWindowLimiter(max_per_second=qps)
            _CHANNEL_LIMITERS[channel_id] = lim
        else:
            lim.max_per_second = int(qps)
    lim.acquire()


def _dot_get(obj: Any, path: str) -> Any:
    if not path:
        return obj
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
        if cur is None:
            return None
    return cur


def _extract_field(item: dict[str, Any], field_spec: Any) -> str:
    if isinstance(field_spec, list):
        for cand in field_spec:
            val = _dot_get(item, str(cand))
            if val is not None and str(val).strip():
                return str(val).strip()
        return ""
    if isinstance(field_spec, str) and field_spec:
        val = _dot_get(item, field_spec)
        return str(val).strip() if val is not None else ""
    return ""


def _render_value(template: Any, variables: dict[str, Any]) -> Any:
    if isinstance(template, str):
        for k, v in variables.items():
            tok = "{{" + k + "}}"
            if template == tok:
                return v
        rendered = template
        for k, v in variables.items():
            rendered = rendered.replace("{{" + k + "}}", str(v))
        return rendered
    if isinstance(template, dict):
        out: dict[str, Any] = {}
        for k, v in template.items():
            rv = _render_value(v, variables)
            # Omit empty optional string fields (e.g. unset gl / tbs) so strict APIs never reject them
            if rv == "" and isinstance(v, str) and "{{" in v:
                continue
            out[k] = rv
        return out
    if isinstance(template, list):
        return [_render_value(x, variables) for x in template]
    return template


def _build_auth(
    auth_cfg: dict[str, Any],
    key: str,
    headers: dict[str, str],
    body: dict[str, Any] | None,
    url: str,
) -> tuple[str, dict[str, str], dict[str, Any] | None]:
    auth_type = str(auth_cfg.get("type") or "header_bearer").strip().lower()
    if not key:
        return url, headers, body
    if auth_type == "header_bearer":
        headers["Authorization"] = f"Bearer {key}"
    elif auth_type == "header":
        hdr_name = str(auth_cfg.get("name") or "X-API-Key")
        headers[hdr_name] = key
    elif auth_type == "body_key" and isinstance(body, dict):
        field_name = str(auth_cfg.get("name") or "api_key")
        body[field_name] = key
    elif auth_type == "query_param":
        param_name = str(auth_cfg.get("name") or "api_key")
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{urllib.parse.urlencode({param_name: key})}"
    return url, headers, body


def search_generic_http(
    spec: ChannelSpec,
    query: str,
    *,
    limit: int,
    market: str,
    recency: str,
    detail: str,
    creds: dict[str, str],
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    timeout_override: float | None = None,
) -> dict[str, Any]:
    """Execute any REST JSON search API declared via ChannelSpec.http with zero Python boilerplate."""
    key = creds.get(spec.auth_env, "").strip() if spec.auth_env else ""
    if spec.auth_env and (not spec.auth_optional) and (not key):
        return {"ok": False, "skipped": "missing_key", "status": 0, "items": [], "error": f"{spec.auth_env} missing"}

    http_cfg = spec.http or {}
    raw_url = str(http_cfg.get("url") or "").strip()
    if not raw_url:
        return {"ok": False, "skipped": "misconfigured_channel", "status": 0, "items": [], "error": f"{spec.id} missing http.url"}

    method = str(http_cfg.get("method") or "POST").strip().upper()
    recency_map = http_cfg.get("recency_map") if isinstance(http_cfg.get("recency_map"), dict) else {}
    rec_mapped = str(recency_map.get(recency, recency_map.get("", ""))) if recency_map else recency
    # ISO country normalization: UK -> gb for Google/Serper `gl`
    market_lower = market.strip().lower()
    if market_lower == "uk":
        market_lower = "gb"

    variables: dict[str, Any] = {
        "query": query,
        "query_encoded": urllib.parse.quote_plus(query),
        "limit": max(1, min(int(limit), 50)),
        "market": market.strip().upper(),
        "market_lower": market_lower,
        "recency": recency,
        "recency_mapped": rec_mapped,
    }

    url = str(_render_value(raw_url, variables))
    headers = {str(k): str(_render_value(v, variables)) for k, v in (http_cfg.get("headers") or {}).items()}
    body_tpl = http_cfg.get("body")
    json_body = _render_value(body_tpl, variables) if (method != "GET" and isinstance(body_tpl, dict)) else None
    url, headers, json_body = _build_auth(http_cfg.get("auth") or {}, key, headers, json_body, url)

    if spec.qps > 0:
        acquire_channel_qps(spec.id, spec.qps)

    timeout = float(timeout_override or spec.timeout_seconds or (config.get("network") or {}).get("default_timeout_seconds", 15.0))
    res = http_call(url, method=method, headers=headers, json_body=json_body, timeout=timeout, follow_redirects=False)
    if not res.get("ok"):
        return {
            "ok": False,
            "status": int(res.get("status") or 0),
            "items": [],
            "market_applied": False,
            "error": str(res.get("error") or f"{spec.id} HTTP error"),
        }

    data, jerr = safe_json_loads(res.get("body", ""), spec.id)
    if data is None:
        return {"ok": False, "status": int(res.get("status") or 0), "items": [], "market_applied": False, "error": jerr}

    resp_cfg = http_cfg.get("response") or {}
    raw_items = _dot_get(data, str(resp_cfg.get("items_path") or "results"))
    if not isinstance(raw_items, list):
        raw_items = []

    cap = 4000 if detail == "research" else 500
    items: list[dict[str, Any]] = []
    for raw_it in raw_items[:limit]:
        if not isinstance(raw_it, dict):
            continue
        item_url = _extract_field(raw_it, resp_cfg.get("url") or "url")
        if not item_url:
            continue
        items.append(
            {
                "rank": len(items) + 1,
                "title": _extract_field(raw_it, resp_cfg.get("title") or "title"),
                "url": item_url,
                "domain": extract_domain(item_url),
                "snippet": _extract_field(raw_it, resp_cfg.get("snippet") or ["snippet", "content", "description"])[:cap],
                "date": _extract_field(raw_it, resp_cfg.get("date") or "date"),
            }
        )

    cost_credits = float((spec.quota or {}).get("cost_per_call", 1.0)) if (items and spec.quota.get("unit", "credits") != "rmb") else 0.0
    cost_rmb = float((spec.quota or {}).get("cost_per_call", 0.0)) if (items and spec.quota.get("unit") == "rmb") else 0.0
    market_applied = bool(market_lower and spec.capabilities.get("supports_market"))
    return {
        "ok": bool(items),
        "status": 200,
        "items": items,
        "credits": cost_credits,
        "rmb": cost_rmb,
        "market_applied": market_applied,
        "error": "" if items else "empty results",
    }


def fetch_generic_http(
    spec: ChannelSpec,
    url: str,
    *,
    creds: dict[str, str],
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    timeout_override: float | None = None,
) -> dict[str, Any]:
    """Execute any REST JSON fetch/scrape API declared via ChannelSpec.http."""
    key = creds.get(spec.auth_env, "").strip() if spec.auth_env else ""
    if spec.auth_env and (not spec.auth_optional) and (not key):
        return {"ok": False, "skipped": "missing_key", "status": 0, "raw_html": "", "is_markdown": True, "error": f"{spec.auth_env} missing"}

    http_cfg = spec.http or {}
    raw_ep = str(http_cfg.get("url") or "").strip()
    if not raw_ep:
        return {"ok": False, "skipped": "misconfigured_channel", "status": 0, "raw_html": "", "is_markdown": True, "error": f"{spec.id} missing http.url"}

    method = str(http_cfg.get("method") or "POST").strip().upper()
    variables = {"url": url, "url_encoded": urllib.parse.quote(url, safe="")}
    ep = str(_render_value(raw_ep, variables))
    headers = {str(k): str(_render_value(v, variables)) for k, v in (http_cfg.get("headers") or {}).items()}
    body_tpl = http_cfg.get("body")
    json_body = _render_value(body_tpl, variables) if (method != "GET" and isinstance(body_tpl, dict)) else None
    ep, headers, json_body = _build_auth(http_cfg.get("auth") or {}, key, headers, json_body, ep)

    if spec.qps > 0:
        acquire_channel_qps(spec.id, spec.qps)

    timeout = float(timeout_override or spec.timeout_seconds or (config.get("network") or {}).get("fetch_l4_timeout_seconds", 30.0))
    res = http_call(ep, method=method, headers=headers, json_body=json_body, timeout=timeout, follow_redirects=False)
    if not res.get("ok"):
        return {
            "ok": False,
            "status": int(res.get("status") or 0),
            "raw_html": "",
            "is_markdown": True,
            "credits": 0.0,
            "rmb": 0.0,
            "error": str(res.get("error") or f"{spec.id} fetch error"),
        }

    resp_cfg = http_cfg.get("response") or {}
    if resp_cfg.get("format") == "raw_text":
        body = str(res.get("body") or "")
        cost_c = float((spec.quota or {}).get("cost_per_call", 0.0)) if body.strip() else 0.0
        return {"ok": bool(body.strip()), "status": 200, "raw_html": body, "title": "", "is_markdown": True, "credits": cost_c, "rmb": 0.0, "error": "" if body.strip() else "empty content"}

    data, jerr = safe_json_loads(res.get("body", ""), spec.id)
    if data is None:
        return {"ok": False, "status": int(res.get("status") or 0), "raw_html": "", "is_markdown": True, "credits": 0.0, "rmb": 0.0, "error": jerr}
    content = _extract_field(data, resp_cfg.get("content") or ["markdown", "content", "data.markdown"])
    title = _extract_field(data, resp_cfg.get("title") or ["title", "data.metadata.title"])
    cost_c = float((spec.quota or {}).get("cost_per_call", 1.0)) if content.strip() else 0.0
    return {
        "ok": bool(content.strip()),
        "status": 200,
        "raw_html": content,
        "title": title,
        "is_markdown": True,
        "credits": cost_c,
        "rmb": 0.0,
        "error": "" if content.strip() else "empty content",
    }

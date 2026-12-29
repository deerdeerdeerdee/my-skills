"""Native search adapters: Keenable, Tavily, Firecrawl v2, Exa, DeepSeek, and optional legacy SearXNG."""
from __future__ import annotations

import datetime as dt
from typing import Any, Callable
import urllib.parse

from ..extractors import extract_domain, safe_json_loads
from .generic_http import SlidingWindowLimiter, acquire_channel_qps

_DEEPSEEK_SEARCH_LIMITER = SlidingWindowLimiter(max_per_second=5)
_KEENABLE_SEARCH_LIMITER = SlidingWindowLimiter(max_per_second=10)

_RECENCY_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}
_FIRECRAWL_TBS = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m", "year": "qdr:y"}


def _recency_cutoff_date(recency: str, now_dt: dt.datetime) -> str:
    days = _RECENCY_DAYS.get(str(recency or "").strip().lower(), 0)
    if days <= 0:
        return ""
    cutoff = now_dt - dt.timedelta(days=days)
    return cutoff.strftime("%Y-%m-%d")


def _snippet_cap(detail: str) -> int:
    return 4000 if detail == "research" else 500


def search_searxng(
    query: str,
    *,
    intent: str,
    limit: int,
    recency: str,
    detail: str,
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    tcp_probe_fn: Callable[[str, int, float], tuple[bool, float, str]],
    timeout_override: float | None = None,
) -> dict[str, Any]:
    """Optional legacy SearXNG adapter (retired by default; surfaces unresponsive_engines if re-enabled)."""
    net_cfg = config.get("network") or {}
    base = str(net_cfg.get("searxng_url") or "http://127.0.0.1:8888").rstrip("/")
    parsed = urllib.parse.urlparse(base)
    host = parsed.hostname or "127.0.0.1"
    port = int(parsed.port or (443 if parsed.scheme == "https" else 80))
    probe_s = max(0.05, float(net_cfg.get("searxng_probe_timeout_ms", 300)) / 1000.0)
    ok_tcp, _, tcp_err = tcp_probe_fn(host, port, probe_s)
    if not ok_tcp:
        return {"ok": False, "skipped": "wsl_offline", "status": 0, "items": [], "market_applied": False, "error": f"SearXNG offline ({tcp_err})"}

    category = "it" if intent == "it_docs" else ("science" if intent == "science" else ("news" if intent == "news" else "general"))
    params: dict[str, str] = {"q": query, "format": "json", "categories": category}
    if category == "general":
        params["language"] = "zh-CN" if intent == "zh_supply" else "en"
    if recency in _RECENCY_DAYS:
        params["time_range"] = recency
    qs = urllib.parse.urlencode(params)
    timeout = float(timeout_override or net_cfg.get("default_timeout_seconds", 15.0))
    res = http_call(f"{base}/search?{qs}", method="GET", timeout=timeout, allow_local=True)
    if not res.get("ok"):
        return {"ok": False, "status": int(res.get("status") or 0), "items": [], "market_applied": False, "error": res.get("error", "searxng HTTP error")}
    data, jerr = safe_json_loads(res.get("body", ""), "searxng")
    if data is None:
        return {"ok": False, "status": int(res.get("status") or 0), "items": [], "market_applied": False, "error": jerr}
    raw_items = data.get("results", []) or []
    unresponsive = data.get("unresponsive_engines") or []
    cap = _snippet_cap(detail)
    items = [
        {
            "rank": i + 1,
            "title": str(it.get("title") or ""),
            "url": str(it.get("url") or ""),
            "domain": extract_domain(str(it.get("url") or "")),
            "snippet": str(it.get("content") or "")[:cap],
            "date": str(it.get("publishedDate") or ""),
            "engines": it.get("engines") or [],
        }
        for i, it in enumerate(raw_items[:limit])
        if it.get("url")
    ]
    min_results = int(net_cfg.get("searxng_min_results", 3))
    if not items:
        return {"ok": False, "skipped": "searxng_empty", "status": 200, "items": [], "unresponsive_engines": unresponsive, "market_applied": False, "error": "searxng returned 0 results"}
    if len(items) < min_results and limit >= min_results:
        return {
            "ok": False,
            "skipped": "searxng_thin_results",
            "status": 200,
            "items": items,
            "unresponsive_engines": unresponsive,
            "market_applied": False,
            "error": f"searxng returned only {len(items)} (< {min_results}) results; escalating",
        }
    return {"ok": True, "status": 200, "items": items, "credits": 0.0, "rmb": 0.0, "unresponsive_engines": unresponsive, "market_applied": False, "error": ""}


def search_keenable(
    query: str,
    *,
    intent: str,
    limit: int,
    recency: str,
    detail: str,
    now_dt: dt.datetime,
    creds: dict[str, str],
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    timeout_override: float | None = None,
) -> dict[str, Any]:
    key = creds.get("KEENABLE_API_KEY", "").strip()
    if not key:
        return {"ok": False, "skipped": "missing_key", "status": 0, "items": [], "market_applied": False, "error": "KEENABLE_API_KEY missing"}
    net_cfg = config.get("network") or {}
    timeout = float(timeout_override or net_cfg.get("default_timeout_seconds", 15.0))
    cap = _snippet_cap(detail)
    payload: dict[str, Any] = {
        "query": query,
        "mode": "pro",
        "max_results": max(1, min(limit, 50)),
        "snippet_max_length": max(180, min(cap, 10000)),
        "disable_cards": True,
    }
    cutoff = _recency_cutoff_date(recency, now_dt)
    if cutoff:
        payload["published_after"] = cutoff

    qps = int(net_cfg.get("keenable_search_qps", 10))
    if qps > 0:
        acquire_channel_qps("keenable", qps)

    res = http_call(
        "https://api.keenable.ai/v1/search",
        method="POST",
        headers={"X-API-Key": key},
        json_body=payload,
        timeout=timeout,
        follow_redirects=False,
    )
    if not res.get("ok"):
        return {"ok": False, "status": int(res.get("status") or 0), "items": [], "market_applied": False, "error": res.get("error", "keenable search error")}
    data, jerr = safe_json_loads(res.get("body", ""), "keenable")
    if data is None:
        return {"ok": False, "status": int(res.get("status") or 0), "items": [], "market_applied": False, "error": jerr}
    raw_items = data.get("results", []) or []
    items = [
        {
            "rank": i + 1,
            "title": str(it.get("title") or ""),
            "url": str(it.get("url") or ""),
            "domain": extract_domain(str(it.get("url") or "")),
            "snippet": str(it.get("snippet") or "")[:cap],
            "date": str(it.get("published_at") or it.get("acquired_at") or ""),
        }
        for i, it in enumerate(raw_items[:limit])
        if isinstance(it, dict) and it.get("url")
    ]
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    credits = float(usage.get("credits", 1.0)) if items else 0.0
    return {"ok": bool(items), "status": 200, "items": items, "credits": credits, "rmb": 0.0, "market_applied": False, "error": "" if items else "empty results"}


def search_tavily(
    query: str,
    *,
    intent: str,
    limit: int,
    recency: str,
    detail: str,
    creds: dict[str, str],
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    timeout_override: float | None = None,
) -> dict[str, Any]:
    key = creds.get("TAVILY_API_KEY", "").strip()
    if not key:
        return {"ok": False, "skipped": "missing_key", "status": 0, "items": [], "market_applied": False, "error": "TAVILY_API_KEY missing"}
    timeout = float(timeout_override or (config.get("network") or {}).get("default_timeout_seconds", 15.0))
    payload: dict[str, Any] = {
        "api_key": key,
        "query": query,
        "max_results": min(limit, 15),
        "search_depth": "basic",
    }
    if intent == "news":
        payload["topic"] = "news"
    if recency in _RECENCY_DAYS:
        payload["time_range"] = recency
        if intent == "news":
            payload["days"] = _RECENCY_DAYS[recency]
    res = http_call("https://api.tavily.com/search", method="POST", json_body=payload, timeout=timeout, follow_redirects=False)
    if not res.get("ok"):
        return {"ok": False, "status": int(res.get("status") or 0), "items": [], "market_applied": False, "error": res.get("error", "tavily error")}
    data, jerr = safe_json_loads(res.get("body", ""), "tavily")
    if data is None:
        return {"ok": False, "status": int(res.get("status") or 0), "items": [], "market_applied": False, "error": jerr}
    raw_items = data.get("results", []) or []
    cap = _snippet_cap(detail)
    items = [
        {
            "rank": i + 1,
            "title": str(it.get("title") or ""),
            "url": str(it.get("url") or ""),
            "domain": extract_domain(str(it.get("url") or "")),
            "snippet": str(it.get("content") or "")[:cap],
            "date": str(it.get("published_date") or ""),
            "score": it.get("score"),
        }
        for i, it in enumerate(raw_items[:limit])
        if it.get("url")
    ]
    return {"ok": bool(items), "status": 200, "items": items, "credits": 1.0 if items else 0.0, "rmb": 0.0, "market_applied": False, "error": "" if items else "empty results"}


def search_firecrawl_v2(
    query: str,
    *,
    limit: int,
    recency: str,
    detail: str,
    market: str = "",
    creds: dict[str, str],
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    timeout_override: float | None = None,
) -> dict[str, Any]:
    key = creds.get("FIRECRAWL_API_KEY", "").strip()
    if not key:
        return {"ok": False, "skipped": "missing_key", "status": 0, "items": [], "market_applied": False, "error": "FIRECRAWL_API_KEY missing"}
    timeout = float(timeout_override or (config.get("network") or {}).get("default_timeout_seconds", 15.0))
    cost_credits = float((config.get("budgets") or {}).get("firecrawl_search_cost_credits", 2.0))
    payload: dict[str, Any] = {"query": query, "limit": max(1, min(limit, 10))}
    if recency in _FIRECRAWL_TBS:
        payload["tbs"] = _FIRECRAWL_TBS[recency]
    market_applied = False
    if market and len(market.strip()) == 2:
        cc = "GB" if market.strip().upper() == "UK" else market.strip().upper()
        payload["country"] = cc
        market_applied = True
    res = http_call(
        "https://api.firecrawl.dev/v2/search",
        method="POST",
        headers={"Authorization": f"Bearer {key}"},
        json_body=payload,
        timeout=timeout,
        follow_redirects=False,
    )
    if not res.get("ok"):
        return {"ok": False, "status": int(res.get("status") or 0), "items": [], "market_applied": False, "error": res.get("error", "firecrawl v2 search error")}
    data, jerr = safe_json_loads(res.get("body", ""), "firecrawl_search")
    if data is None:
        return {"ok": False, "status": int(res.get("status") or 0), "items": [], "market_applied": False, "error": jerr}

    raw_data = data.get("data")
    if isinstance(raw_data, dict):
        raw_items = raw_data.get("web") or raw_data.get("results") or []
    elif isinstance(raw_data, list):
        raw_items = raw_data
    else:
        raw_items = data.get("results") or []

    cap = _snippet_cap(detail)
    items = [
        {
            "rank": i + 1,
            "title": str(it.get("title") or ""),
            "url": str(it.get("url") or ""),
            "domain": extract_domain(str(it.get("url") or "")),
            "snippet": str(it.get("description") or it.get("markdown") or it.get("snippet") or "")[:cap],
            "date": str(it.get("publishedTime") or it.get("date") or ""),
        }
        for i, it in enumerate(raw_items[:limit])
        if isinstance(it, dict) and it.get("url")
    ]
    return {
        "ok": bool(items),
        "status": 200,
        "items": items,
        "credits": cost_credits if items else 0.0,
        "rmb": 0.0,
        "market_applied": market_applied,
        "error": "" if items else "empty results",
    }


def search_exa(
    query: str,
    *,
    similar_url: str | None,
    limit: int,
    recency: str,
    detail: str,
    now_dt: dt.datetime,
    creds: dict[str, str],
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    timeout_override: float | None = None,
) -> dict[str, Any]:
    key = creds.get("EXA_API_KEY", "").strip()
    if not key:
        return {"ok": False, "skipped": "missing_key", "status": 0, "items": [], "market_applied": False, "error": "EXA_API_KEY missing"}
    timeout = float(timeout_override or (config.get("network") or {}).get("default_timeout_seconds", 15.0))
    cutoff = _recency_cutoff_date(recency, now_dt)
    if similar_url:
        endpoint = "https://api.exa.ai/findSimilar"
        payload: dict[str, Any] = {"url": similar_url, "numResults": min(limit, 20), "excludeSourceDomain": True}
    else:
        endpoint = "https://api.exa.ai/search"
        payload = {"query": query, "numResults": min(limit, 20)}
    if cutoff:
        payload["startPublishedDate"] = f"{cutoff}T00:00:00.000Z"
    res = http_call(endpoint, method="POST", headers={"x-api-key": key}, json_body=payload, timeout=timeout, follow_redirects=False)
    if not res.get("ok"):
        return {"ok": False, "status": int(res.get("status") or 0), "items": [], "market_applied": False, "error": res.get("error", "exa error")}
    data, jerr = safe_json_loads(res.get("body", ""), "exa")
    if data is None:
        return {"ok": False, "status": int(res.get("status") or 0), "items": [], "market_applied": False, "error": jerr}
    raw_items = data.get("results", []) or []
    cap = _snippet_cap(detail)
    items = [
        {
            "rank": i + 1,
            "title": str(it.get("title") or ""),
            "url": str(it.get("url") or ""),
            "domain": extract_domain(str(it.get("url") or "")),
            "snippet": str(it.get("text") or "")[:cap],
            "date": str(it.get("publishedDate") or ""),
        }
        for i, it in enumerate(raw_items[:limit])
        if it.get("url")
    ]
    return {"ok": bool(items), "status": 200, "items": items, "credits": 1.0 if items else 0.0, "rmb": 0.0, "market_applied": False, "error": "" if items else "empty results"}


def search_deepseek(
    query: str,
    *,
    limit: int,
    recency: str,
    detail: str,
    need_content: bool,
    ori_question: str,
    now_dt: dt.datetime,
    creds: dict[str, str],
    config: dict[str, Any],
    http_call: Callable[..., dict[str, Any]],
    timeout_override: float | None = None,
) -> dict[str, Any]:
    key = creds.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        return {"ok": False, "skipped": "missing_key", "status": 0, "items": [], "market_applied": False, "error": "DEEPSEEK_API_KEY missing"}
    budgets = config.get("budgets") or {}
    cost = float(budgets.get("deepseek_search_cost_rmb", 0.005))
    timeout = float(timeout_override or (config.get("network") or {}).get("default_timeout_seconds", 15.0))

    q_effective = query.strip()
    cutoff = _recency_cutoff_date(recency, now_dt)
    if cutoff and "after:" not in q_effective.lower():
        q_effective = f"{q_effective} after:{cutoff}"
    q_trim = q_effective[:128]
    body: dict[str, Any] = {
        "query": q_trim,
        "count": max(1, min(limit, 50)),
        "need_content": bool(need_content),
    }
    effective_ori = (ori_question or (query.strip() if len(query.strip()) > 128 else "")).strip()
    if effective_ori:
        body["ori_question"] = effective_ori[:128]

    qps = int((config.get("network") or {}).get("deepseek_search_qps", 5))
    if qps > 0:
        acquire_channel_qps("deepseek", qps)

    res = http_call(
        "https://api.deepseek.com/v1/tools/search",
        method="POST",
        headers={"Authorization": f"Bearer {key}"},
        json_body=body,
        timeout=timeout,
        follow_redirects=False,
    )
    if not res.get("ok"):
        return {"ok": False, "status": int(res.get("status") or 0), "items": [], "market_applied": False, "error": res.get("error", "deepseek search error")}
    data, jerr = safe_json_loads(res.get("body", ""), "deepseek")
    if data is None:
        return {"ok": False, "status": int(res.get("status") or 0), "items": [], "market_applied": False, "error": jerr}
    raw_items = data.get("results", []) or []
    is_research = detail == "research"
    cap = 4000 if is_research else 500

    items: list[dict[str, Any]] = []
    for i, it in enumerate(raw_items[:limit]):
        if not it.get("url"):
            continue
        raw_summary = str(it.get("summary") or it.get("snippet") or "")
        entry: dict[str, Any] = {
            "rank": i + 1,
            "title": str(it.get("title") or ""),
            "url": str(it.get("url") or ""),
            "domain": extract_domain(str(it.get("url") or "")),
            "snippet": raw_summary if is_research else raw_summary[:cap],
            "date": str(it.get("date") or it.get("published_time") or ""),
            "site_name": str(it.get("site_name") or ""),
            "rerank_score": it.get("rerank_score"),
            "authority": it.get("authority"),
        }
        if need_content and it.get("content"):
            entry["content"] = str(it.get("content"))[:8000]
        items.append(entry)

    billed = cost if items else 0.0
    return {"ok": bool(items), "status": 200, "items": items, "credits": 0.0, "rmb": billed, "market_applied": False, "error": "" if items else "empty results"}

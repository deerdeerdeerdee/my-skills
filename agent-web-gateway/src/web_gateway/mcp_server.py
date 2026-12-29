"""Concurrent Stdio JSON-RPC 2.0 MCP server exposing the 5 canonical gw_* tools (plus silent legacy aliases)."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import json
import sys
import threading
from typing import Any

from .config import MCP_PROTOCOL_VERSION, configure_utf8_stdio, get_package_version
from .gateway import WebGateway

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "gw_search",
        "description": (
            "Complementary & specialist multi-provider web search gateway with declarative channel routing, "
            "fidelity checks (site:/filetype: enforcement & invalid URL filtering), SQLite cache, and budget guardrails "
            "(Keenable -> LangSearch -> Tavily -> Serper -> Jina Search -> Firecrawl v2 -> DeepSeek; Exa reserved for lookalike). "
            "Prefer host-native search for routine queries when available & reliable; call gw_search for Chinese supply (zh_supply), "
            "complex site:/filetype: Dorks, semantic lookalikes (lookalike), recency filtering, batch queries, or native search fallback."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Single search query (supports site:/filetype:/after: operators) or seed URL for lookalike."},
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional batch of 1-5 queries executed concurrently and merged via round-robin URL deduplication.",
                },
                "intent": {
                    "type": "string",
                    "enum": ["general", "zh_supply", "lookalike", "company_verify", "it_docs", "science", "news", "google_serp"],
                    "default": "general",
                    "description": (
                        "general (default), zh_supply (Chinese/1688 via DeepSeek/Bocha), lookalike (Exa findSimilar), "
                        "company_verify (official domain check), it_docs, science, news, google_serp."
                    ),
                },
                "market": {"type": "string", "default": "", "description": "Optional ISO market code (e.g. UK, US, DE, JP, CN); forwarded to market-capable providers."},
                "limit": {"type": "integer", "default": 10, "description": "Max results (1-20)."},
                "recency": {
                    "type": "string",
                    "enum": ["", "day", "week", "month", "year"],
                    "default": "",
                    "description": "True upstream time filter passed to search providers.",
                },
                "detail": {
                    "type": "string",
                    "enum": ["compact", "research"],
                    "default": "compact",
                    "description": "compact (fast 500-char snippets) or research (full summaries, dates, authority/rerank scores).",
                },
                "profile": {
                    "type": "string",
                    "enum": ["fast", "balanced", "deep"],
                    "default": "balanced",
                    "description": "Execution profile controlling wall-clock budget and metered fallback: fast (15s), balanced (25s), deep (45s).",
                },
                "max_wait_s": {"type": "number", "description": "Optional total wall-clock ceiling in seconds."},
                "need_content": {
                    "type": "boolean",
                    "default": False,
                    "description": "Request full extracted page content when routed to DeepSeek Search (research mode).",
                },
                "ori_question": {
                    "type": "string",
                    "default": "",
                    "description": "Optional full user question forwarded to DeepSeek reranker when query is shortened.",
                },
                "bypass_cache": {"type": "boolean", "default": False, "description": "Skip SQLite cache and hit upstream live."},
                "fresh": {"type": "boolean", "default": False, "description": "Deprecated alias for bypass_cache."},
            },
        },
    },
    {
        "name": "gw_fetch",
        "description": (
            "Fetch one URL or a batch of 1-5 URLs (`urls`) through L1 Python (HTML-to-Markdown + pypdf PDF extraction) -> "
            "L2 Jina -> L3 Keenable -> L4 Bright Data / Firecrawl v2 with compressed 14d SQLite cache, negative cache for dead hosts, "
            "and profile-bounded wall-clock deadlines. Detects scanned PDFs (save_pdf=true -> multimodal subagent), "
            "extracts B2B contacts/directory entries, or design branding tokens (mode='branding')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Single URL to fetch."},
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional batch of 1-5 URLs fetched concurrently (same-domain serialized for politeness).",
                },
                "mode": {"type": "string", "enum": ["auto", "markdown", "contacts", "directory", "branding", "product"], "default": "auto"},
                "extract_media": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true (or mode='product'), extract product/equipment images, JSON-LD specs/prices/reviews, and Markdown spec tables alongside text.",
                },
                "profile": {
                    "type": "string",
                    "enum": ["fast", "balanced", "deep"],
                    "default": "balanced",
                    "description": "fast (18s ceiling, L1-L3 only), balanced (35s default), deep (60s full anti-bot cascade).",
                },
                "max_wait_s": {"type": "number", "description": "Optional total wall-clock ceiling per URL in seconds."},
                "max_chars": {"type": "integer", "default": 12000},
                "offset": {"type": "integer", "default": 0},
                "force_refresh": {"type": "boolean", "default": False},
                "save_pdf": {
                    "type": "boolean",
                    "default": False,
                    "description": "When fetching a scanned/visual PDF, save a local temp copy and return pdf_meta.local_pdf_path.",
                },
            },
        },
    },
    {
        "name": "gw_map",
        "description": "Discover internal URLs on a website: zero-cost robots.txt/sitemap.xml + homepage links first, with quota-guarded Firecrawl /v2/map fallback (respects 200-credit reserve floor).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "search": {"type": "string", "description": "Optional keyword filter for subpage URLs (e.g. wholesale, pricing, docs)."},
                "limit": {"type": "integer", "default": 50},
                "use_firecrawl": {"type": "boolean", "default": False, "description": "Skip local probe and query Firecrawl /v2/map directly."},
                "force_refresh": {"type": "boolean", "default": False},
            },
            "required": ["url"],
        },
    },
    {
        "name": "gw_maps_search",
        "description": "Prepare local business Google Maps discovery route (returns isolated read-only browser guidance with zero paid Maps API cost).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "market": {"type": "string", "default": ""},
                "limit": {"type": "integer", "default": 20},
            },
            "required": ["query"],
        },
    },
    {
        "name": "gw_quota_status",
        "description": "Report provider budgets (monthly/daily/one-time/metered), remaining free allowances, per-host usage, cache hit/paid-saved metrics, and active circuit breakers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "month_utc": {"type": "string", "description": "Optional YYYY-MM filter."},
            },
        },
    },
]

_TOOL_ALIASES = {
    "web_search": "gw_search",
    "web_fetch": "gw_fetch",
    "web_map": "gw_map",
    "web_maps_search": "gw_maps_search",
    "web_quota_status": "gw_quota_status",
}


def handle_mcp_request(gateway: WebGateway, msg: dict[str, Any]) -> dict[str, Any] | None:
    """Handle one JSON-RPC 2.0 MCP message deterministically (thread-safe)."""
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
                "serverInfo": {"name": "agent-web-gateway", "version": get_package_version()},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
    if method == "tools/call":
        raw_name = str(params.get("name") or "")
        tool_name = _TOOL_ALIASES.get(raw_name, raw_name)
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            if tool_name == "gw_search":
                raw_queries = args.get("queries")
                q_list = [str(x) for x in raw_queries] if isinstance(raw_queries, list) else None
                raw_wait = args.get("max_wait_s")
                out = gateway.web_search(
                    str(args.get("query") or ""),
                    queries=q_list,
                    intent=str(args.get("intent") or "general"),
                    market=str(args.get("market") or ""),
                    limit=int(args.get("limit") or 10),
                    bypass_cache=bool(args.get("bypass_cache", False)),
                    fresh=bool(args.get("fresh", False)),
                    recency=str(args.get("recency") or ""),
                    detail=str(args.get("detail") or "compact"),
                    need_content=bool(args.get("need_content", False)),
                    ori_question=str(args.get("ori_question") or ""),
                    profile=str(args.get("profile") or "balanced"),
                    max_wait_s=float(raw_wait) if raw_wait is not None else None,
                )
            elif tool_name == "gw_maps_search":
                out = gateway.web_maps_search(
                    str(args.get("query") or ""),
                    market=str(args.get("market") or ""),
                    limit=int(args.get("limit") or 20),
                )
            elif tool_name == "gw_fetch":
                raw_urls = args.get("urls")
                u_list = [str(x) for x in raw_urls] if isinstance(raw_urls, list) else None
                raw_wait = args.get("max_wait_s")
                out = gateway.web_fetch(
                    str(args.get("url") or ""),
                    urls=u_list,
                    mode=str(args.get("mode") or "auto"),
                    max_chars=int(args.get("max_chars") or 12000),
                    offset=int(args.get("offset") or 0),
                    force_refresh=bool(args.get("force_refresh", False)),
                    save_pdf=bool(args.get("save_pdf", False)),
                    profile=str(args.get("profile") or "balanced"),
                    max_wait_s=float(raw_wait) if raw_wait is not None else None,
                    extract_media=bool(args.get("extract_media", False)),
                )
            elif tool_name == "gw_map":
                out = gateway.web_map(
                    str(args.get("url") or ""),
                    search=str(args.get("search") or ""),
                    limit=int(args.get("limit") or 50),
                    use_firecrawl=bool(args.get("use_firecrawl", False)),
                    force_refresh=bool(args.get("force_refresh", False)),
                )
            elif tool_name == "gw_quota_status":
                out = gateway.web_quota_status(month_utc=args.get("month_utc"))
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": f"Unknown tool: {raw_name}"}, ensure_ascii=False)}],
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


def run_mcp_stdio(gateway: WebGateway, *, max_workers: int = 6) -> int:
    """Run concurrent JSON-RPC 2.0 MCP server over stdin/stdout with serialized response writes."""
    configure_utf8_stdio()
    reconf_in = getattr(sys.stdin, "reconfigure", None)
    if callable(reconf_in):
        try:
            reconf_in(encoding="utf-8", errors="replace")
        except Exception:
            pass

    write_lock = threading.Lock()

    def _emit(payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def _process(msg: dict[str, Any]) -> None:
        resp = handle_mcp_request(gateway, msg)
        if resp is not None:
            _emit(resp)

    in_flight: list[Future[Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as pool:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                _emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
                continue
            if not isinstance(msg, dict):
                continue
            # Handle lightweight control frames synchronously to preserve MCP handshake ordering
            if msg.get("method") in ("initialize", "ping", "tools/list"):
                _process(msg)
            else:
                in_flight.append(pool.submit(_process, msg))
                if len(in_flight) > 32:
                    in_flight = [f for f in in_flight if not f.done()]
        for f in in_flight:
            f.result()

    gateway.storage.flush_pending_hits()
    return 0

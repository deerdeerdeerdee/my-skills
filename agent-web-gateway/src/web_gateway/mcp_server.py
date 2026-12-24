"""Stdio JSON-RPC 2.0 MCP server exposing the 5 canonical gw_* tools (with silent legacy aliases)."""
from __future__ import annotations

import json
import sys
from typing import Any

from .config import MCP_PROTOCOL_VERSION, configure_utf8_stdio
from .gateway import WebGateway

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "gw_search",
        "description": (
            "Complementary & specialist web search gateway (SQLite cache + budget guardrails: "
            "SearXNG -> Keenable -> Tavily -> Firecrawl v2 -> DeepSeek; Exa reserved for lookalike). "
            "Prefer host-native search for routine queries when available & reliable; call gw_search when "
            "native search is unavailable/low-quality, or for Chinese supply/verification (zh_supply), "
            "semantic lookalikes (lookalike), IT docs (it_docs), recency filtering, or cached batch research."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Single search query (supports site:/after:/lang: operators) or seed URL for lookalike."},
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional batch of 1-5 queries executed concurrently and merged via round-robin URL deduplication.",
                },
                "intent": {
                    "type": "string",
                    "enum": ["general", "zh_supply", "lookalike", "company_verify", "it_docs", "news", "google_serp"],
                    "default": "general",
                    "description": (
                        "general (default: SearXNG->Keenable->Tavily->Firecrawl->DeepSeek), zh_supply (Chinese/CN sites via DeepSeek), "
                        "lookalike (Exa findSimilar), company_verify (entity/domain check), it_docs (developer docs), news."
                    ),
                },
                "market": {"type": "string", "default": "", "description": "Optional ISO market code (e.g. UK, US, CN); empty means global."},
                "limit": {"type": "integer", "default": 10, "description": "Max results (1-20)."},
                "recency": {
                    "type": "string",
                    "enum": ["", "day", "week", "month", "year"],
                    "default": "",
                    "description": "True upstream time filter passed to search providers (unlike bypass_cache).",
                },
                "detail": {
                    "type": "string",
                    "enum": ["compact", "research"],
                    "default": "compact",
                    "description": "compact (fast 500-char snippets) or research (full summaries, dates, authority/rerank scores).",
                },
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
            "Fetch a URL through zero-cost L1 Python (HTML-to-Markdown + lightweight pypdf PDF text extraction) -> "
            "L2 Jina -> L3 Keenable / Bright Data -> L4 DeepSeek / Firecrawl v2 fallback with compressed 14d SQLite cache. "
            "Detects scanned PDFs (is_likely_scanned=true -> delegate to isolated multimodal subagent with save_pdf=true), "
            "extracts B2B contacts/directory entries, or design branding tokens (mode='branding')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "mode": {"type": "string", "enum": ["auto", "markdown", "contacts", "directory", "branding"], "default": "auto"},
                "max_chars": {"type": "integer", "default": 12000},
                "offset": {"type": "integer", "default": 0},
                "force_refresh": {"type": "boolean", "default": False},
                "save_pdf": {
                    "type": "boolean",
                    "default": False,
                    "description": "When fetching a scanned/visual PDF, also save a local temp copy and return pdf_meta.local_pdf_path for a read-only multimodal subagent.",
                },
            },
            "required": ["url"],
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
        "description": "Report monthly provider budgets, remaining free allowances, per-host usage, cache hit/paid-saved metrics, and active circuit breakers or cycle-exhausted providers.",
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
                "serverInfo": {"name": "agent-web-gateway", "version": "0.4.2"},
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
                )
            elif tool_name == "gw_maps_search":
                out = gateway.web_maps_search(
                    str(args.get("query") or ""),
                    market=str(args.get("market") or ""),
                    limit=int(args.get("limit") or 20),
                )
            elif tool_name == "gw_fetch":
                out = gateway.web_fetch(
                    str(args.get("url") or ""),
                    mode=str(args.get("mode") or "auto"),
                    max_chars=int(args.get("max_chars") or 12000),
                    offset=int(args.get("offset") or 0),
                    force_refresh=bool(args.get("force_refresh", False)),
                    save_pdf=bool(args.get("save_pdf", False)),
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

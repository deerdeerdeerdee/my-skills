"""Stdio JSON-RPC 2.0 MCP server exposing the 4 whitelisted cg_* tools."""
from __future__ import annotations

import json
import sys
from typing import Any

from .config import MCP_PROTOCOL_VERSION, configure_utf8_stdio
from .gateway import ContactGateway

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "cg_people_search",
        "description": (
            "Zero-cost ($0) B2B decision-maker search by exact company domain (Apollo via Monid) "
            "and company name (LinkedIn free search), returning ranked candidates, titles, personal LinkedIn URLs, "
            "and Apollo email-availability flags with 30-day SQLite caching. Never consumes paid credits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "domain": {"type": "string", "default": "", "description": "Exact company domain (e.g. decocuir.com). Preferred over company name."},
                "company": {"type": "string", "default": "", "description": "Company display name for LinkedIn fallback search."},
                "titles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional target decision-maker job titles to boost relevance ranking.",
                },
                "location": {"type": "string", "default": "", "description": "Optional city/country hint for LinkedIn search."},
                "limit": {"type": "integer", "default": 8, "description": "Max ranked candidates (1-20)."},
                "include_linkedin_fallback": {"type": "boolean", "default": True},
                "bypass_cache": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "cg_email_enrich",
        "description": (
            "Zero-cost-first B2B work email waterfall: 30d SQLite cache -> Monid Free People Enrich ($0, 30/day) -> "
            "Hunter official free pool ($0) -> optional gated Apollo reveal via Monid ($0.026, BLOCKED unless allow_paid=true "
            "and within daily/monthly caps; mobile phone reveal permanently disabled). Always verifies DNS MX."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "domain": {"type": "string", "default": ""},
                "first_name": {"type": "string", "default": ""},
                "last_name": {"type": "string", "default": ""},
                "linkedin_url": {"type": "string", "default": ""},
                "apollo_person_id": {"type": "string", "default": ""},
                "allow_paid": {
                    "type": "boolean",
                    "default": False,
                    "description": "Default false ($0 only). Set true ONLY for high-value S/A targets when free sources fail.",
                },
                "verify_mx": {"type": "boolean", "default": True},
                "verify_hunter": {"type": "boolean", "default": False},
                "bypass_cache": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "cg_social_intel",
        "description": (
            "Zero-cost ($0, maxCost=0 hard-locked) whitelisted social intelligence via Monid free pool (200/day, 3d cache): "
            "search posts/comments/profiles/transcripts on Reddit, TikTok, YouTube, and X for buyer activity and product pain points."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "platform": {"type": "string", "enum": ["reddit", "tiktok", "youtube", "x"]},
                "action": {
                    "type": "string",
                    "default": "search",
                    "description": "Platform action: search, subreddit, post, comments, profile, videos, video, channel, transcript.",
                },
                "query": {"type": "string", "default": ""},
                "url": {"type": "string", "default": ""},
                "handle": {"type": "string", "default": ""},
                "subreddit": {"type": "string", "default": ""},
                "posted_within": {"type": "string", "default": "this-year", "enum": ["yesterday", "this-week", "this-month", "this-year", "all-time"]},
                "limit": {"type": "integer", "default": 8},
                "bypass_cache": {"type": "boolean", "default": False},
            },
            "required": ["platform"],
        },
    },
    {
        "name": "cg_quota_status",
        "description": "Return live balances & local usage ledger for Monid wallet, official Apollo monthly free credits, Hunter monthly credits, and cache stats.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "live": {"type": "boolean", "default": True, "description": "Query live upstream balances (0 credits)."},
            },
        },
    },
]


def _send(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_tool_call(gw: ContactGateway, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "cg_people_search":
        return gw.people_search(
            domain=str(args.get("domain") or ""),
            company=str(args.get("company") or ""),
            titles=args.get("titles"),
            location=str(args.get("location") or ""),
            limit=int(args.get("limit") or 8),
            include_linkedin_fallback=bool(args.get("include_linkedin_fallback", True)),
            bypass_cache=bool(args.get("bypass_cache", False)),
        )
    if name == "cg_email_enrich":
        return gw.email_enrich(
            domain=str(args.get("domain") or ""),
            first_name=str(args.get("first_name") or ""),
            last_name=str(args.get("last_name") or ""),
            linkedin_url=str(args.get("linkedin_url") or ""),
            apollo_person_id=str(args.get("apollo_person_id") or ""),
            allow_paid=bool(args.get("allow_paid", False)),
            verify_mx=bool(args.get("verify_mx", True)),
            verify_hunter=bool(args.get("verify_hunter", False)),
            bypass_cache=bool(args.get("bypass_cache", False)),
        )
    if name == "cg_social_intel":
        return gw.social_intel(
            platform=str(args.get("platform") or ""),
            action=str(args.get("action") or "search"),
            query=str(args.get("query") or ""),
            url=str(args.get("url") or ""),
            handle=str(args.get("handle") or ""),
            subreddit=str(args.get("subreddit") or ""),
            posted_within=str(args.get("posted_within") or "this-year"),
            limit=int(args.get("limit") or 8),
            bypass_cache=bool(args.get("bypass_cache", False)),
        )
    if name == "cg_quota_status":
        return gw.quota_status(live=bool(args.get("live", True)))
    return {"ok": False, "error": f"Unknown tool: {name}"}


def serve_stdio(*, state_dir: str | None = None) -> int:
    configure_utf8_stdio()
    gw = ContactGateway(state_dir=state_dir)
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        if not isinstance(req, dict):
            continue
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        if method == "notifications/initialized":
            continue
        if method == "initialize":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "contact-gateway", "version": "0.1.0"},
                    },
                }
            )
            continue
        if method == "tools/list":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}})
            continue
        if method == "tools/call":
            tname = str(params.get("name") or "")
            targs = params.get("arguments") or {}
            try:
                res = handle_tool_call(gw, tname, targs if isinstance(targs, dict) else {})
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                            "isError": False,
                        },
                    }
                )
            except Exception as exc:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                            "isError": True,
                        },
                    }
                )
            continue
        if req_id is not None:
            _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})
    return 0

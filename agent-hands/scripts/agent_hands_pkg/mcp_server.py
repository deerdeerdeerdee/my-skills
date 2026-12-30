"""Zero-dependency Lazy Stdio JSON-RPC 2.0 MCP server for Agent Hands v2.1 (<= 600 tokens schema)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

from . import __version__
from .commit_gate import CommitGate
from .config import load_config
from .detect import build_probe_report
from .fencing import create_production_fencer
from .router import resolve_identity_route
from .state_store import HandsStateStore

MCP_PROTOCOL_VERSION = "2024-11-05"

# Deliberately ultra-compact schemas to stay strictly <= 600 tokens across all 5 tools.
MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "hands_acquire",
        "description": "Acquire fenced surface lease & ticket for identity+effect+mode.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "identity": {"type": "string"},
                "effect": {"type": "string", "enum": ["read", "prefill", "write"], "default": "read"},
                "mode": {"type": "string", "enum": ["unattended", "interactive", "explicit_assist"], "default": "interactive"},
                "project_id": {"type": "string"},
                "ttl_seconds": {"type": "integer", "default": 180},
            },
            "required": ["identity", "project_id"],
        },
    },
    {
        "name": "hands_pulse",
        "description": "Renew lease heartbeat/TTL for an active ticket.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string"},
                "extend_seconds": {"type": "integer", "default": 180},
            },
            "required": ["ticket_id"],
        },
    },
    {
        "name": "hands_commit",
        "description": "Atomic commit gate (dispatching-first) or read-only reconcile for writes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "resolve"], "default": "status"},
                "idempotency_key": {"type": "string"},
                "human_decision": {"type": "string", "default": ""},
                "note": {"type": "string", "default": ""},
            },
            "required": ["idempotency_key"],
        },
    },
    {
        "name": "hands_release",
        "description": "Release ticket (root releases lease and reaps ephemeral resources).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string"},
            },
            "required": ["ticket_id"],
        },
    },
    {
        "name": "hands_events",
        "description": "Poll or ACK system/browser notification doorbell events.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["poll", "ack"], "default": "poll"},
                "consumer_id": {"type": "string"},
                "event_ids": {"type": "array", "items": {"type": "string"}},
                "limit": {"type": "integer", "default": 20},
            },
            "required": ["consumer_id"],
        },
    },
]


def estimate_schema_tokens() -> int:
    """Conservative ~4 chars/token upper-bound estimate for the full tools/list payload."""
    raw = json.dumps(MCP_TOOLS, ensure_ascii=False, separators=(",", ":"))
    return (len(raw) + 3) // 4


def handle_tool_call(
    name: str,
    args: dict[str, Any],
    *,
    home_dir: Path | None = None,
    events_bus: Any | None = None,
) -> dict[str, Any]:
    store = HandsStateStore(home_dir=home_dir)
    cfg = load_config(home_dir=home_dir)
    fencer = create_production_fencer(store, home_dir=home_dir)

    if name == "hands_acquire":
        probe = build_probe_report(cfg, include_host_scan=False)
        route = resolve_identity_route(
            str(args["identity"]),
            effect=str(args.get("effect") or "read"),
            mode=str(args.get("mode") or "interactive"),
            config=cfg,
            probe=probe,
            store=store,
        )
        if not route.get("allowed"):
            return {"ok": False, "route": route, "error_code": route.get("error_code", "route_denied")}
        acq = fencer.acquire_surface(
            str(route["surface_key"]),
            project_id=str(args["project_id"]),
            holder_host="mcp",
            allowed_effect=str(args.get("effect") or "read"),
            ttl_seconds=int(args.get("ttl_seconds") or 180),
            requires_new_chromium=bool(route.get("requires_new_chromium")),
        )
        return {**acq, "route": route}

    if name == "hands_pulse":
        return store.pulse_ticket(
            str(args["ticket_id"]),
            extend_seconds=int(args.get("extend_seconds") or 180),
        )

    if name == "hands_commit":
        gate = CommitGate(store)
        op = str(args.get("action") or "status").strip().lower()
        key = str(args["idempotency_key"])
        if op == "resolve":
            return gate.resolve_unresolved_action(
                idempotency_key=key,
                human_decision=str(args.get("human_decision") or ""),
                note=str(args.get("note") or ""),
            )
        act = store.get_action_by_idempotency_key(key)
        return {"ok": act is not None, "action": act}

    if name == "hands_release":
        return fencer.release_ticket_with_cleanup(str(args["ticket_id"]))

    if name == "hands_events":
        if events_bus is None:
            from .events_bus import NotificationBus

            events_bus = NotificationBus(store=store, config=cfg)
        op = str(args.get("op") or "poll").strip().lower()
        cid = str(args["consumer_id"])
        if op == "ack":
            return events_bus.ack_events(cid, list(args.get("event_ids") or []))
        return events_bus.poll_events(cid, limit=int(args.get("limit") or 20))

    return {"ok": False, "error_code": f"unknown_tool:{name}"}


def handle_rpc_request(
    req: dict[str, Any],
    *,
    home_dir: Path | None = None,
    events_bus: Any | None = None,
) -> dict[str, Any] | None:
    method = str(req.get("method") or "")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agent-hands", "version": __version__},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
    if method == "tools/call":
        tname = str(params.get("name") or "")
        targs = params.get("arguments") or {}
        try:
            res = handle_tool_call(tname, targs, home_dir=home_dir, events_bus=events_bus)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                    "isError": not bool(res.get("ok", True)),
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio(*, home_dir: Path | None = None) -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except json.JSONDecodeError:
            continue
        resp = handle_rpc_request(req, home_dir=home_dir)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0

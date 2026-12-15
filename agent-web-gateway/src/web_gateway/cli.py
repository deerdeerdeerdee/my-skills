"""CLI entrypoint for agent-web-gateway."""
from __future__ import annotations

import argparse
import json

from .config import configure_utf8_stdio, mask_secret
from .gateway import WebGateway
from .host_installer import init_gateway_home, install_mcp_configs, run_doctor
from .mcp_server import run_mcp_stdio
from .searxng_ops import query_wsl_keepalive_status, start_searxng, sync_searxng_config
from .transport import tcp_probe


def main() -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(
        description="Unified local cross-agent web search, HTML/PDF-to-Markdown extraction, and quota-governed MCP gateway"
    )
    parser.add_argument("--state-dir", help="Optional state directory override")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_search = sub.add_parser("search", help="Run routed web search (single --query or multi --queries)")
    p_search.add_argument("--query", default="")
    p_search.add_argument("--queries", nargs="+", default=None, help="Optional 1-5 concurrent queries merged round-robin")
    p_search.add_argument(
        "--intent",
        default="general",
        choices=["general", "zh_supply", "lookalike", "company_verify", "it_docs", "news", "google_serp"],
    )
    p_search.add_argument("--market", default="")
    p_search.add_argument("--limit", type=int, default=10)
    p_search.add_argument("--recency", default="", choices=["", "day", "week", "month", "year"])
    p_search.add_argument("--detail", default="compact", choices=["compact", "research"])
    p_search.add_argument("--need-content", action="store_true")
    p_search.add_argument("--ori-question", default="")
    p_search.add_argument("--bypass-cache", action="store_true")
    p_search.add_argument("--fresh", action="store_true", help="Alias for --bypass-cache")

    p_maps = sub.add_parser("maps", help="Prepare Google Maps browser handoff URL")
    p_maps.add_argument("--query", required=True)
    p_maps.add_argument("--market", default="")
    p_maps.add_argument("--limit", type=int, default=20)

    p_fetch = sub.add_parser("fetch", help="Fetch and normalize URL (HTML or PDF) to Markdown, contacts, directory, or branding")
    p_fetch.add_argument("--url", required=True)
    p_fetch.add_argument("--mode", default="auto", choices=["auto", "markdown", "contacts", "directory", "branding"])
    p_fetch.add_argument("--max-chars", type=int, default=12000)
    p_fetch.add_argument("--offset", type=int, default=0)
    p_fetch.add_argument("--force-refresh", action="store_true")
    p_fetch.add_argument("--save-pdf", action="store_true")

    p_map = sub.add_parser("map", help="Discover internal URLs on a website (zero-cost sitemap/links first, Firecrawl /v2/map fallback)")
    p_map.add_argument("--url", required=True)
    p_map.add_argument("--search", default="")
    p_map.add_argument("--limit", type=int, default=50)
    p_map.add_argument("--use-firecrawl", action="store_true")
    p_map.add_argument("--force-refresh", action="store_true")

    p_quota = sub.add_parser("quota", help="Show monthly quota, per-host usage, cache metrics, and calibrate remaining allowances")
    p_quota.add_argument("--month", default=None)
    p_quota.add_argument("--set-remaining", nargs=2, metavar=("PROVIDER", "VALUE"), help="Calibrate remaining allowance for a provider family (e.g. firecrawl 850)")
    p_quota.add_argument("--reset-breaker", default="", help="Clear cooldown/exhausted state for a provider")

    sub.add_parser("health", help="Print masked credential readiness and one-line health summary")

    p_purge = sub.add_parser("cache-purge", help="Purge expired, corrupt (garbled PDF/oversized), or all cache entries and VACUUM")
    p_purge.add_argument("--all", action="store_true")
    p_purge.add_argument("--corrupt", action="store_true", help="Remove expired, garbled PDF/binary, and oversized (>500KB) entries")
    p_purge.add_argument("--no-vacuum", action="store_true")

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

    p_sx = sub.add_parser("searxng", help="Manage local SearXNG L0 metasearch container and Windows WSL2 silent keep-alive")
    sx_sub = p_sx.add_subparsers(dest="sx_cmd", required=True)
    p_sx_sync = sx_sub.add_parser("sync", help="Regenerate docker-compose.yml & searxng-settings.yml with dynamically detected proxy")
    p_sx_sync.add_argument("--proxy", default=None, help="Optional explicit proxy URL override (empty string for direct)")
    p_sx_up = sx_sub.add_parser("up", help="Sync config and start agent-web-gateway-searxng container")
    p_sx_up.add_argument("--wsl-distro", default="Ubuntu")
    p_sx_up.add_argument("--proxy", default=None)
    p_sx_up.add_argument("--autostart", action="store_true", help="Also register Windows silent logon WSL2 keep-alive task")
    sx_sub.add_parser("status", help="Probe local SearXNG port and Windows WSL2 keep-alive task")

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
    if args.cmd == "searxng":
        if args.sx_cmd == "sync":
            res = sync_searxng_config(state_dir=args.state_dir, proxy_override=args.proxy, force=True)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        if args.sx_cmd == "up":
            res = start_searxng(
                state_dir=args.state_dir,
                wsl_distro=args.wsl_distro,
                proxy_override=args.proxy,
                autostart=bool(args.autostart),
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        if args.sx_cmd == "status":
            ok, lat, err = tcp_probe("127.0.0.1", 8888, 0.5)
            res = {"ok": True, "reachable": ok, "latency_ms": lat, "error": err, "keepalive": query_wsl_keepalive_status()}
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
    if args.cmd == "doctor":
        res = run_doctor(state_dir=args.state_dir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    gw = WebGateway(state_dir=args.state_dir)

    if args.cmd == "mcp":
        return run_mcp_stdio(gw)
    if args.cmd == "search":
        res = gw.web_search(
            args.query,
            queries=args.queries,
            intent=args.intent,
            market=args.market,
            limit=args.limit,
            bypass_cache=bool(args.bypass_cache),
            fresh=bool(args.fresh),
            recency=args.recency,
            detail=args.detail,
            need_content=bool(args.need_content),
            ori_question=args.ori_question,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "maps":
        res = gw.web_maps_search(args.query, market=args.market, limit=args.limit)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "fetch":
        res = gw.web_fetch(
            args.url,
            mode=args.mode,
            max_chars=args.max_chars,
            offset=args.offset,
            force_refresh=bool(args.force_refresh),
            save_pdf=bool(args.save_pdf),
        )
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
        if args.set_remaining:
            prov, val_str = args.set_remaining
            gw.storage.set_quota_override(prov, float(val_str), month_utc=args.month)
        if args.reset_breaker:
            gw.storage.clear_health(args.reset_breaker.strip().lower())
        res = gw.web_quota_status(month_utc=args.month)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "health":
        res = gw.web_quota_status()
        res["credentials_masked"] = {k: mask_secret(v) for k, v in gw.creds.items() if k != "FIRECRAWL_CREDITS_REMAINING"}
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "cache-purge":
        mode = "all" if args.all else ("corrupt" if args.corrupt else "expired")
        res = gw.storage.purge_cache(mode=mode, vacuum=not args.no_vacuum)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

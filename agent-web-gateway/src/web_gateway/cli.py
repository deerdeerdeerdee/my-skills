"""CLI entrypoint for agent-web-gateway v1.0."""
from __future__ import annotations

import argparse
import json

from .config import configure_utf8_stdio, get_package_version, mask_secret
from .gateway import WebGateway
from .host_installer import init_gateway_home, install_mcp_configs, run_doctor
from .mcp_server import run_mcp_stdio
from .registry import VALID_STATUSES
from .searxng_ops import query_wsl_keepalive_status, retire_searxng, start_searxng, sync_searxng_config
from .transport import tcp_probe


def _run_contract_test(gw: WebGateway) -> dict[str, Any]:
    """Deterministic zero-network self-check of gateway schemas, routing, and registry integrity."""
    checks: list[dict[str, Any]] = []
    # 1. Registry sanity
    all_ch = gw.registry.all_channels(include_retired=True)
    checks.append({"check": "registry_loaded", "ok": len(all_ch) >= 10, "count": len(all_ch)})
    # 2. SearXNG retired by default unless explicitly overridden
    sx = gw.registry.get("searxng")
    checks.append({"check": "searxng_entry_present", "ok": sx is not None, "status": sx.status if sx else ""})
    # 3. Search routes exist
    routes = gw.config.get("search_routes") or {}
    req_intents = ("general", "zh_supply", "company_verify", "lookalike", "it_docs", "news")
    missing_intents = [k for k in req_intents if not routes.get(k)]
    checks.append({"check": "search_routes_complete", "ok": not missing_intents, "missing": missing_intents})
    # 4. Profiles exist
    profs = gw.config.get("profiles") or {}
    checks.append({"check": "profiles_complete", "ok": all(p in profs for p in ("fast", "balanced", "deep"))})
    # 5. Quota status contract keys
    q = gw.web_quota_status()
    req_q_keys = ("exists", "version", "budgets", "providers", "hosts", "breakers", "summary_line")
    checks.append({"check": "quota_contract_keys", "ok": all(k in q for k in req_q_keys)})
    return {"ok": all(c["ok"] for c in checks), "version": get_package_version(), "checks": checks}


def main() -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(
        description="Unified global CLI & concurrent 5-tool MCP web search/fetch/map gateway"
    )
    parser.add_argument("--version", action="version", version=f"agent-web-gateway {get_package_version()}")
    parser.add_argument("--state-dir", help="Optional state directory override")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_search = sub.add_parser("search", help="Run capability-routed web search (single --query or multi --queries)")
    p_search.add_argument("--query", default="")
    p_search.add_argument("--queries", nargs="+", default=None, help="Optional 1-5 concurrent queries merged round-robin")
    p_search.add_argument(
        "--intent",
        default="general",
        choices=["general", "zh_supply", "lookalike", "company_verify", "it_docs", "science", "news", "google_serp"],
    )
    p_search.add_argument("--market", default="")
    p_search.add_argument("--limit", type=int, default=10)
    p_search.add_argument("--recency", default="", choices=["", "day", "week", "month", "year"])
    p_search.add_argument("--detail", default="compact", choices=["compact", "research"])
    p_search.add_argument("--profile", default="balanced", choices=["fast", "balanced", "deep"])
    p_search.add_argument("--max-wait", type=float, default=None)
    p_search.add_argument("--need-content", action="store_true")
    p_search.add_argument("--ori-question", default="")
    p_search.add_argument("--bypass-cache", action="store_true")
    p_search.add_argument("--fresh", action="store_true", help="Alias for --bypass-cache")

    p_maps = sub.add_parser("maps", help="Prepare Google Maps browser handoff URL")
    p_maps.add_argument("--query", required=True)
    p_maps.add_argument("--market", default="")
    p_maps.add_argument("--limit", type=int, default=20)

    p_fetch = sub.add_parser("fetch", help="Fetch and normalize one URL or 1-5 --urls (HTML or PDF)")
    p_fetch.add_argument("--url", default="")
    p_fetch.add_argument("--urls", nargs="+", default=None, help="Optional batch of 1-5 URLs")
    p_fetch.add_argument("--mode", default="auto", choices=["auto", "markdown", "contacts", "directory", "branding", "product"])
    p_fetch.add_argument("--extract-media", action="store_true", help="Extract product/equipment images, JSON-LD specs/prices/reviews, and spec tables")
    p_fetch.add_argument("--profile", default="balanced", choices=["fast", "balanced", "deep"])
    p_fetch.add_argument("--max-wait", type=float, default=None)
    p_fetch.add_argument("--max-chars", type=int, default=12000)
    p_fetch.add_argument("--offset", type=int, default=0)
    p_fetch.add_argument("--force-refresh", action="store_true")
    p_fetch.add_argument("--save-pdf", action="store_true")

    p_map = sub.add_parser("map", help="Discover internal URLs on a website")
    p_map.add_argument("--url", required=True)
    p_map.add_argument("--search", default="")
    p_map.add_argument("--limit", type=int, default=50)
    p_map.add_argument("--use-firecrawl", action="store_true")
    p_map.add_argument("--force-refresh", action="store_true")

    p_quota = sub.add_parser("quota", help="Show provider budgets, per-host usage, cache metrics, and calibrate remaining allowances")
    p_quota.add_argument("--month", default=None)
    p_quota.add_argument("--set-remaining", nargs=2, metavar=("FAMILY", "VALUE"), help="Delta-safe calibrate remaining allowance (e.g. firecrawl 470)")
    p_quota.add_argument("--reset-breaker", default="", help="Clear cooldown/exhausted state for a provider or family")

    sub.add_parser("health", help="Print masked credential readiness and one-line health summary")

    p_ch = sub.add_parser("channels", help="Inspect, probe, enable, or retire channels in the declarative registry")
    ch_sub = p_ch.add_subparsers(dest="ch_cmd", required=True)
    p_ch_ls = ch_sub.add_parser("list", help="List all channels, lifecycle status, configuration, and monthly success rates")
    p_ch_ls.add_argument("--active-only", action="store_true")
    p_ch_pr = ch_sub.add_parser("probe", help="Run capability & fidelity probes against a channel")
    p_ch_pr.add_argument("channel_id")
    p_ch_st = ch_sub.add_parser("set-status", help="Set channel lifecycle status (probation|active|drained|retired)")
    p_ch_st.add_argument("channel_id")
    p_ch_st.add_argument("status", choices=list(VALID_STATUSES))

    p_purge = sub.add_parser("cache-purge", help="Purge expired, corrupt (garbled PDF / broken URLs / site violations), or all cache entries and VACUUM")
    p_purge.add_argument("--all", action="store_true")
    p_purge.add_argument("--corrupt", action="store_true")
    p_purge.add_argument("--no-vacuum", action="store_true")

    p_init = sub.add_parser("init", help="Initialize ~/.web-gateway home, templates, and optional key/DB migration")
    p_init.add_argument("--from-env", default="")
    p_init.add_argument("--from-db", default="")
    p_init.add_argument("--with-searxng", action="store_true")
    p_init.add_argument("--force", action="store_true")

    p_inst = sub.add_parser("install-mcp", help="Mount web-gateway stdio MCP into Antigravity, Claude Code, Codex, and/or DeepSeek Harness")
    p_inst.add_argument("--targets", default="agy,claude,codex,dsh")
    p_inst.add_argument("--all", action="store_true")
    p_inst.add_argument("--dsh-profiles", default="desktop,web,headless")
    p_inst.add_argument("--command", default="")
    p_inst.add_argument("--mcp-state-dir", default="")
    p_inst.add_argument("--dry-run", action="store_true")

    p_sx = sub.add_parser("searxng", help="Legacy/optional SearXNG container management (retired by default in v1.0)")
    sx_sub = p_sx.add_subparsers(dest="sx_cmd", required=True)
    p_sx_sync = sx_sub.add_parser("sync", help="Regenerate docker-compose.yml & searxng-settings.yml")
    p_sx_sync.add_argument("--proxy", default=None)
    p_sx_up = sx_sub.add_parser("up", help="Start legacy SearXNG container")
    p_sx_up.add_argument("--wsl-distro", default="Ubuntu")
    p_sx_up.add_argument("--proxy", default=None)
    p_sx_up.add_argument("--autostart", action="store_true")
    sx_sub.add_parser("status", help="Check legacy SearXNG port and keepalive task")
    p_sx_ret = sx_sub.add_parser("retire", help="Stop/remove SearXNG containers and remove Windows logon keepalive")
    p_sx_ret.add_argument("--wsl-distro", default="Ubuntu")

    p_doc = sub.add_parser("doctor", help="Diagnose gateway home, channels, routing, transport, DB quota, and MCP mounts")
    p_doc.add_argument("--live", action="store_true", help="Also run live search probes against configured active channels")

    sub.add_parser("contract-test", help="Run zero-network contract self-check for schemas, routes, and registry")
    sub.add_parser("mcp", help="Run concurrent 5-tool JSON-RPC 2.0 MCP server on stdin/stdout")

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
            res = start_searxng(state_dir=args.state_dir, wsl_distro=args.wsl_distro, proxy_override=args.proxy, autostart=bool(args.autostart))
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        if args.sx_cmd == "status":
            ok, lat, err = tcp_probe("127.0.0.1", 8888, 0.5)
            res = {"ok": True, "reachable": ok, "latency_ms": lat, "error": err, "keepalive": query_wsl_keepalive_status()}
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.sx_cmd == "retire":
            res = retire_searxng(state_dir=args.state_dir, wsl_distro=args.wsl_distro)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
    if args.cmd == "doctor":
        res = run_doctor(state_dir=args.state_dir, live=bool(args.live))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    gw = WebGateway(state_dir=args.state_dir)

    if args.cmd == "mcp":
        return run_mcp_stdio(gw)
    if args.cmd == "contract-test":
        res = _run_contract_test(gw)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "channels":
        if args.ch_cmd == "list":
            rows = gw.list_channels(include_retired=not bool(args.active_only))
            print(json.dumps({"ok": True, "version": get_package_version(), "channels": rows}, ensure_ascii=False, indent=2))
            return 0
        if args.ch_cmd == "probe":
            res = gw.probe_channel(args.channel_id)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        if args.ch_cmd == "set-status":
            res = gw.registry.set_status(args.channel_id, args.status)
            if args.status == "active":
                gw.storage.clear_health(args.channel_id)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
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
            profile=args.profile,
            max_wait_s=args.max_wait,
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
            urls=args.urls,
            mode=args.mode,
            max_chars=args.max_chars,
            offset=args.offset,
            force_refresh=bool(args.force_refresh),
            save_pdf=bool(args.save_pdf),
            profile=args.profile,
            max_wait_s=args.max_wait,
            extract_media=bool(args.extract_media),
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
            fam, val_str = args.set_remaining
            fam_clean = fam.strip().lower()
            members = gw.registry.family_providers(fam_clean) or None
            unit = "rmb" if fam_clean == "deepseek" else "credits"
            gw.storage.set_quota_override(fam_clean, float(val_str), month_utc=args.month, family_members=members, unit=unit)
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

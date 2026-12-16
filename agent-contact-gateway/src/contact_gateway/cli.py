"""CLI entrypoint for agent-contact-gateway (contact-gateway / cgate)."""
from __future__ import annotations

import argparse
import json
from typing import Any

from .config import configure_utf8_stdio
from .gateway import ContactGateway
from .host_installer import init_gateway_home, install_mcp_configs, run_doctor
from .mcp_server import serve_stdio


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(prog="contact-gateway", description="Unified B2B contact discovery, email waterfall & free social intel gateway.")
    parser.add_argument("--state-dir", default="", help="Override ~/.contact-gateway state directory")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize ~/.contact-gateway home directory")
    p_init.add_argument("--from-env", default="", help="Import allowlisted keys (MONID/APOLLO/HUNTER) from an existing .env file")
    p_init.add_argument("--force", action="store_true")

    p_mcp_inst = sub.add_parser("install-mcp", help="Mount contact-gateway stdio MCP into Antigravity, Claude Code, Codex, and DSH")
    p_mcp_inst.add_argument("--all", action="store_true", help="Install into all 4 hosts (agy, claude, codex, dsh)")
    p_mcp_inst.add_argument("--targets", nargs="*", default=[], help="Specific hosts: agy claude codex dsh")
    p_mcp_inst.add_argument("--dry-run", action="store_true")

    p_doc = sub.add_parser("doctor", help="Check credentials, live balances, local ledger, and MCP host wiring")
    p_doc.add_argument("--offline", action="store_true", help="Skip live upstream API checks")

    p_q = sub.add_parser("quota", help="Show live balances and local daily/monthly spend ledger")
    p_q.add_argument("--offline", action="store_true")

    p_ps = sub.add_parser("people-search", help="L1 zero-cost ($0) decision-maker search by domain/company")
    p_ps.add_argument("--domain", default="")
    p_ps.add_argument("--company", default="")
    p_ps.add_argument("--titles", nargs="*", default=[])
    p_ps.add_argument("--location", default="")
    p_ps.add_argument("--limit", type=int, default=8)
    p_ps.add_argument("--no-linkedin", action="store_true")
    p_ps.add_argument("--bypass-cache", action="store_true")

    p_ee = sub.add_parser("email-enrich", help="Zero-cost-first email enrichment waterfall + MX verify")
    p_ee.add_argument("--domain", default="")
    p_ee.add_argument("--first-name", default="")
    p_ee.add_argument("--last-name", default="")
    p_ee.add_argument("--linkedin-url", default="")
    p_ee.add_argument("--apollo-person-id", default="")
    p_ee.add_argument("--allow-paid", action="store_true", help="Allow gated $0.026 Apollo reveal via Monid if free pools fail")
    p_ee.add_argument("--no-mx", action="store_true")
    p_ee.add_argument("--verify-hunter", action="store_true")
    p_ee.add_argument("--bypass-cache", action="store_true")

    p_ce = sub.add_parser("company-enrich", help="Enrich company firmographics via official Apollo API (1 credit, 30d cache)")
    p_ce.add_argument("--domain", required=True)
    p_ce.add_argument("--bypass-cache", action="store_true")

    p_si = sub.add_parser("social-intel", help="Zero-cost ($0) social search/comments/transcripts via Monid free pool")
    p_si.add_argument("--platform", required=True, choices=["reddit", "tiktok", "youtube", "x"])
    p_si.add_argument("--action", default="search")
    p_si.add_argument("--query", default="")
    p_si.add_argument("--url", default="")
    p_si.add_argument("--handle", default="")
    p_si.add_argument("--subreddit", default="")
    p_si.add_argument("--posted-within", default="this-year")
    p_si.add_argument("--limit", type=int, default=8)
    p_si.add_argument("--bypass-cache", action="store_true")

    p_cp = sub.add_parser("cache-purge", help="Purge expired or all SQLite cache entries")
    p_cp.add_argument("--all", action="store_true")
    p_cp.add_argument("--namespace", default="")

    sub.add_parser("mcp", help="Run stdio JSON-RPC 2.0 MCP server")

    args = parser.parse_args(argv)
    sdir = args.state_dir or None

    if args.cmd == "mcp":
        return serve_stdio(state_dir=sdir)
    if args.cmd == "init":
        res = init_gateway_home(state_dir=sdir, from_env=args.from_env or None, force=args.force)
        _print_json(res)
        return 0
    if args.cmd == "install-mcp":
        tgts = ("agy", "claude", "codex", "dsh") if args.all or not args.targets else tuple(args.targets)
        res = install_mcp_configs(targets=tgts, state_dir=sdir, dry_run=args.dry_run)
        _print_json(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "doctor":
        res = run_doctor(state_dir=sdir, live=not args.offline)
        _print_json(res)
        return 0 if res.get("ok") else 1

    gw = ContactGateway(state_dir=sdir)
    if args.cmd == "quota":
        res = gw.quota_status(live=not args.offline)
    elif args.cmd == "people-search":
        res = gw.people_search(
            domain=args.domain,
            company=args.company,
            titles=args.titles,
            location=args.location,
            limit=args.limit,
            include_linkedin_fallback=not args.no_linkedin,
            bypass_cache=args.bypass_cache,
        )
    elif args.cmd == "email-enrich":
        res = gw.email_enrich(
            domain=args.domain,
            first_name=args.first_name,
            last_name=args.last_name,
            linkedin_url=args.linkedin_url,
            apollo_person_id=args.apollo_person_id,
            allow_paid=args.allow_paid,
            verify_mx=not args.no_mx,
            verify_hunter=args.verify_hunter,
            bypass_cache=args.bypass_cache,
        )
    elif args.cmd == "company-enrich":
        res = gw.company_enrich(domain=args.domain, bypass_cache=args.bypass_cache)
    elif args.cmd == "social-intel":
        res = gw.social_intel(
            platform=args.platform,
            action=args.action,
            query=args.query,
            url=args.url,
            handle=args.handle,
            subreddit=args.subreddit,
            posted_within=args.posted_within,
            limit=args.limit,
            bypass_cache=args.bypass_cache,
        )
    elif args.cmd == "cache-purge":
        removed = gw.storage.purge_cache(expired_only=not args.all, namespace=args.namespace)
        res = {"ok": True, "removed": removed}
    else:
        res = {"ok": False, "error": f"Unknown command: {args.cmd}"}

    _print_json(res)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

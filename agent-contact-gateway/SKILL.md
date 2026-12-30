---
name: agent-contact-gateway
description: >-
  Set up, operate, or diagnose the unified cross-agent B2B contact discovery,
  zero-cost-first email enrichment waterfall, and free social intelligence CLI
  and 4-tool stdio MCP server (cg_people_search, cg_email_enrich,
  cg_social_intel, cg_quota_status) backed by Monid, official Apollo.io, and
  Hunter.io with SQLite caching, strict endpoint allowlists, and hard daily/monthly
  spend caps. Use when finding decision-makers by company domain, enriching work
  emails, checking live Apollo/Hunter/Monid quotas, pulling free Reddit/TikTok/YouTube/X
  community pain points, or mounting contact-gateway MCP across hosts. Do NOT use
  for general web search or HTML/PDF scraping (use agent-web-gateway),
  multi-perspective research synthesis reports (use deep-research), logged-in
  browser writes or IM (route via agent-hands to ego-browser), or full video
  frame/OCR learning (use video2agent-cli).
license: MIT
---

# Agent Contact Gateway (Global CLI + 4-Tool `cg_*` MCP)

Provide one machine-wide, cost-capped gateway (`~/.contact-gateway/`) for **B2B decision-maker discovery, zero-cost-first work-email enrichment, and free social intelligence**, cleanly decoupled from `agent-web-gateway` (general web search/fetch) and from project repositories.

## 1. Strict Boundaries & Zero-Cost-First Funnel

- **Never use during broad sweeping**: High-volume directory/Maps discovery stays 100% on zero-cost `agent-web-gateway` and local HTML prechecks. Call `contact-gateway` **only** on qualified high-value targets or bounced leads.
- **Hardwired Guardrails**:
  1. **Strict Endpoint Allowlist**: Only vetted read-only endpoints are callable; arbitrary `discover -> run` execution is disabled.
  2. **Zero-Cost Default (`maxCost=0`)**: Paid Monid endpoints (e.g., Apollo `/people/match` at `$0.026`) are **blocked unless `allow_paid=true` (`--allow-paid`) is passed explicitly** and remain capped by `limits.json` (`monid_daily_usd_cap`, `monid_monthly_usd_cap`, `monid_single_run_max_usd`).
  3. **Phone Reveal Permanently Blocked**: `reveal_phone_number` is stripped/forced `false` in code to prevent accidental `$0.208` / `+8 credit` mobile charges.
  4. **30-Day SQLite Cache**: Identical domain/person lookups hit local cache at `$0` cost and zero quota usage.
  5. **Privacy Redline**: Pass only public domains, public company/person names, and public keywords — never pass internal pricing, quotes, or private email bodies.

## 2. Waterfall Routing

1. **Decision-Maker Search (`cg_people_search` / `people-search`, `$0`)**:
   - **L1A**: `Monid -> apollo /mixed_people/api_search` (`$0`) by exact domain — avoids homonym company collisions and exposes `has_email` availability flags.
   - **L1B**: `Monid -> sft /free/linkedin/search` (`$0`, `30/day`) with company-token matching to recover full names and personal `/in/` LinkedIn URLs.
   - Scores and ranks candidates against target purchasing/decision-maker job titles.
2. **Work Email Enrichment (`cg_email_enrich` / `email-enrich`)**:
   - **L0**: 30-day SQLite cache (`$0`).
   - **L2**: `Monid -> sft /free/people/enrich` (`$0`, `30/day`, paced `3/min`, `95s` timeout).
   - **L3**: Official `Hunter.io` free pool (`50 credits/month`, `$0`).
   - **L4 (Opt-In Only)**: `Monid -> apollo /people/match` (`$0.026`, async `HTTP 202` auto-polled) ONLY when `--allow-paid` / `allow_paid=true` AND within daily/monthly caps.
   - Verifies DNS MX (`nslookup -type=mx`) on every returned address (`verified_direct` vs `unverified_mx_ok`).
3. **Free Social Intelligence (`cg_social_intel` / `social-intel`, `$0`)**:
   - Hard-locked `maxCost=0` over Monid's free `sft` pool (`200/day`, 3-day cache): Reddit, TikTok, YouTube, and X search/comments/profiles/transcripts.
4. **Live Quota Telemetry (`cg_quota_status` / `quota`, `$0`)**:
   - Reads live Monid wallet balance, official Apollo Free-plan `credit_usage_stats` (0 credits), official Hunter `account` balance, and local SQLite daily/monthly usage.

## 3. Quick Bootstrap & Operations

```bash
# 1. Install into its own isolated uv tool venv (never shares venv locks with web-gateway)
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-contact-gateway"

# 2. Initialize ~/.contact-gateway/ (optionally importing ONLY MONID/APOLLO/HUNTER keys)
contact-gateway init --from-env .env

# 3. Mount 4-tool stdio MCP across Antigravity, Claude Code, Codex, and DeepSeek Harness
contact-gateway install-mcp --all --dry-run
contact-gateway install-mcp --all

# 4. Verify keys, live balances, and MCP wiring
contact-gateway doctor
```

- Detailed provider onboarding, Apollo Free-plan API scope truth, budget calibration, and machine migration: read [references/setup-and-routing.md](references/setup-and-routing.md).

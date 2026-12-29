---
name: agent-web-gateway
description: >-
  Set up, operate, diagnose, or extend the unified global web-gateway CLI and
  concurrent 5-tool stdio MCP server (gw_search, gw_fetch, gw_map,
  gw_maps_search, gw_quota_status) across projects, machines, and agent hosts
  (Antigravity, Claude Code, Codex, DeepSeek Harness) for capability-routed
  multi-provider search, HTML/PDF-to-Markdown & branding extraction, site-map
  discovery, declarative zero-code free-tier channel onboarding, fidelity
  verification, delta-safe budgets, and compressed SQLite WAL caching. Use when
  installing or upgrading web-gateway, mounting MCP configs across hosts,
  adding or retiring free search/fetch channels via channels.yaml, calibrating
  quotas, purging corrupt caches, or troubleshooting proxy/Fake-IP fetch
  failures. Do NOT use for full multi-perspective research synthesis reports
  (use deep-research), logged-in interactive browser workflows (use ego-browser
  or agent-browser), video transcription/OCR (use video2agent-cli), or
  scheduled background cron jobs (use multi-agent-scheduler).
license: Apache-2.0
---

# Agent Web Gateway v1.0 (Global CLI + Concurrent 5-Tool `gw_*` MCP)

Provide one machine-wide, single-binary search, HTML/PDF-to-Markdown fetch, site-map, and budget guardrail gateway (`~/.web-gateway/`) shared identically across all 4 Agent hosts and all Python repositories without copying gateway code into business repos or leaking keys into Git.

## 1. First-Principles Positioning & Single-Source Convergence

- **One Global Binary (`web-gateway` / `wgate`)**: Installed once via `uv tool` into `~/.local/bin/`. All 4 Agent hosts (`agy`, `claude`, `codex`, `dsh`) mount `web-gateway mcp`, shell ops call `web-gateway <cmd>`, and Python repos use a tiny zero-dependency stdlib Thin Client speaking JSON-RPC 2.0 to `web-gateway mcp`—eliminating cross-repo version drift and duplicate SQLite DBs (`SOHO_STATE_DIR` is never read).
- **Complementary, Native-First**: When the active host exposes a working, quality-sufficient native search, try native search once (`Try-Native-Once`). Route directly to `gw_search` for `zh_supply`, complex `site:`/`filetype:` Dorks, `lookalike`, `company_verify`, `recency` filtering, batch queries, or whenever native search fails/underperforms.
- **Four Cost Pools & Five Quota Reset Policies**:
  1. **Pool A (`¥0` unlimited)**: SQLite positive/negative cache, `python_l1` (HTML + `pypdf` + GB18030), `jina_l2` (keyless 20 RPM, or 500 RPM with optional free `JINA_API_KEY`).
  2. **Pool B — Recurring Free (`monthly_utc` / `daily_utc`, no card, hard-capped)**: Keenable (`100k/mo` search+fetch), LangSearch (`1,000/day` UTC), Tavily (`1,000/mo`), Firecrawl v2 (`1,000/mo`, `200` reserve floor), Bright Data (`5,000/mo`).
  3. **Pool B — Starter Grants (`one_time`, auto-drained permanently on exhaustion)**: Serper (`2,500` Google SERP with true `gl`/`hl`/`tbs`), Jina Search (`s.jina.ai`, 10M free tokens), Bocha (`zh_supply` CN search), Exa (`lookalike`).
  4. **Pool C — Metered Floor (`metered_monthly_cap`)**: DeepSeek Search (`¥0.005/call`, `¥20/mo` hard cap; `deepseek_fetch` is excluded from default overseas fetch).
- **SearXNG Retired by Default**: Local Docker SearXNG is retired in v1.0 (`status: retired`) due to shared-proxy CAPTCHA/403/405 and broken redirect URLs. Run `web-gateway searxng retire` to clean up legacy containers and Windows logon keepalive.

## 2. Quick Bootstrap & Operations

```bash
# Install or upgrade the single machine-wide CLI binary
uv tool install --reinstall --no-cache "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-web-gateway"

# Initialize ~/.web-gateway/ (.env, config.yaml, channels.yaml)
web-gateway init

# Mount concurrent stdio MCP into Antigravity, Claude Code, Codex, and DeepSeek Harness
web-gateway install-mcp --all --dry-run
web-gateway install-mcp --all

# Diagnose live channels, inspect budgets, calibrate delta-safe remaining, and clean corrupt cache
web-gateway doctor --live
web-gateway channels list
web-gateway quota --set-remaining firecrawl 470
web-gateway cache-purge --corrupt
web-gateway contract-test
```

## 3. Agent Self-Service: Add or Retire Any Free Channel (Zero Python Code)

Any Agent can onboard a new REST JSON search/fetch free tier in 4 steps without modifying Python source:
1. Add the API key to `~/.web-gateway/.env` (credentials load dynamically from each channel's `auth_env`—no hardcoded allowlist).
2. Add a ~15-line entry under `channels:` in `~/.web-gateway/channels.yaml` with `adapter: generic_http_search` (or `generic_http_fetch`), `status: probation`, `quota.reset_policy`, `capabilities`, and `http` mapping.
3. Verify live capability & fidelity: `web-gateway channels probe <channel_id>`.
4. Promote to production: `web-gateway channels set-status <channel_id> active`. To retire an obsolete channel while keeping its ledger history: `web-gateway channels set-status <channel_id> retired`.

## 4. Tool Routing, Profiles & Guardrails (`gw_*`)

- **Profiles (`fast` / `balanced` / `deep`) & Wall-Clock Deadlines (`max_wait_s`)**: `fast` caps fetch to `18s` (L1-L3 only, skipping heavy/metered fallbacks—ideal for high-frequency batch scripts); `balanced` (`35s`, default) adds Bright Data & Firecrawl v2; `deep` (`60s`) unlocks full cascade + `detail="research"`.
- **Search Fidelity Gate**: Filters broken/empty-host URLs and verifies `site:`/`filetype:` adherence before caching. Non-conforming responses are never cached, never trip circuit breakers, and transparently escalate to the next capable provider.
- **4-Class Error Attribution**: `target_error` (400/403/404/410/422, DNS dead, BrightData page timeout, Firecrawl empty markdown) and `low_fidelity_or_empty` never trip provider breakers; `provider_transient` (429/5xx/API timeout) cools down 10 min after 3 failures; `quota_exhausted` (401/402/432) disables per `reset_policy` (next UTC day, next UTC month, or permanently `drained` for `one_time`).
- **Concurrent MCP & Batch Fetch**: Stdio MCP executes concurrent requests on a worker pool with zero-lock startup; `gw_fetch` supports `urls` (1-5 concurrent URLs, same-domain serialized) and negative caching for dead hosts/404/CF shells.
- **Product / Equipment Multimodal Mode (`mode="product"` / `--mode product`)**: Keep default `mode="auto"` compact for routine lookups. Pass `mode="product"` (or `extract_media=true`) whenever researching buyer storefronts, equipment pages, or drafting personalized cold outreach / warm replies — returns clean `media` (product/equipment image URLs + `alt` + `nearest_heading`), `product_intel` (JSON-LD `Product`/`Offer`/`AggregateRating`/`Review`, Markdown/HTML spec tables), `media_coverage`, and `needs_visual_escalation` across `python_l1`, `jina_l2` (`X-With-Images-Summary`), and `firecrawl_v2` (`formats: ["markdown", "rawHtml"]` at the same 1 credit).
- **Full channel schemas, free-tier onboarding guide & migration notes**: Read [references/setup-and-routing.md](references/setup-and-routing.md).

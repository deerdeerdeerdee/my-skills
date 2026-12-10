---
name: agent-web-gateway
description: >-
  Set up, operate, diagnose, or migrate the unified local web-gateway CLI and
  5-tool stdio MCP server across projects, machines, and agent hosts (Antigravity,
  Claude Code, Codex, DeepSeek Harness) for zero-cost-first multi-provider web
  search, HTML-to-Markdown/branding fetching, site-map discovery, proxy/TUN IPv4
  handling, SQLite caching, and budget circuit breaking. Use when installing or
  upgrading web-gateway, mounting MCP configs across hosts, checking monthly
  search quotas/breakers, troubleshooting proxy/Fake-IP fetch failures, or
  spinning up optional local SearXNG. Do NOT use for full multi-perspective
  research synthesis reports (use deep-research), logged-in interactive browser
  workflows (use ego-browser or agent-browser), video transcription/OCR (use
  video2agent-cli), or scheduled background cron jobs (use multi-agent-scheduler).
license: Apache-2.0
---

# Agent Web Gateway (Global CLI + 5-Tool MCP)

Provide one machine-wide search, HTML-to-Markdown fetch, SQLite cache, and budget guardrail gateway (`~/.web-gateway/`) shared cleanly across all repositories and agent hosts without leaking business keys into Git.

## 1. Quick Bootstrap on a New Machine

1. **Install globally with `uv tool`** (runs in its own isolated `agent-web-gateway` venv so `knowledge-guard` upgrades never collide with a running MCP server):
   ```bash
   uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-web-gateway"
   ```
2. **Initialize `~/.web-gateway/`** (writes `.env.example`, default `search-routing.json`, and optional SearXNG templates; pass `--from-env` / `--from-db` when migrating to copy ONLY the 6 gateway keys and cache DB):
   ```bash
   web-gateway init --with-searxng
   ```
3. **Mount stdio MCP across Antigravity, Claude Code, Codex, and DeepSeek Harness (`desktop`/`web`/`headless`)** (always preview with `--dry-run` first; backs up existing host configs and validates Codex TOML & DSH YAML syntax before writing):
   ```bash
   web-gateway install-mcp --all --dry-run
   web-gateway install-mcp --all
   ```
4. **Verify transport, masked credentials, cache, and MCP readiness**:
   ```bash
   web-gateway doctor
   ```

## 2. Tool Routing & Budget Guardrails

Prefer `web-gateway` (`web_search`, `web_fetch`, `web_map`, `web_maps_search`, `web_quota_status`) over direct metered scrapers in every workflow:
- **Zero-cost & recurring tiers first**: Search routes `searxng` (300ms probe on `127.0.0.1:8888`, skipped if offline) -> `exa` -> `tavily` -> `deepseek`; Fetch routes `python_l1` -> `jina_l2` -> `brightdata_fetch` -> `deepseek_fetch` -> `firecrawl_scrape` (with `mode="branding"` for design-system palette/font extraction); Site mapping (`web_map`) probes free `robots.txt`/`sitemap.xml` + homepage links first before falling back to Firecrawl `/v1/map`.
- **Hard budget protection**: Firecrawl (`scrape` + `map` + `branding` combined) refuses calls once remaining monthly credits reach `<= 200`; DeepSeek blocks once monthly spend reaches `>= ¥20.00` (with 80% warning); `contacts` and `directory` fetch modes restrict strictly to `python_l1 -> jina_l2 -> brightdata_fetch`.
- **Negative results never cached**: Challenge shells (`is_spa_shell`, `is_cf_challenge`), empty bodies, HTTP 403/429/5xx, and failed searches are rejected from cache and escalate cleanly (`needs_browser: true` -> hand off to an ephemeral read-only browser session rather than retrying blindly).
- **Local Maps zero-cost rule**: Never burn paid Maps APIs; `web_maps_search` returns the target Google Maps URL for interactive browser extraction.

## 3. Proxy / TUN Fake-IP & Breaker Troubleshooting

- **Never hardcode proxy ports** (`7897`/`7890`) or vendor names: `resolve_transport()` auto-detects env proxy (`WEB_GATEWAY_PROXY` / `HTTPS_PROXY`), Windows OS registry proxy, and IPv4-first TUN direct fallback (`install_ipv4_first_dns()`).
- **Dead domains vs anti-bot blocks**: Local HTTP `404`/`410`, NXDOMAIN, or remote DNS failures (`jina_l2` 422 / `brightdata` unresolved) return `dead_site: true` (`needs_browser: false`) immediately without tripping provider circuit breakers; if a legitimate site still hits a 10-minute cooldown (`3` consecutive provider errors), run `web-gateway quota` to inspect active breakers.
- **Full CLI, config paths, SearXNG compose & provider free-tier onboarding**: Read [references/setup-and-routing.md](references/setup-and-routing.md).

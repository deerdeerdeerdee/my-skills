# Agent Web Gateway — Setup, Routing & Troubleshooting

## 1. Architecture & Home Layout

All state lives in a single machine-wide directory (`$WEB_GATEWAY_HOME`, `$SOHO_STATE_DIR` alias, or default `~/.web-gateway/`):

- `~/.web-gateway/.env`: Holds ONLY gateway provider keys (`EXA_API_KEY`, `TAVILY_API_KEY`, `BRIGHTDATA_API_TOKEN`, `FIRECRAWL_API_KEY`, `DEEPSEEK_API_KEY`, `FIRECRAWL_CREDITS_REMAINING`). Never committed to Git.
- `~/.web-gateway/web_gateway.db`: Shared SQLite cache (Search 7d / Maps 7d / Fetch 14d / Directory 30d), monthly usage ledger, and circuit-breaker cooldown state.
- `~/.web-gateway/search-routing.json`: Optional local override of default routing and budget caps.
- `~/.web-gateway/searxng/`: Optional local Docker Compose + `settings.yml` bound strictly to `127.0.0.1:8888` (`300ms` TCP probe skips cleanly when stopped).
- `~/.web-gateway/backups/`: Timestamped backups taken automatically before `install-mcp` modifies host IDE configs.

## 2. Routing Matrix & Cost Guardrails

| Operation / Intent | Primary -> Fallback Order | Guardrails |
|---|---|---|
| `google_serp` | `searxng` -> `exa` -> `tavily` -> `deepseek` | Probes `127.0.0.1:8888` for `300ms`; offline skips without tripping breaker |
| `lookalike` | `exa_similar` -> `tavily` -> `deepseek` | Semantic company/site similarity |
| `company_verify` | `searxng` -> `deepseek` -> `tavily` | Entity & official domain verification |
| `general` | `tavily` -> `searxng` -> `exa` -> `deepseek` | Balanced general & compliance research |
| `zh_supply` | `deepseek` -> `tavily` | Chinese queries / `site:` verification |
| `web_maps_search` | `browser_handoff` | Zero API cost; hands query URL to interactive browser |
| `fetch` (`auto` / `markdown`) | `python_l1` -> `jina_l2` -> `brightdata_fetch` -> `deepseek_fetch` -> `firecrawl_scrape` | Firecrawl blocked at `<= 200` remaining credits; DeepSeek hard-stopped at `>= ¥20/mo` |
| `fetch` (`contacts` / `directory`) | `python_l1` -> `jina_l2` -> `brightdata_fetch` | Strictly zero metered RMB / Firecrawl credit spend |
| `fetch` (`branding`) | `firecrawl_branding` (`/v1/scrape` `branding`) | Extracts site colors/fonts/logo for site redesign; cached 14d, blocked at `<= 200` credits |
| `web_map` | `python_map_l1` (robots/sitemap + links) -> `firecrawl_map` (`/v1/map`) | Free subpage discovery first; Firecrawl fallback cached 14d, blocked at `<= 200` credits |

## 3. Proxy-Agnostic Transport & TUN Fake-IP Handling

`resolve_transport()` adapts dynamically regardless of proxy client or switching between Clash Verge (TUN / system proxy) and other clients:

1. `127.0.0.1` / `localhost` / `::1` -> direct local bypass (`ProxyHandler({})`)
2. Explicit env proxy (`WEB_GATEWAY_PROXY`, `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY`) -> `env_proxy`
3. OS registry / system proxy (`getproxies_registry`) -> `wininet_system_proxy`
4. TUN / transparent proxy fallback -> `install_ipv4_first_dns()` avoiding Windows TUN Fake-IPv6 (`2001:2::...`) TLS EOF -> `tun_ipv4_first`

**Dead domain rule under TUN Fake-IP**: Local Fake-IP (`198.18.0.0/15`) makes `python_l1` return `SSLEOFError` on nonexistent domains instead of local NXDOMAIN. `web_gateway` does not penalize `python_l1`'s breaker on `403`/`429`/`SSLEOFError`, escalates to `jina_l2`, and if remote DNS confirms the domain is unresolvable (`could not be resolved` / `doesn't resolve`), immediately short-circuits `dead_site=True` (`needs_browser=False`) without spending `brightdata_fetch` quota or tripping breakers.

## 4. CLI Quick Reference

```bash
# Install or upgrade globally in its own isolated uv tool venv (never blocks knowledge-guard upgrades)
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-web-gateway"
uv tool upgrade agent-web-gateway

# Bootstrap ~/.web-gateway/ cleanly (optionally importing search keys & existing cache DB)
web-gateway init --with-searxng
web-gateway init --from-env path/to/.env --from-db path/to/web_gateway.db

# Mount stdio MCP into Antigravity, Claude Code, Codex, and DeepSeek Harness (desktop/web/headless)
web-gateway install-mcp --all --dry-run
web-gateway install-mcp --all

# Check transport, credentials (masked), SearXNG probe, cache, breakers, and MCP entries across all 4 hosts
web-gateway doctor
web-gateway quota
web-gateway cache-purge
```

## 5. Third-Party Providers, Free-Tier Onboarding & Machine Migration

### Do Not Install Standalone `exa`, `tavily`, `brightdata`, or `firecrawl-mcp`

`web-gateway` already embeds direct HTTP/JSON-RPC adapters for **Exa**, **Tavily**, **Bright Data (Rapid Mode)**, **DeepSeek**, **Firecrawl (`/v1/scrape`, `/v1/map`, `branding`)**, **Jina Reader (`r.jina.ai`)**, and optional local **SearXNG**. On a new machine, mount **only `web-gateway`** (via `web-gateway install-mcp --all`). Do **not** install standalone `exa`, `tavily`, `brightdata`, or `firecrawl-mcp` servers—redundant MCPs bloat agent context (`firecrawl-mcp` alone ships 34 tools / ~80 KB schema) and bypass shared SQLite caching, circuit breakers, and monthly budget caps.

### Provider Free-Tier & API Key Matrix

| Provider | Env Var (`~/.web-gateway/.env`) | Free Tier / Pricing | Where to Get Key | Requirement & Missing-Key Behavior |
|---|---|---|---|---|
| `python_l1` + `jina_l2` | *(none)* | `$0` free out of the box (`r.jina.ai` L2 Reader) | No signup required | Always active zero-key baseline |
| `searxng` | *(optional Docker)* | `$0` unlimited local metasearch (`127.0.0.1:8888`) | `web-gateway init --with-searxng` | Optional; skipped cleanly in `300ms` if offline |
| `tavily` | `TAVILY_API_KEY` | Researcher free tier: `1,000 credits/mo` recurring, no card | `https://app.tavily.com` | **Recommended core** (`general` primary, search fallback); skipped if unset |
| `exa` | `EXA_API_KEY` | Free signup credit grant | `https://dashboard.exa.ai` | **Recommended** (`lookalike` primary, overseas SERP); falls back to Tavily if unset |
| `brightdata` | `BRIGHTDATA_API_TOKEN` | Web MCP Rapid Mode: `5,000 credits/mo` recurring, no card | `https://brightdata.com` | **Recommended L3** anti-bot page fetch; falls back / hands off to browser if unset |
| `deepseek` | `DEEPSEEK_API_KEY` | Metered: `¥5 / 1,000` ok search/fetch calls (cap `¥20/mo`) | `https://platform.deepseek.com` | Optional (`zh_supply` & L4 text); also auto-reads `~/.dsh/.credentials.yaml` |
| `firecrawl` | `FIRECRAWL_API_KEY` (+ optional `FIRECRAWL_CREDITS_REMAINING`) | Free starter pool; blocked automatically at `<= 200` reserve floor | `https://www.firecrawl.dev` | Optional L4 last-resort `scrape` only; skipped when unset or `<= 200` |

### Standalone `firecrawl-mcp` Is No Longer Needed

`web-gateway` now covers Firecrawl's high-value endpoints under one shared `200`-credit reserve floor and 14-day SQLite cache: `web_fetch(mode="auto")` (`/v1/scrape` L4 fallback), `web_fetch(mode="branding")` (design system colors/fonts/logo), and `web_map` (zero-cost sitemap/links -> `/v1/map` fallback). For multi-page extraction, combine `web_map` + targeted zero-cost `web_fetch` instead of running uncontrolled site-wide crawls.

### Two Seamless Cross-Machine Onboarding Paths

1. **Path A — Same Owner Migrating to a Second Machine (Reuse Existing Quotas & Cache)**:
   - Install globally (`uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-web-gateway"`).
   - Transfer `~/.web-gateway/.env` securely (1Password / encrypted AirDrop / USB—**never commit keys to Git**) and optionally copy `~/.web-gateway/web_gateway.db`.
   - Run `web-gateway init --with-searxng`, `web-gateway install-mcp --all --dry-run`, `web-gateway install-mcp --all`, and `web-gateway doctor`.
2. **Path B — Brand-New Machine or Collaborator Starting Fresh**:
   - Install globally via `uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-web-gateway"`, then run `web-gateway init --with-searxng`.
   - Register free keys from the matrix above (minimum recommended trio: **Tavily + Exa + Bright Data**, `$0` recurring without credit card; even with zero keys, `python_l1 + jina_l2` works immediately) and paste them into `~/.web-gateway/.env`.
   - Mount host MCPs (`web-gateway install-mcp --all`) and verify with `web-gateway doctor`.

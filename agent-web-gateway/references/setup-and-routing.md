# Agent Web Gateway v1.0 — Architecture, Channel Registry & Operations

## 1. Single-Source Layout (`~/.web-gateway/`)

All machine-wide configuration, secrets, and state live strictly in `$WEB_GATEWAY_HOME` or `~/.web-gateway/` (never in repo-local `.soho-state/`):

- `~/.web-gateway/.env`: Holds gateway provider API keys only. Keys are loaded dynamically for every `auth_env` declared in built-in defaults or `~/.web-gateway/channels.yaml` (no hardcoded Python allowlist). Never committed to Git.
- `~/.web-gateway/config.yaml`: User overrides for routing, profiles (`fast`/`balanced`/`deep`), budgets, cache TTLs, negative cache TTLs, and network timeouts (auto-compatible with legacy `search-routing.json`).
- `~/.web-gateway/channels.yaml`: Optional user channel overrides, lifecycle status (`probation`/`active`/`drained`/`retired`), and custom zero-code REST JSON channels.
- `~/.web-gateway/web_gateway.db`: Shared SQLite WAL database (`PRAGMA user_version=2`, `auto_vacuum=INCREMENTAL`, `busy_timeout=15000`, zero-lock startup, buffered read-hit accounting, limit-decoupled search cache, negative cache for dead hosts/404/CF shells, and delta-safe `quota_overrides`).
- `~/.web-gateway/backups/`: Timestamped backups created automatically before `install-mcp` or major upgrades.

## 2. Declarative Routing Matrix & Execution Profiles (`v1.0`)

| Operation / Intent | Default Cascade (Pure Official APIs) | Guardrails |
|---|---|---|
| `gw_search` (`general`) | `keenable` -> `langsearch` -> `tavily` -> `serper` -> `jina_search` -> `firecrawl_search` -> `deepseek` | Post-search URL & `site:`/`filetype:` fidelity gate; limit-decoupled 7d cache |
| `gw_search` (`google_serp`) | `keenable` -> `serper` -> `langsearch` -> `tavily` -> `firecrawl_search` -> `deepseek` | True `market` (`gl`/`country`) forwarded to Serper/Firecrawl and reported honestly in `meta.market_applied` |
| `gw_search` (`company_verify`) | `keenable` -> `serper` -> `langsearch` -> `deepseek` -> `tavily` | Entity & official domain lookup |
| `gw_search` (`zh_supply`) | `deepseek` -> `bocha` -> `keenable` -> `langsearch` -> `tavily` | Chinese supply, domestic wholesale portals, and official CN verification |
| `gw_search` (`lookalike`) | `exa_similar` -> `keenable` -> `tavily` -> `deepseek` | Semantic company similarity (Exa `one_time` auto-drains on exhaustion) |
| `gw_search` (`it_docs` / `science` / `news`) | `keenable` -> `langsearch` -> (`serper`/`jina_search`) -> `tavily` -> `deepseek` | True `recency` (`day`/`week`/`month`/`year`) passthrough |
| `gw_fetch` (`balanced`, default) | `python_l1` -> `jina_l2` -> `keenable_fetch` -> `brightdata_fetch` -> `firecrawl_scrape` | `35s` wall-clock ceiling; `deepseek_fetch` excluded from default overseas cascade; negative cache for dead hosts/404/CF |
| `gw_fetch` (`fast`) | `python_l1` -> `jina_l2` -> `keenable_fetch` | `18s` wall-clock ceiling (`7s` per-layer cap); zero slow/paid tail stalls |
| `gw_fetch` (`contacts` / `directory`) | `python_l1` -> `jina_l2` -> `keenable_fetch` -> `brightdata_fetch` | Strictly zero RMB / Firecrawl credit spend |
| `gw_fetch` (`branding`) | `firecrawl_branding` (`/v2/scrape` `branding`) | Cached 14d; guarded by delta-safe 200-credit reserve floor |
| `gw_map` | `python_map_l1` -> `firecrawl_map` (`/v2/map`) | Zero-cost robots/sitemap + homepage links first; Firecrawl guarded at 200 reserve floor |
| `gw_maps_search` | `browser_handoff` | Zero paid Maps API cost; returns isolated browser URL |

## 3. Recommended Free-Tier Providers (No Credit Card Required)

All channels below are pre-wired in `channels.defaults.yaml` and silently skipped when their key is unset. Simply paste a key into `~/.web-gateway/.env` and verify with `web-gateway channels probe <id>`:

| Channel ID | Env Var | Quota Model & Allowance | Best Use Case |
|---|---|---|---|
| `keenable` + `keenable_fetch` | `KEENABLE_API_KEY` | `monthly_utc` · `100,000/mo` (no card) | Primary global search, Dorks, and L3 fetch |
| `jina_l2` + `jina_search` | `JINA_API_KEY` *(optional for L2)* | `one_time` · `10M free tokens` (no card) | Immediately boosts `r.jina.ai` from `20 RPM` to `500 RPM` + unlocks `s.jina.ai` search |
| `langsearch` | `LANGSEARCH_API_KEY` | `daily_utc` · daily free reset (no card) | Recurring daily backup for general/IT/CN search with summaries |
| `serper` | `SERPER_API_KEY` | `one_time` · `2,500` Google SERP (no card) | True Google SERP with native `gl`/`hl`/`tbs` geo-localization & Dorks |
| `tavily` | `TAVILY_API_KEY` | `monthly_utc` · `1,000/mo` (no card) | Clean recurring monthly general & news search |
| `firecrawl_*` | `FIRECRAWL_API_KEY` | `monthly_utc` · `1,000/mo` (`200` reserve floor) | High-value anti-bot scrape, `/v2/map`, and `branding` |
| `brightdata_fetch` | `BRIGHTDATA_API_TOKEN` | `monthly_utc` · `5,000/mo` | Heavy anti-bot/JS rendering fallback |
| `bocha` | `BOCHA_API_KEY` | `one_time` · trial package | Optional Chinese (`zh_supply`) search backup alongside DeepSeek |
| `exa` / `exa_similar` | `EXA_API_KEY` | `one_time` · starter grant | Semantic lookalike (auto-drains permanently when empty) |
| `deepseek` | `DEEPSEEK_API_KEY` | `metered_monthly_cap` · `¥0.005/call` (`¥20/mo`) | Primary `zh_supply` (CN wholesale/supply) & `detail="research"` summaries |

## 4. Zero-Code Custom Channel Onboarding Example (`~/.web-gateway/channels.yaml`)

```yaml
channels:
  my_new_search:
    family: my_new_search
    kind: search
    adapter: generic_http_search
    status: probation
    cost_pool: pool_b_recurring_free
    auth_env: MY_NEW_SEARCH_KEY
    timeout_seconds: 15.0
    rate_limit:
      qps: 5
    quota:
      reset_policy: daily_utc      # unlimited | monthly_utc | daily_utc | one_time | metered_monthly_cap
      unit: credits
      allowance: 500
      cost_per_call: 1.0
    capabilities:
      supports_dork: true
      supports_recency: true
      supports_market: false
      supports_zh: true
      supports_en_global: true
      categories: [general, company_verify]
    http:
      method: POST
      url: "https://api.example.com/v1/search"
      auth:
        type: header_bearer        # header_bearer | header | body_key | query_param
      body:
        query: "{{query}}"
        limit: "{{limit}}"
      response:
        items_path: "data.results"
        title: "title"
        url: "url"
        snippet: ["summary", "snippet"]
        date: "published_at"
```

Verify and promote:
```bash
web-gateway channels probe my_new_search
web-gateway channels set-status my_new_search active
```

## 5. Cross-Repo Python Integration (Thin Client Pattern)

Never copy `web_gateway` engine code or `search-routing.json` into business repositories. Use the zero-dependency stdlib `WebGatewayClient` (talking JSON-RPC 2.0 over a lazily spawned persistent `web-gateway mcp` process) so upgrading the global `uv tool` binary immediately updates every repository and every Agent host simultaneously.

## 6. CLI Reference

```bash
web-gateway --version
web-gateway init
web-gateway install-mcp --all
web-gateway doctor --live
web-gateway contract-test
web-gateway channels list
web-gateway channels probe keenable
web-gateway channels set-status searxng retired
web-gateway searxng retire
web-gateway quota --set-remaining firecrawl 470
web-gateway quota --reset-breaker tavily
web-gateway cache-purge --corrupt
```

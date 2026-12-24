# Agent Web Gateway — Setup, Routing & Troubleshooting

## 1. Architecture & Home Layout

All state lives in a single machine-wide directory (`$WEB_GATEWAY_HOME`, `$SOHO_STATE_DIR` alias, or default `~/.web-gateway/`):

- `~/.web-gateway/.env`: Holds ONLY gateway provider keys (`KEENABLE_API_KEY`, `TAVILY_API_KEY`, `FIRECRAWL_API_KEY`, `FIRECRAWL_CREDITS_REMAINING`, `BRIGHTDATA_API_TOKEN`, `EXA_API_KEY`, `DEEPSEEK_API_KEY`). Never committed to Git.
- `~/.web-gateway/web_gateway.db`: Shared SQLite WAL store with transparent `zlib` compression, lazy expiry cleanup, per-host (`WEB_GATEWAY_HOST`) and per-provider monthly ledgers, quota calibration overrides, and 3-class health state.
- `~/.web-gateway/search-routing.json`: Routing matrix, free-tier hard caps, response size limits (`max_text_bytes`, `max_pdf_bytes`, `max_pdf_pages`, `max_cache_chars`), and SearXNG probe settings.
- `~/.web-gateway/host-policy.json`: Optional static per-host/relay overrides (never required for new relays; default is `Try-Native-Once`).
- `~/.web-gateway/searxng/`: Local Docker Compose (`network_mode: host`, loopback `127.0.0.1:8888`) + dynamically rendered `searxng-settings.yml` + Windows silent `wsl_keepalive.pyw`.
- `~/.web-gateway/backups/`: Timestamped backups created automatically before `install-mcp` modifies host configs.

## 2. Routing Matrix & Cost Guardrails (`v2.1`)

| Operation / Intent | Primary -> Fallback Order | Guardrails |
|---|---|---|
| `gw_search` (`general`, default) | `keenable` -> `searxng` -> `tavily` -> `firecrawl_search` (v2) -> `deepseek` | Keenable (`100k/mo` free) first when key set; Exa excluded from default SERP; SearXNG `<3` results escalates without tripping breaker |
| `gw_search` (`lookalike`) | `exa_similar` -> `keenable` -> `tavily` -> `deepseek` | Semantic site/company similarity (Exa hard-capped) |
| `gw_search` (`zh_supply`) | `deepseek` -> `searxng(zh-CN)` -> `keenable` -> `tavily` | Chinese supply & official verification (`site:`/`lang:`/`after:`) |
| `gw_search` (`company_verify`) | `keenable` -> `searxng` -> `deepseek` -> `tavily` | Entity & official domain verification |
| `gw_search` (`it_docs` / `news`) | `keenable` -> `searxng(it/news)` -> `tavily` -> `deepseek` | Keenable + dedicated SearXNG categories + true `recency` passthrough |
| `gw_maps_search` | `browser_handoff` | Zero paid Maps API cost; returns isolated browser URL |
| `gw_fetch` (`auto` / `markdown`) | `python_l1` (HTML + `pypdf`) -> `jina_l2` -> `keenable_fetch` -> `brightdata_fetch` -> `deepseek_fetch` -> `firecrawl_scrape` (v2) | Bounded sizes (`4MB` text / `10MB` PDF), SSRF guard, garbled rejection, Firecrawl blocked at `<= 200` reserve floor |
| `gw_fetch` (`contacts` / `directory`) | `python_l1` -> `jina_l2` -> `keenable_fetch` -> `brightdata_fetch` | Strictly zero RMB / Firecrawl credit spend |
| `gw_fetch` (`branding`) | `firecrawl_branding` (`/v2/scrape` `branding`) | Extracts palette/fonts/logo; cached 14d, blocked at `<= 200` credits |
| `gw_map` | `python_map_l1` (robots/sitemap + links) -> `firecrawl_map` (`/v2/map`) | Free discovery first; Firecrawl v2 fallback blocked at `<= 200` credits |

## 3. SearXNG L0 Layer (WSL2 Mirrored + Dynamic Proxy Split + Silent Keep-Alive)

- **Zero hardcoded proxy ports**: `web-gateway searxng sync` dynamically probes env/WinINET system proxy and renders `~/.web-gateway/searxng/searxng-settings.yml` locally.
- **High-signal 4-engine whitelist (Baidu/Sogou disabled)**:
  - Overseas engines (`google` 1.5, `brave` 1.3, `duckduckgo` 1.0) inherit the detected local proxy;
  - `bing` (1.0) sets `proxies: {}` (forced direct) so even when the proxy client is off, overseas engines fail fast (`< 1ms` refused) and direct Bing still responds cleanly without Baidu ad spam.
  - Developer (`github`, `stackoverflow`, `pypi`) and news (`google news`, `bing news`) engines stay isolated in `it` and `news` categories so they never slow down `general`.
- **Windows silent WSL2 keep-alive**: `web-gateway searxng up --autostart` registers a current-user `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` entry (no admin elevation required, zero console window) using the real base `pythonw.exe` to hold `wsl.exe -d Ubuntu -- /bin/sleep infinity`, preventing WSL2 `vmIdleTimeout` from shutting down `systemd` and `agent-web-gateway-searxng`.
- **Loopback bind & engine notes**: Under `network_mode: host`, SearXNG's Granian server requires `GRANIAN_HOST=127.0.0.1` + `GRANIAN_PORT=8888` (not only `SEARXNG_BIND_ADDRESS`) to prevent `*:8888` wildcard binding. Avoid non-existent `mdn` engine entries in `searxng-settings.yml` (`github`/`stackoverflow`/`pypi` are built-in for `it`).
- **Charset & SSRF edge cases**: `transport.py` decodes `GBK`/`GB2312`/`GB18030` via `Content-Type` and HTML `<meta charset>` before garbled-text checks, and exempts `198.18.0.0/15` (Windows TUN Fake-IP) from private-IP SSRF blocking.
- **DSH cross-profile alignment**: To disable paid per-call native `web_search` on third-party relays across all DSH profiles (`desktop`/`web`/`headless`) and presets without touching `cordis.patch.yml`, set `web-deepseek-api.searchApiKeyEnv: DSH_NATIVE_SEARCH_DISABLED` in `~/.dsh/settings.yaml` (survives DSH upgrades; keeps free local `web_fetch` for localhost/LAN).

## 4. Proxy-Agnostic Transport, Error Attribution & PDF Strategy

- **Transport**: `resolve_transport()` resolves `local_direct` -> `env_proxy` -> `wininet_system_proxy` -> `tun_ipv4_first` (`install_ipv4_first_dns()`), blocking private/loopback SSRF redirects while allowing Windows TUN Fake-IP (`198.18.0.0/15`).
- **3-Class Error Attribution**:
  1. `target_error` (`400`/`403`/`404`/`410`/`422`, DNS unresolvable, binary skipped, CF/SPA shell): never increments provider circuit breakers.
  2. `provider_transient` (`429`, `5xx`, timeout): 10-minute cooldown after 3 consecutive failures.
  3. `quota_exhausted` (`401`/`402`/`432` or quota message): marks the provider family exhausted until the next UTC month reset (or until manually calibrated via `web-gateway quota --set-remaining <family> <val>`).
- **Two-Stage PDF Handling**: `gw_fetch` extracts text PDFs cleanly via `pypdf` (`<= 10 MB`, `<= 40` pages) and flags low-text scans (`is_likely_scanned: true`). For scanned/visual/chart-heavy PDFs, call `gw_fetch(..., save_pdf=true)` and delegate `pdf_meta.local_pdf_path` to an isolated read-only multimodal subagent.

## 5. CLI Quick Reference

```bash
# Install or upgrade globally in its own isolated uv tool venv
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-web-gateway"
uv tool upgrade agent-web-gateway

# Bootstrap ~/.web-gateway/ cleanly
web-gateway init --with-searxng
web-gateway searxng up --autostart

# Mount stdio MCP into Antigravity, Claude Code, Codex, and DeepSeek Harness (desktop/web/headless)
web-gateway install-mcp --all --dry-run
web-gateway install-mcp --all

# Diagnose, calibrate quotas, and purge corrupt/expired caches
web-gateway doctor
web-gateway quota
web-gateway quota --set-remaining firecrawl 900
web-gateway cache-purge --corrupt
```

## 6. Third-Party Providers & Machine Migration

### Do Not Install Standalone `exa`, `tavily`, `brightdata`, or `firecrawl-mcp`

`web-gateway` embeds direct HTTP/JSON-RPC adapters for **Keenable**, **SearXNG**, **Tavily**, **Firecrawl v2 (`search`/`scrape`/`map`/`branding`)**, **Bright Data (Rapid Mode with session self-heal)**, **Exa**, **DeepSeek**, and **Jina Reader (`r.jina.ai`)**. Mount **only `web-gateway`** across hosts and remove standalone `firecrawl-mcp` (`web-gateway doctor` flags redundant entries).

| Provider | Env Var (`~/.web-gateway/.env`) | Free Tier / Pricing | Requirement |
|---|---|---|---|
| `python_l1` (`pypdf`) + `jina_l2` | *(none)* | `$0` out of the box | Always active zero-key baseline |
| `keenable` (`search` + `fetch`) | `KEENABLE_API_KEY` | `100,000/mo` free (10 RPS, no card) | Sign up with regular email (not privacy relay) |
| `searxng` | *(optional WSL/Docker)* | `$0` unlimited local metasearch (`127.0.0.1:8888`) | Recommended L0 accelerator (`web-gateway searxng up --autostart`) |
| `tavily` | `TAVILY_API_KEY` | `1,000 credits/mo` recurring free | Recommended Pool B general search |
| `firecrawl` (v2) | `FIRECRAWL_API_KEY` | `1,000 credits/mo` recurring free (`200` reserve floor) | Recommended Pool B search (`2 cr`) + scrape/map/branding (`1 cr`) |
| `brightdata` | `BRIGHTDATA_API_TOKEN` | `5,000 credits/mo` recurring free (account shared) | Recommended Pool B L3 anti-bot page fetch |
| `exa` | `EXA_API_KEY` | Starter free credit grant | Reserved strictly for `lookalike` semantic similarity |
| `deepseek` | `DEEPSEEK_API_KEY` | Metered `¥5 / 1,000` ok calls (hard cap `¥20/mo`) | Pool C personal floor (`zh_supply` + `detail="research"`); auto-reads `~/.dsh/.credentials.yaml` |

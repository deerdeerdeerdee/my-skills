---
name: agent-web-gateway
description: >-
  Set up, operate, diagnose, or migrate the unified local web-gateway CLI and
  5-tool stdio MCP server (gw_search, gw_fetch, gw_map, gw_maps_search,
  gw_quota_status) across projects, machines, and agent hosts (Antigravity,
  Claude Code, Codex, DeepSeek Harness) for complementary multi-provider search,
  HTML/PDF-to-Markdown & branding extraction, site-map discovery, SearXNG WSL2
  proxy/autostart ops, compressed SQLite caching, and budget circuit breaking.
  Use when installing or upgrading web-gateway, mounting MCP configs across
  hosts, managing local SearXNG, checking or calibrating monthly search quotas,
  purging corrupt caches, or troubleshooting proxy/Fake-IP fetch failures. Do
  NOT use for full multi-perspective research synthesis reports (use
  deep-research), logged-in interactive browser workflows (use ego-browser or
  agent-browser), video transcription/OCR (use video2agent-cli), or scheduled
  background cron jobs (use multi-agent-scheduler).
license: Apache-2.0
---

# Agent Web Gateway (Global CLI + 5-Tool `gw_*` MCP)

Provide one machine-wide complementary search, HTML/PDF-to-Markdown fetch, compressed SQLite cache, and budget guardrail gateway (`~/.web-gateway/`) shared cleanly across all repositories and agent hosts without leaking keys into Git.

## 1. Role & Cross-Host Positioning (Complementary, Not Replacement)

- **Native-First, Gateway-as-Specialist-and-Fallback**: When the active host exposes a working, quality-sufficient native search (e.g., official subscription or company-funded relay), try native search once first (`Try-Native-Once`). Fall back immediately to `gw_search` in the same turn if native search fails, is unsupported, or returns thin/ungrounded results.
- **Three Cost Pools**:
  1. **Pool A (`¥0` personal marginal cost)**: Host subscription/company-funded native search, SQLite cache, local SearXNG, `python_l1`, `jina_l2`.
  2. **Pool B (Personal recurring free pools, hard-capped)**: Keenable (`100,000/mo` shared across search + fetch), Tavily (`1,000/mo`), Firecrawl v2 (`1,000/mo` with `200` reserve floor), Bright Data (`5,000/mo` shared), Exa (reserved strictly for `lookalike` semantic similarity).
  3. **Pool C (Personal cash floor)**: DeepSeek Search/Fetch (`¥0.005/call`, `¥20/mo` hard cap). Paid overage on Keenable/Tavily/Exa/Firecrawl/BrightData is blocked by default; HTTP `401`/`402`/`432` exhausts the provider family until the next UTC month reset.

## 2. Quick Bootstrap & Operations

1. **Install or upgrade globally in its own isolated `uv tool` venv**:
   ```bash
   uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-web-gateway"
   uv tool upgrade agent-web-gateway
   ```
2. **Initialize `~/.web-gateway/`** (copies ONLY the 7 gateway keys when `--from-env` is passed):
   ```bash
   web-gateway init --with-searxng
   ```
3. **Sync proxy & start local SearXNG L0 layer** (`network_mode: host`, 4 clean engines without Baidu/Sogou, `bing` forced direct, optional silent Windows logon WSL2 keep-alive):
   ```bash
   web-gateway searxng up --autostart
   web-gateway searxng status
   ```
4. **Mount stdio MCP across Antigravity, Claude Code, Codex, and DeepSeek Harness** (injects `WEB_GATEWAY_HOST` per host and backs up existing configs):
   ```bash
   web-gateway install-mcp --all --dry-run
   web-gateway install-mcp --all
   ```
5. **Diagnose, calibrate quotas, and purge corrupt/expired caches**:
   ```bash
   web-gateway doctor
   web-gateway quota --set-remaining firecrawl 900
   web-gateway cache-purge --corrupt
   ```

## 3. Tool Routing & Guardrails (`gw_*`)

- **Search (`gw_search`)**: Defaults to `intent="general"`, `market=""`, `detail="compact"`, with true upstream `recency` (`day|week|month|year`) and `bypass_cache`. `general` routes `keenable -> searxng -> tavily -> firecrawl_search (v2) -> deepseek` (when `KEENABLE_API_KEY` is unset, transparently starts at `searxng`); `lookalike` routes `exa_similar -> keenable -> tavily -> deepseek`; `zh_supply` routes `deepseek -> searxng -> keenable -> tavily`; `it_docs` and `news` prefer Keenable then dedicated SearXNG categories. Use `detail="research"` to keep full DeepSeek/Keenable summaries, dates, authority/rerank scores, and optional `need_content=true`.
- **Fetch (`gw_fetch`)**: Routes `python_l1 -> jina_l2 -> keenable_fetch -> brightdata_fetch -> deepseek_fetch -> firecrawl_scrape (v2)` with bounded response sizes, SSRF protection (allowing TUN Fake-IP `198.18.0.0/15`), and binary/garbled rejection.
- **Two-Stage PDF Handling**: Text PDFs (`<= 10 MB`, `<= 40` pages) are extracted cleanly via `pypdf` into compressed Markdown. Scanned or chart-heavy PDFs (`is_likely_scanned: true`) return a handoff signal: re-fetch with `save_pdf=true` and delegate the saved file to an isolated read-only multimodal subagent instead of polluting the main conversation context.
- **Three-Class Error Attribution**: Target page errors (`400`/`403`/`404`/`410`/`422`, DNS dead, challenge shells) never trip upstream provider circuit breakers; transient provider errors (`429`/`5xx`/timeout) trigger 10-minute cooldown after 3 consecutive failures; quota exhaustion (`401`/`402`/`432`) disables the provider family until next UTC month reset.
- **Full CLI, config layout, SearXNG proxy split & provider onboarding**: Read [references/setup-and-routing.md](references/setup-and-routing.md).

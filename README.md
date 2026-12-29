# My Skills — Personal Cross-Agent Toolkit (Skills · CLIs · MCP Servers)

Single source of truth for personal reusable AI agent capabilities across **Antigravity (`agy` Desktop & CLI)**, **Codex (Desktop & CLI)**, **Claude Code**, and **DeepSeek Harness (`dsh` desktop / web / headless)**.

> **Why the repo keeps the `my-skills` name and flat top-level skill directories**: `npx skills add deerdeerdeerdee/my-skills` and global `.skill-lock.json` discovery expect `<repo>/<skill-name>/SKILL.md` at the root. Keeping the repository name and flat top-level layout preserves 100% compatibility while letting each runtime tool live cleanly in its own isolated sub-package (`pyproject.toml`).

---

## Architecture Map (What Lives in Git vs. Local Machine)

| Layer | Assets | Distribution / Storage |
|---|---|---|
| **1. MCP Servers + Companion Skill** | [`agent-web-gateway`](./agent-web-gateway) (`web-gateway` / `wgate`)<br>[`agent-contact-gateway`](./agent-contact-gateway) (`contact-gateway` / `cgate`) | Isolated `uv tool` sub-packages (`#subdirectory=agent-web-gateway`, `#subdirectory=agent-contact-gateway`) + `SKILL.md` |
| **2. Global CLIs + Companion Skill** | [`video-knowledge-ingest`](./video-knowledge-ingest) (`knowledge-guard` / `kguard`)<br>[`multi-agent-scheduler`](./multi-agent-scheduler) (`agent-scheduler` / `asched`)<br>[`agent-hands`](./agent-hands) (`agent-hands` / `ahands`)<br>[`agent-governor`](./agent-governor) (`agent-governor` / `agov`)<br>[`media-forge`](./media-forge) (`media-forge` / `mf`)<br>[`cad-forge`](./cad-forge) (`cad-forge` / `cadf`) | Isolated `uv tool` packages (root `pyproject.toml`, `#subdirectory=multi-agent-scheduler`, `#subdirectory=agent-hands`, `#subdirectory=agent-governor`, `#subdirectory=media-forge`, and `#subdirectory=cad-forge`) + `SKILL.md` |
| **3. Instruction-Only Skills** | [`agent-browser-local`](./agent-browser-local) · [`deep-research`](./deep-research) · [`knowledge-kit-bootstrap`](./knowledge-kit-bootstrap) · [`layered-documentation-governance`](./layered-documentation-governance) · [`magpie-ops`](./magpie-ops) · [`skill-creator`](./skill-creator) · [`soho-opportunity-discovery`](./soho-opportunity-discovery) · [`video2agent-cli`](./video2agent-cli) | Installed via `npx skills add deerdeerdeerdee/my-skills` (`--copy`) |
| **4. Machine-Local State *(Never in Git)*** | `~/.web-gateway/` (`.env`, `web_gateway.db`, `backups/`) · `~/.contact-gateway/` (`.env`, `limits.json`, `contact_gateway.db`, `backups/`) · `~/.agent-scheduler/` (profiles, logs, locks) · `~/.agent-hands/` (`config.json`, `tmp/`) · Host IDE MCP configs (`~/.gemini/config/mcp_config.json`, `~/.claude.json`, `~/.codex/config.toml`, `~/.dsh/profiles/*/cordis.patch.yml`) | Bootstrapped per machine via `init` / `install-mcp`; secrets transferred out-of-band |

---

## Available Components

| Component | Kind | Description |
|---|---|---|
| [agent-web-gateway](./agent-web-gateway) | **MCP + CLI + Skill** | Cross-agent global `web-gateway` v1.0 CLI and concurrent 5-tool stdio MCP server (`gw_search` / `gw_fetch` incl. `urls` batch & `branding` / `gw_map` / `gw_maps_search` / `gw_quota_status`), declarative zero-code channel registry (`channels.yaml`), post-search fidelity gate, delta-safe budgets, negative cache, stdlib Thin Client, and 4-host `install-mcp` (`agy`/`claude`/`codex`/`dsh`) |
| [agent-contact-gateway](./agent-contact-gateway) | **MCP + CLI + Skill** | Cross-agent global `contact-gateway` (`cgate`) CLI and 4-tool stdio MCP server (`cg_people_search` / `cg_email_enrich` / `cg_social_intel` / `cg_quota_status`) uniting Monid, official Apollo.io telemetry, and Hunter.io with strict endpoint allowlists, `maxCost=0` zero-cost defaults, 30-day SQLite caching, and 4-host `install-mcp` |
| [multi-agent-scheduler](./multi-agent-scheduler) | **CLI + Web UI + Skill** | Repo-hosted deterministic scheduler (`UTC` + `CRON_TZ` DST) with async ticks, per-runner model/effort profiles (`agy`/`dsh`/`codex`/`claude`), dynamic `dsh` provider discovery, SQLite slot locks, clean retirement, and local Web console (`asched ui`) |
| [agent-hands](./agent-hands) | **CLI + Skill** | Zero-dependency cross-agent browser & desktop capability router (`agent-hands` / `ahands`): 5 `cap:*` slots across interactive/headless modes, Chrome profile allowlists, 4-host MCP doctor, soft-probed degradation, and detached warm-window launch |
| [agent-governor](./agent-governor) | **CLI + Skill** | Cross-repo, cross-host agent capability governance kernel (`agent-governor` / `agov`): zero-copy `stat()`-fingerprinted capability graph compiler, 0-Token deterministic intent router & discovery (`agov find`), fail-closed SQLite WAL Receipt Gates with SHA-256 content binding, thin Antigravity/Claude Code hook adapters, anti-drift auditing, and miss-telemetry flywheel |
| [media-forge](./media-forge) | **CLI + Skill** | Portable cross-agent AI image & video production engine (`media-forge` / `mf`): 4-tier quota waterfall (host-native subscription quotas -> Magpie free pools -> low-rate paid relays -> specialist video relays), automatic cooldowns, two-layer QA (L1 0-token + L2 diff/6-frame sheets), `<=1.5 MB` WebP packing, and pluggable domain packs (`foreign-trade`, `software-dev`) |
| [cad-forge](./cad-forge) | **CLI + Skill** | Cross-agent lightweight 2D/3D parametric CAD & dual-audience preview engine (`cad-forge` / `cadf`): OpenCASCADE `.STEP` B-Rep verification, headless Three.js PBR 4-view `qa-sheet.png` rendering for non-GUI agents, standalone offline 3D HTML, and strict-`'self'`-CSP `noindex` static web preview bundling |
| [video-knowledge-ingest](./video-knowledge-ingest) | **CLI + Skill** | Repo-aware video & primary-text learning pipeline with `knowledge-guard` (`kguard`) deterministic gates (`check-anchors`, `check-skill`, `check-handoff`, `setup-repo`) |
| [deep-research](./deep-research) | Skill | Channel-agnostic, multi-perspective DeepResearch workflow with compressed worker synthesis, adaptive contradiction follow-up, and strict citation auditing |
| [skill-creator](./skill-creator) | Skill | Cross-OS, cross-Agent, autonomous-first skill creation, refactoring, A/B behavioral benchmarking, routing eval, and quality gating |
| [video2agent-cli](./video2agent-cli) | Skill | Operate the local `video2agent` CLI (`--json`) for paginated Bilibili creator discovery, zero-download triage, transcription, on-demand OCR, and keyframes |
| [knowledge-kit-bootstrap](./knowledge-kit-bootstrap) | Skill | Cross-OS bootstrap and distribution guide (`uv` + Python >=3.12 + `npx skills add`) without preset domain directories |
| [layered-documentation-governance](./layered-documentation-governance) | Skill | Converge repository docs with implementation in the same change and retire superseded content |
| [magpie-ops](./magpie-ops) | Skill + Script | Standardized Magpie local AI gateway operations (4-step free/wool plugin onboarding, 3-gate production probes, commercial relay dynamic rate/budget management, 4-agent single-direction sync across Claude/Codex/DSH/Antigravity, `cc-switch` migration audit, and decoupled weekly wool radar) |
| [agent-browser-local](./agent-browser-local) | Skill | Fixed local login profile and mode-selection conventions for the native agent-browser CLI |
| [soho-opportunity-discovery](./soho-opportunity-discovery) | Skill + CLI | Project-scoped foreign-trade SOHO product & market discovery (v2): MECE 16-belt China supply coverage, double-anchor anti-drift rules, 4-shard audit SOP, and zero-dependency `opportunity_ledger.py` CLI (`init`/`status`/`merge`/`audit-drift`/`export-csv`) |

---

## Installation & Machine Bootstrap

### 1. Install Isolated Global CLIs & MCP Servers (`uv tool`)

Each runtime tool installs into its **own isolated `uv tool` venv** so upgrading `knowledge-guard` or `agent-scheduler` never hits Windows file locks from a long-running `web-gateway` MCP server:

```bash
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git"
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-web-gateway"
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-contact-gateway"
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=multi-agent-scheduler"
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-hands"
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-governor"
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=media-forge"
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=cad-forge"
```

After installation:
- **`web-gateway` (`wgate`)** — unified v1.0 search/fetch/site-map/branding gateway & concurrent 5-tool stdio MCP server across Antigravity, Claude Code, Codex, and DeepSeek Harness (`desktop` / `web` / `headless`):
  ```bash
  web-gateway init
  web-gateway install-mcp --all --dry-run
  web-gateway install-mcp --all
  web-gateway doctor --live
  web-gateway channels list
  ```
- **`knowledge-guard` (`kguard`)** — repo guardrails & skill QA (`knowledge-guard doctor`, `check-skill`, `setup-repo`, `check-handoff`).
- **`agent-scheduler` (`asched`)** — three-layer profile router, headless multi-agent failover, and on-demand Web console (`asched ui`).

Independent upgrades:
```bash
uv tool upgrade knowledge-guard
uv tool upgrade agent-web-gateway
uv tool upgrade agent-scheduler
```

The bundled PEP 723 script paths (`uv run video-knowledge-ingest/scripts/knowledge_guard.py`, `uv run agent-web-gateway/scripts/web_gateway.py`, and `uv run multi-agent-scheduler/scripts/scheduler_ctl.py`) remain 100% compatible as zero-install fallbacks.

### 2. Recommended Cross-Agent MCP Baseline

For consistent behavior across Antigravity, Codex, Claude Code, and DeepSeek Harness without tool conflicts, schema bloat, or `npx` wrapper chains:
- **`web-gateway`** (stdio, 5 tools / concurrent worker pool): Sole default web search, fetch, branding extraction, and site-map gateway (declarative `channels.yaml` routing Keenable / LangSearch / Tavily / Serper / Jina / Bocha / Exa / Bright Data / DeepSeek / Firecrawl v2 with shared compressed SQLite cache, fidelity gates, and delta-safe budget caps; SearXNG retired by default). Do **not** mount duplicate standalone `exa`, `tavily`, `brightdata`, `serper`, or `firecrawl-mcp` servers alongside it.
- **`cua-driver`** (stdio): Native Windows/macOS desktop GUI automation (`cua-driver update --apply` to upgrade).
- Keep host-specific built-ins untouched (e.g., Codex's `node_repl`).

### 3. Install Skill Instructions

```bash
npx skills add deerdeerdeerdee/my-skills@<skill-name>
```

Install `skill-creator` or `agent-web-gateway` globally (`--copy` prevents Windows symlink issues):

```bash
npx --yes skills add deerdeerdeerdee/my-skills --skill skill-creator agent-web-gateway -g -a antigravity claude-code --copy -y
```

Install the Video & Text Knowledge Engineering toolkit into a target repo root:

```bash
cd <target-repo>
npx --yes skills add deerdeerdeerdee/my-skills --skill video2agent-cli video-knowledge-ingest knowledge-kit-bootstrap skill-creator -a antigravity claude-code --copy -y
knowledge-guard setup-repo --root . --with-commands --with-hooks
```

### 4. Zero-Pollution Scope Across Agents & Repos

Keep the knowledge toolkit strictly opt-in per repository (`knowledge-guard setup-repo --root . --with-commands --with-hooks`) rather than installing a global IDE plugin: universal skills (`video-knowledge-ingest`, `knowledge-kit-bootstrap`) and `knowledge-guard` work identically across Antigravity, DeepSeek Harness, Claude Code, and Codex, while pure software repositories pay zero prompt-token or Stop-hook overhead.

### 5. Local Browser Setup & Manual Install

- **Local browser (`agent-browser-local`)**: Install the official `agent-browser` skill, CLI, and browser through upstream instructions, then install `agent-browser-local` as ordinary skill instructions (see [agent-browser-local/README.md](./agent-browser-local/README.md)).
- **Manual instruction-only install**:
  ```bash
  git clone https://github.com/deerdeerdeerdee/my-skills.git
  cp -r my-skills/<skill-name> ~/.claude/skills/
  ```

---

## Iterating & Upgrading Installed Repositories

Keep generic capabilities decoupled from business workspaces using a three-tier loop:

1. **Prototype & verify** new workflows in a sandbox repo, never inside a production business repo.
2. **Publish generic updates here** (`my-skills`), run:
   ```bash
   uv run video-knowledge-ingest/scripts/test_knowledge_guard.py -v
   uv run --with pyyaml agent-web-gateway/scripts/test_web_gateway.py -v
   knowledge-guard check-skill --path .
   ```
   then commit and push to GitHub.
3. **Sync into target machines & repositories**:
   - **Global CLI / MCP upgrades**: `uv tool upgrade knowledge-guard` / `uv tool upgrade agent-web-gateway` / `uv tool upgrade agent-scheduler`.
   - **Already-onboarded repository — routine skill update**:
     ```bash
     npx --yes skills add deerdeerdeerdee/my-skills --skill video2agent-cli video-knowledge-ingest knowledge-kit-bootstrap skill-creator -a antigravity claude-code --copy -y
     ```
   - **Already-onboarded repository — entry rules or `.claude/commands/` update**:
     ```bash
     knowledge-guard setup-repo --root . --with-commands --upgrade
     ```
   - **Global plugin note**: If `video2agent-cli/SKILL.md` changed, sync any machine-global IDE plugin copy (such as `~/.gemini/config/plugins/video2agent/`).

Keep one directory per skill and update the index above when adding or renaming components. Never commit profiles, credentials, machine configuration, logs, backups, or runtime state into Git.

## License

MIT

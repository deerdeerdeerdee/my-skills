# My Skills

Reusable personal skills for Codex, Claude Code, Cursor and other agents that support `SKILL.md`.

## Available Skills

| Skill | Description |
|-------|-------------|
| [agent-browser-local](./agent-browser-local) | Fixed local login profile and mode-selection conventions for the native agent-browser CLI |
| [soho-opportunity-discovery](./soho-opportunity-discovery) | Sourcing opportunity research, including specified product-to-market validation, buyer/SKU evidence and outreach drafts, with on-demand search/browser routing |
| [layered-documentation-governance](./layered-documentation-governance) | Converge repository docs with implementation in the same change and retire superseded content |
| [video2agent-cli](./video2agent-cli) | Operate the local `video2agent` CLI (`--json`) for zero-download creator triage, transcription, on-demand OCR, and keyframes |
| [video-knowledge-ingest](./video-knowledge-ingest) | Repo-aware video & primary-text learning pipeline with PEP 723 `uv run` guardrails (`knowledge_guard.py`) |
| [skill-creator](./skill-creator) | Cross-OS, cross-Agent, autonomous-first skill creation, refactoring, A/B behavioral benchmarking, routing eval, and quality gating |
| [knowledge-kit-bootstrap](./knowledge-kit-bootstrap) | Cross-OS bootstrap and distribution guide (`uv` + Python >=3.12 + `npx skills add`) without preset domain directories |
| [multi-agent-scheduler](./multi-agent-scheduler) | Repo-hosted deterministic scheduler (`UTC` + `CRON_TZ` DST) with async ticks, per-runner model/effort profiles (`agy`/`dsh`/`codex`/`claude`), dynamic `dsh` provider discovery (`max` thinking overlay + `deepseek-official` switch), SQLite slot locks, clean retirement, and plugin export |
| [deep-research](./deep-research) | Channel-agnostic, multi-perspective DeepResearch workflow with compressed worker synthesis, adaptive contradiction follow-up, and strict citation auditing |
| [agent-web-gateway](./agent-web-gateway) | Cross-agent global `web-gateway` CLI and 4-tool stdio MCP setup, zero-cost-first multi-provider routing, TUN/proxy diagnostics, and SearXNG/quota management |

## Installation

### Install `knowledge-guard`, `web-gateway` & `agent-scheduler` CLIs globally (recommended across multiple repos)

```bash
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git"
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=multi-agent-scheduler"
```

After installation:
- `knowledge-guard` (alias `kguard`) works directly in any repo (`knowledge-guard doctor`, `knowledge-guard check-skill --path .agents/skills --repo-root .`, `knowledge-guard setup-repo --root . --with-commands --with-hooks`, `knowledge-guard check-handoff`).
- `web-gateway` (alias `wgate`) provides one machine-wide `~/.web-gateway/` search/fetch cache, budget circuit-breaker ledger, and 4-tool stdio MCP server across Antigravity, Claude Code, Codex, and DeepSeek Harness:
  ```bash
  web-gateway init --with-searxng
  web-gateway install-mcp --all --dry-run
  web-gateway install-mcp --all
  web-gateway doctor
  ```
- `agent-scheduler` (alias `asched`) runs in its own isolated tool venv (`agent-scheduler` / `asched`) to manage three-layer profiles (`~/.agent-scheduler/`), upstream `dsh` provider pools & concurrency semaphores, L1/L2/L3 quality gates, and the on-demand local Web console (`asched ui`) across registered repos.
`uv tool upgrade knowledge-guard` and `uv tool upgrade agent-scheduler` update the CLIs independently across all repos. The bundled PEP 723 script paths (`uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py`, `uv run agent-web-gateway/scripts/web_gateway.py`, and `uv run multi-agent-scheduler/scripts/scheduler_ctl.py`) remain 100% compatible as zero-install fallbacks.

### Install skill instructions

```bash
npx skills add deerdeerdeerdee/my-skills@<skill-name>
```

Example (install into current project):

```bash
npx skills add deerdeerdeerdee/my-skills@layered-documentation-governance
```

Install `skill-creator` globally so any workspace on the machine can create, refactor, and A/B-gate skills on demand:

```bash
npx --yes skills add deerdeerdeerdee/my-skills --skill skill-creator -g -a antigravity claude-code --copy -y
```

Install the Video & Text Knowledge Engineering toolkit into a target repo root (`--copy` prevents Windows symlink issues):

```bash
cd <target-repo>
npx --yes skills add deerdeerdeerdee/my-skills --skill video2agent-cli video-knowledge-ingest knowledge-kit-bootstrap skill-creator -a antigravity claude-code --copy -y
knowledge-guard setup-repo --root . --with-commands --with-hooks
```

### Zero-Pollution Scope Across Agents & Repos

Keep the knowledge toolkit strictly opt-in per repository (`knowledge-guard setup-repo --root . --with-commands --with-hooks`) rather than installing a global IDE plugin: universal skills (`video-knowledge-ingest`, `knowledge-kit-bootstrap`) and the `knowledge-guard` CLI work identically across Antigravity, DeepSeek Harness (DSH), Claude Code, and Codex, while pure software repositories pay zero prompt-token or Stop-hook overhead.

### Local browser setup

Install the official agent-browser skill, CLI and browser through the upstream instructions. Then install `agent-browser-local` as ordinary skill instructions; no additional runtime or wrapper is required. See its [installation and migration guide](./agent-browser-local/README.md) for the fixed profile convention and user-level discovery rule. Installing skills does not grant operating-system permissions.

### Manual instruction-only installation

```bash
git clone https://github.com/deerdeerdeerdee/my-skills.git
cp -r my-skills/<skill-name> ~/.claude/skills/
```

## Iterating & Upgrading Installed Repositories

Keep generic capabilities decoupled from business workspaces using a three-tier loop:

1. **Prototype & verify** new workflows in your sandbox repo (`agent_daily_chat`), never inside a production business repo (`foreign-trade`, etc.).
2. **Publish generic updates here** (`my-skills`), run `uv run video-knowledge-ingest/scripts/test_knowledge_guard.py -v`, `uv run --with pyyaml agent-web-gateway/scripts/test_web_gateway.py -v`, and `check-skill`, then push to GitHub.
3. **Sync into target repositories** (from each target repo root):
   - **Global guardrail CLI upgrade** (updates `knowledge-guard` / `kguard` across all repos in one step):
     ```bash
     uv tool upgrade knowledge-guard
     ```
   - **New repository (0 -> 1)**: Run the `npx skills add ... --copy -y` + `setup-repo --root . --with-commands` snippet above.
   - **Already-onboarded repository — routine skill/prompt update** (refreshes both `.agents/skills/` and `.claude/skills/` with zero Git diff in the business repo; run `npx --yes skills update -g -y` to refresh global `skill-creator`):
     ```bash
     npx --yes skills add deerdeerdeerdee/my-skills --skill video2agent-cli video-knowledge-ingest knowledge-kit-bootstrap skill-creator -a antigravity claude-code --copy -y
     ```
     *(Under `--copy` mode, `npx --yes skills update ... -p -y` only updates `.agents/skills/`; if you run that instead, follow up with `setup-repo --upgrade` below to refresh `.claude/skills/`.)*
   - **Already-onboarded repository — entry rules or `.claude/commands/` update**:
     ```bash
     knowledge-guard setup-repo --root . --with-commands --upgrade
     ```
   - **Global plugin note**: If `video2agent-cli/SKILL.md` changed, sync any machine-global IDE plugin copy (such as `~/.gemini/config/plugins/video2agent/`).

Keep one directory per skill and update the index above when adding or renaming skills. Never commit profiles, credentials, machine configuration, logs, backups, or runtime state into Git.

## Contributing

These are personal skills. Feel free to fork and adapt for your own use.

## License

MIT

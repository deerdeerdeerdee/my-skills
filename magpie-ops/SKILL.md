---
name: magpie-ops
description: Manage local AI gateway operations in Magpie (and audit migrations from legacy cc-switch): onboard new free/wool plugins or commercial relay stations, run 3-gate production probes (strict JSON, Tool Calling, sub-12s latency), configure strict free-first order waterfalls and daily USD budget fuses, maintain clean single-direction model sync across Claude Code, Codex, DSH, and temporary Antigravity takeover, and operate the decoupled weekly wool radar. Use whenever adding a new relay/key/wool plugin, updating dynamic group multipliers, fixing duplicate/stale models in client pickers, checking active gateway balances and health, or temporarily switching Antigravity to Magpie during subscription quota droughts. Do NOT use for scheduling repo tasks (use multi-agent-scheduler), generating images/videos (use media-forge), or general web search (use agent-web-gateway).
---

# Magpie Local Gateway Operations (`magpie-ops`)

Standardized operating manual and read-only audit toolkit for running **Magpie (`127.0.0.1:3425`)** as the unified local AI gateway across **Claude Code**, **Codex**, **DeepSeek Harness (`dsh`)**, and on-demand **Antigravity (`agy`)** — keeping client pickers minimal while maximizing free/wool quota utilization and preventing accidental spend spikes.

## 1. Five Core Architecture Principles

1. **Single-Direction Sync (Never Fight Magpie)**: Manage all models, groups, order, and visibility inside Magpie (`magpie` CLI / `~/.config/magpie/`). Never hand-edit client model pickers directly, because Magpie's sync will collide with manual entries and create duplicates.
2. **One Unified Table, Zero Model Fragmentation**: Every logical model appears **once** in client pickers and scheduler dropdowns. Never expose channel/date-suffix fragments (e.g. `1017`, `1214`, `eco`, `free`, or relay names) as separate picker rows — fold all vetted channels of the same model into one `group/<model>` under `family: workspace`.
3. **Strict Free-First `order`, Cost-Ordered `free-cheap`**:
   - Open-weight / multi-wool models (e.g. DeepSeek, Kimi, GLM, MiniMax) **must use `routing: order`** (strict 1→2→…→N waterfall: **0-cost daily free quotas → paid flat-rate subscriptions → at most 1 single paid relay fallback**). Do **not** use `routing: drain` for mixed free+paid pools — Magpie's `drain` locks onto whichever account is already partially used and refuses to switch back to newly added or refreshed free quotas (and can even rank a paid balance ahead of 0%-used free plugins). Always confirm the actual runtime sequence with `magpie route <id>`.
   - Commercial closed models (Claude, GPT) use `routing: free-cheap` across funded relays (`topUpRate × keyPriceRates`, keeping `topUpRate` on the same currency/ratio scale across all active relays) with `stays: session` to preserve Prompt Cache.
4. **Isolate First, 3-Gate Probe Before Production**: Every upstream provider stays `unlisted: true` so raw provider models never pollute client pickers. No new wool channel enters a production group until it passes the **3-Gate Promotion Check**: strict JSON + Tool Calling + latency `< 12s` (`PASS_PROD`).
5. **Decouple Infrastructure from Business Repos**: Keep machine-local runtime state, weekly wool radar schedules, and reports under `~/.config/magpie/ops/` (registered in `agent-scheduler` as an independent project) — never inside business repositories. Keep image/video media keys isolated from text relays.

## 2. Four Standardized Operator Workflows

### Workflow A · Onboard a New Free / Wool Plugin or Station (4 Steps)
Trigger: User installed a new Magpie plugin/provider (e.g. WorkBuddy, SenseTime Raccoon, ModelScope, community free station) and wants it integrated.
1. **Verify login & quota**: Run `magpie quota --json` (or `magpie accounts checkin` for check-in plugins).
2. **Isolate & set fast-fail**: Ensure the provider has `unlisted: true` and `firstToken: 12` (so dead/throttled free quotas fail over within 12s without stalling headless jobs).
3. **Auto-map & 3-gate probe**:
   ```bash
   uv run python scripts/magpie_audit.py onboard <provider_id>
   ```
   Check which models map to existing `workspace` groups (even with vendor prefixes/hyphens) and confirm `PASS_PROD` (`json_ok=true`, `tool_ok=true`, `latency_s <= 12`).
4. **Wire silently via native CLI**:
   - **Matches an existing group** (90% of cases): Insert the passing `<provider>/<model>` at the **front** of `group/<id>` via `magpie group set <id> models=... routing=order stays=session family=workspace`, then verify first-hop routing via `magpie route <id>`. Client pickers and `agent-scheduler` require zero edits.
   - **Genuinely new species worth trying**: Enforce a bounded bottom exploration tier (e.g. 2–4 slots, one-in / one-out) by creating `group/<species>` in `family: workspace`, then update `orderedModels` so core models stay pinned on top.

### Workflow B · Commercial Relay Top-Up, Standby Toggle, or Dynamic Rate Change
Trigger: User recharged a standby relay, created a new model-group key, or a relay admin changed multipliers/models.
1. **Keep standby stations, never delete**: Unfunded stations stay `off: true` (cold standby).
2. **Keep key names rate-free**: Name keys `<Station>-<GroupRole>` (e.g. `EasyTokens-Codex`, `Good-Claude`) — never bake mutable multipliers (`0.06x`) into key names or IDs. Put actual numbers solely in `topUpRate` and `keyPriceRates`.
3. **Set guardrails**: Active paid relays use `firstToken: 20` and a native daily USD fuse (`budgets: [{"usd": <4-5x normal daily spend>, "period": "day"}]`). Keep global `compactAt: 180000` to stop long sessions from burning Claude tokens.
4. **Refresh dynamic models**: Run `magpie sync` so `accountModels` refreshes per-key `/v1/models` automatically. Never build fragile Cloudflare scrapers for `/api/pricing` when relays block automated price probes — update multipliers on demand when topping up.

### Workflow C · 4-Agent Sync Hygiene & Antigravity Temporary Takeover
Trigger: Client picker shows duplicates, stale models, or `dsh` MCP startup errors; or user wants to switch Antigravity to/from Magpie.
1. **Inspect first**: Run `magpie doctor` and `uv run python scripts/magpie_audit.py status`.
2. **Sync via native Magpie CLI**: Use `magpie claude <model>`, `magpie codex <model>`, `magpie dsh <model>`.
   - **Claude Code duplicates (`· via magpie` / `[1m]`)**: Remove stale non-Magpie hand-written `modelPicker` entries in `~/.claude/settings.json` and re-run `magpie claude <model>` so Magpie owns 100% of `modelPicker.options`. Verify downstream `scheduler.yaml` matches canonical IDs via `agent-scheduler doctor`.
   - **DSH cleanup**: Ensure `desktop`/`headless`/`web` profiles contain only `magpie-gateway*` providers (no duplicate legacy `magpie*` blocks) and `mcp-magpie-image` includes `transport: stdio`, `env: {}`, `failOnStartupError: false`.
   - **Antigravity dual-mode**: Keep disconnected by default (native subscription). Pre-configure `visible.antigravity = ["workspace"]`, `agentSuffix.antigravity = "off"`, and `orderedModels.antigravity` so one-click Connect during quota droughts yields the exact same clean model list, and `magpie antigravity disconnect` restores native mode cleanly.

### Workflow D · Gateway Health Audit, Legacy `cc-switch` Diff & Weekly Wool Radar
- **Daily/ad-hoc read-only health check**: `uv run python scripts/magpie_audit.py status --json` (never writes Magpie config, never prints raw secrets).
- **Backup before any batch mutation**: Copy `~/.config/magpie/{providers,settings,plugins,caller-keys,applied,dsh-routes}.json` and active client configs to `~/.config/magpie/migration-backups/<tag>/`.
- **Weekly wool radar**: Keep the scheduled read-only scan under `~/.config/magpie/ops/` (registered in `agent-scheduler` as `magpie-ops`) to monitor `topic:magpie-plugin` and curated free-API trackers without touching business repos.
- **Privacy boundary**: Never route confidential client emails, contracts, pricing secrets, or bank details through anonymous third-party free proxies — reserve confidential traffic for trusted subscriptions and vetted paid stations.

## 3. Bundled Tooling & Deep Reference

- Read-only audit & 3-gate probe CLI: [`scripts/magpie_audit.py`](scripts/magpie_audit.py) (`status`, `probe`, `onboard`)
- Magpie internals, relay framework capability matrix, 4-client config map & `cc-switch` migration guide: [`references/gateway-operations-playbook.md`](references/gateway-operations-playbook.md)

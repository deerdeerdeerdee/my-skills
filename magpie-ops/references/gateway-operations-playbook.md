# Magpie Gateway Operations Playbook

Reference guide for Magpie internals, relay framework probing boundaries, 4-agent config integration, legacy `cc-switch` migration audits, and automated wool discovery.

## 1. Magpie Core Local State (`~/.config/magpie/`)

| File | Responsibility | Safe Mutation Rule |
| --- | --- | --- |
| `providers.json` | All upstream providers (multi-key `keys[]`, `accountModels`, `keyPriceRates`, `topUpRate`, `budgets`, `firstToken`, `unlisted`, `off`) and routing `groups[]` | Prefer `magpie group set` / `magpie provider` CLI; for bulk fields (`budgets`, `firstToken`, `unlisted`), write atomically via `.tmp` + rename and follow with `magpie sync` |
| `settings.json` | `visible`, `orderedModels`, `hiddenModels`, `agentSuffix`, `compactAt`, `imageGen`, `videoGen`, `pluginCheckins` | Prefer `magpie settings set/reset` for scalar fields; atomic JSON update for `orderedModels`/`hiddenModels` |
| `plugins.json` | Installed `@magpie-community/*` auth/wool plugins | Always toggle via `magpie plugin on/off <spec>` so accounts are preserved cleanly |
| `caller-keys.json` | Optional gateway caller keys | Always manage via `magpie gateway-key add/models/remove` |
| `balance-probes.json` & `balance-history.json` | Automatic ~20-minute balance probes & spend curve | Read-only (managed by Magpie) |
| `relay-prices.json` & `key-rates.json` | Auto-probed NewAPI `/api/pricing` results | Read-only; expect failures on Cloudflare-protected stations |
| `rests.json` | Automatic cooldown table for `402`/`403`/`429` keys | Read-only; Magpie auto-recovers after reset window |
| `usage.jsonl` | Per-request telemetry (`t`, `provider`, `model`, `req`, `status`, `ttft_ms`, `ms`, `err`) | Read-only audit source |

## 2. Relay Framework Dynamic Capability Matrix

| Dynamic Dimension | Open NewAPI / OneAPI | Cloudflare-Protected / Customized Relay | Sub2API / Minimal Proxy | Operating Rule |
| --- | --- | --- | --- | --- |
| **Supported models per key** (`/v1/models`) | Auto-discovered | Auto-discovered | Usually supported | Rely on Magpie `accountModels` + `magpie sync` |
| **Live balance** (`/v1/usage` etc.) | Auto-probed | Often supported | Rarely supported | Check via `magpie quota --json` or `magpie_audit.py status` |
| **Live group multiplier** (`/api/pricing`) | Sometimes works | Often blocked (`403` / TLS timeout) | Unsupported | Do **not** build fragile CF scrapers; verify multiplier in relay dashboard on top-up and update `topUpRate` + `keyPriceRates` |
| **Health & rate limits** | Live telemetry + `rests.json` | Live telemetry + `rests.json` | Live telemetry + `rests.json` | Enforce `firstToken: 20` (paid) / `12` (free) + daily `budgets` |

### Verified Routing & Pricing Gotchas
- **`routing=order` vs `routing=drain` (Critical)**: For mixed free+paid groups (DeepSeek, GLM, Kimi, MiniMax), always use `routing=order` (strict `1 -> 2 -> ... -> N` order). Magpie's `drain` stays pinned to whichever account is already partially used and refuses to return to newly added or daily-refreshed 0% free quotas, and can even rank a paid relay balance ahead of 0%-used free plugins. Verify the real runtime sequence with `magpie route <route_id>`.
- **Effective rate calibration (`keyPriceRates` vs `topUpRate`)**: Magpie's `free-cheap` compares `keyPriceRates` directly as each key's effective multiplier (it does not double-multiply manual `keyPriceRates` by `topUpRate`). Keep `topUpRate` explicit per station (`1` for 1:1 RMB stations, `0.1` for 1:10 stations) for documentation/auto-probe alignment, and always verify cross-station ordering via `magpie route <route_id>`.
- **One station = one provider (`keys[]`)**: Consolidate all text model-group keys sharing the same base URL inside one provider (`keys[]`); split into a second provider only when the endpoint URL differs (e.g., dedicated `<station>-image` domain) or when media generation requires longer timeouts / separate daily budgets than text's `firstToken: 20`.

## 3. Four-Agent Sync & Known Pitfalls

| Agent | Managed Files | Common Pitfall & Root Fix |
| --- | --- | --- |
| **Claude Code** | `~/.claude/settings.json` (`modelPicker.options`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_DEFAULT_*`) | Magpie preserves manually written `modelPicker.options` lacking `· via magpie` and appends its own `[1m]` entries, causing duplicate rows. Fix: remove manual `modelPicker`, run `magpie claude <model>` to regenerate cleanly, then verify `agent-scheduler doctor` matches canonical IDs (e.g. `group/claude-sonnet-5-5[1m]`). |
| **Codex** | `~/.codex/config.toml` + `~/.codex/magpie-desktop-models.json` | Remove obsolete hand-written `[model_providers.magpie_sched_*]` blocks. Codex Desktop's built-in non-Magpie fallback slugs (e.g. `gpt-6-luna`) may remain at the bottom of `magpie-desktop-models.json` by design — do not fight Magpie over them. Restart Codex app after sync to refresh picker UI. |
| **DSH (`desktop`/`headless`/`web`)** | `~/.dsh/profiles/<profile>/cordis.patch.yml` + `~/.dsh/settings.yaml` | Remove legacy duplicate `magpie` / `magpie-responses` / `magpie-anthropic` blocks when `magpie-gateway*` exists, and point `agent-default-model` to `magpie-gateway`. Ensure `mcp-magpie-image` explicitly sets `transport: stdio`, `env: {}`, and `failOnStartupError: false` to prevent startup `TypeError`. |
| **Antigravity (`agy`)** | `~/.antigravity/settings.json` + `~/.gemini/antigravity-cli/settings.json` | Keep disconnected by default when using native Google AI Pro subscription. Pre-configure `visible.antigravity = ["workspace"]`, `agentSuffix.antigravity = "off"`, and `orderedModels.antigravity` so temporary one-click Connect during quota droughts delivers the exact same clean catalog, and `magpie antigravity disconnect` restores native mode cleanly. |

## 4. Legacy `cc-switch` Migration Audit

When consolidating from legacy `cc-switch` (`cc-switch.db`) into Magpie:
1. Extract distinct remote hosts and non-placeholder API keys from `providers.settings_config` (never print raw keys to logs/chat; compare by full hash or last-4 suffix only).
2. Group multiple keys for the same relay host into **one** Magpie provider (`keys[]`) instead of creating duplicate stations.
3. Archive the retired `cc-switch.db` under `~/.config/magpie/migration-backups/` before uninstalling `cc-switch`.

## 5. Decoupled Weekly Wool Radar (`~/.config/magpie/ops/`)

To discover new free quotas and Magpie plugins without manually browsing forums or polluting business repos:
1. Maintain a standalone local ops workspace at `~/.config/magpie/ops/` with `.agent-scheduler/scheduler.yaml` (registered in `~/.agent-scheduler/config.yaml` as `magpie-ops`).
2. Schedule a low-cost read-only task (`magpie-wool-radar`, e.g. Mon/Thu 09:30) using `web-gateway` to scan recent 7-day updates on:
   - GitHub `topic:magpie-plugin` and `magpie-community/plugins`
   - Curated free-API trackers (`tokenforfree/free-llm`, `kirito8/free-newapi`, `wynx1123/ai-welfare-hub`, `panxunying/ai-coding-welfare`, `raullenchai/free-llm-api-resources`)
3. Save concise digests to `~/.config/magpie/ops/reports/wool-radar-YYYY-MM-DD.md`.
4. **Hard privacy boundary**: Never route confidential business emails, customer PII, contracts, or pricing sheets through anonymous community proxies; keep sensitive workloads on vetted subscriptions and trusted paid relays.

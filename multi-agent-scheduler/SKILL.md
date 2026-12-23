---
name: multi-agent-scheduler
description: >-
  Manage repo-hosted scheduled, recurring, and silent one-shot (`once`) agent
  tasks with deterministic UTC and IANA DST cron slots, Schema v3 N×M (Agent,
  Provider, Model, Effort) routing, headless multi-agent failover (agy -> dsh
  -> codex -> claude), dual-level endpoint health isolation, quality gates,
  safe task retirement with restore, and an optional local Web console. Use
  when decoupling scheduled or one-off prompts from a single desktop IDE or
  letting AI agents configure and audit schedules via CLI. Do NOT use for
  one-turn inline answers, pure web research, or direct browser automation.
---

# Multi-Agent Repo Scheduler

Keep scheduled and recurring tasks inside your repository, and let agents inspect, configure, and troubleshoot global N×M routing cleanly through deterministic CLI commands with `--json` output.

## Core Architecture (v2.2 Schema v3: Agent-First N×M Routing)

1. **Three-layer configuration (`~/.agent-scheduler/global.json`, `schema_version: 3`)**:
   - **Global provider master settings (`provider_settings`)**: Keyed by `<agent>:<provider>` (for example `dsh:magpie`, `agy:native`, `claude:gateway`, `codex:gateway` — distinguishing `native` official subscriptions from gateway-agnostic `gateway` routes; legacy `cc-switch` aliases normalize cleanly), controlling global `enabled` and per-provider `max_concurrency` locks. Any discovered `dsh` provider (including multi-model gateways) enters Catalog and `provider_settings` automatically without altering existing curated pools.
   - **Named N×M routing pools (`provider_pools`)**: Scoped per `agent` (for example `dsh_default`). Each pool is an ordered list of explicit `(provider, model, effort)` route steps (`id`, `priority`, `enabled`), so one provider can expose multiple distinct upstream models inside a pool or across separate pools.
   - **Execution profiles (`profiles`)**: Keep defaults lean at 3 core profiles (`all-agy`, `deep-work`, `escalation-pro`) with ordered steps (`targets[]`) using `route_mode: "direct"` (explicit `(agent, provider, model, effort)`) or `route_mode: "pool"` (empty `effort` inherits pool effort; non-empty overrides and clamps to legal capabilities). Config merging only backfills missing system profiles (`all-agy`, `escalation-pro`) when `profiles` is non-empty so user-deleted custom profiles never resurrect; keep high-IQ/escalation profiles strictly on high-IQ runners (never silently downgrade to flash pools, defer cleanly on transient quota resets instead of blocking the queue).
   - **Repo & mode routing (`repos`, `mode`, `canary_tasks`, `task_routes`)**: Supports `single_primary` (default `all-agy`), `canary_split`, and `full_tiered_split`.
   - **CLI-only mutation invariant**: Agents MUST use `agent-scheduler` (alias `asched`) CLI commands instead of hand-editing `global.json` or `registry.json`. Every mutation creates an atomic rollback snapshot (`snapshots/`, up to `30`).
2. **Dual-level SQLite health isolation (`provider-health.db`)**:
   - Provider-wide outages (`401`/`403` balance or auth, `502`/`503`/`504`, `ECONNREFUSED`) record cooldown/disable at `agent:provider` level, blocking every model under that gateway.
   - Model-specific rejections (`UNKNOWN_MODEL`, capability mismatch, model-level quota) record failures at `agent:provider::model` level so sibling models on the same provider keep running (`partial_cooldown` summary).
3. **Three-tier quality gate, retention pruning & OS tick safety**:
   - Process-tree timeout termination (`taskkill /T /F` on Windows, `killpg` on POSIX), zero-token sandwich prechecks, deterministic L1 output verification + L2 read-only audit on anomalies, consecutive-failure circuit breakers back to `single_primary_profile`, periodic L3 spot checks, and daily automatic retention pruning (`audit prune`).
   - Compound `agy` Orchestrator models (`gemini-pro-orchestrator*`) expose `efforts: false` with synced `cli_settings`, so headless runners omit `--effort` automatically.
4. **On-demand human review console (`agent-scheduler ui`, v2.3)**:
   - Optional localhost-only (`127.0.0.1:8787`) token-gated UI (`总览` / `任务控制` / `档位与渠道池` / `日志与质检`) featuring a searchable grouped `(agent, provider, model)` picker, two-tab right panel (`路由池` / `供应商总控`), task status filters (`全部/运行中/已停用/已退役`) with disabled-row de-noising, bulk enable/pause, safe retire confirmation modal with ghost-ref cleanup & one-click restore, live running & scheduled-sunset badges, and a built-in **silent one-shot (`once`)** panel (`now` / `at` / `in` relative delay + live log viewer).

See [architecture.md](references/architecture.md) for layout, Schema v3 details, quality-gate contracts, and Web UI APIs.

## Agent-First Global Routing Workflow (`agent-scheduler`)

Always read live state and Catalog IDs first—never guess upstream model names from memory:

```bash
# 1. Inspect current mode, health rollups, pools, profiles, and catalog summary
agent-scheduler status --json
agent-scheduler catalog list --agent dsh --json

# 2. Manage named N×M routing pools (Catalog-validated with suggestions on typo)
agent-scheduler pool list --json
agent-scheduler pool create dsh-coding --agent dsh --display-name "Coding Pool" --json
agent-scheduler pool add-route dsh_default --provider magpie --model workbuddy-ai/deepseek-v4.1-flash --effort max --json
agent-scheduler pool reorder dsh_default r_magpie_flash,r_qimux,r_xcodexs --json
agent-scheduler pool toggle-route dsh_default <route-id> --enabled false --json

# 3. Manage execution profiles (direct tuples or pool references)
agent-scheduler profile list --json
agent-scheduler profile create fast-direct --description "Direct low-latency tier" --json
agent-scheduler profile add-target fast-direct --agent dsh --provider qimux03x --model deepseek-v4.1-flash --effort high --json
agent-scheduler profile add-target deep-work --agent dsh --pool dsh_default --json   # omit --effort to inherit pool effort
agent-scheduler profile reorder deep-work <target-id-1>,<target-id-2> --json

# 4. Global provider controls, dsh profile alignment, targeted smoke tests & rollback
agent-scheduler provider list --json
agent-scheduler provider set dsh:codekey-copy --enabled false --concurrency 2 --reason "manual off" --json
agent-scheduler provider sync-dsh --json
agent-scheduler provider align-dsh --source desktop --json
agent-scheduler provider smoke --target dsh:magpie:workbuddy-ai/deepseek-v4.1-flash --json
agent-scheduler provider reset --provider dsh:magpie --json
agent-scheduler mode set canary_split --primary-profile all-agy --json
agent-scheduler task-route set daily-digest --repo my-repo --profile deep-work --escalation escalation-pro --json
agent-scheduler audit report --repo my-repo --days 7 --json
agent-scheduler audit prune --audit-days 60 --run-days 30 --dry-run --json
agent-scheduler audit rollback --json
# 5. Silent one-shot tasks (immediate, Beijing absolute time, or relative delay --in) & safe restore
agent-scheduler once add --repo my-repo --id sunset-job --disable-task old-task --run-at "2026-12-14 19:25" --json
agent-scheduler once add --repo my-repo --id check-later --script scripts/check.py --in 2h --json
agent-scheduler once add --repo my-repo --id run-bg --script scripts/batch.py --run-now --json
agent-scheduler once list --repo my-repo --all --json
agent-scheduler once logs --repo my-repo --id run-bg --lines 80 --json
agent-scheduler once cancel --repo my-repo --id check-later --json
agent-scheduler once prune --repo my-repo --json
agent-scheduler task-restore --repo my-repo --id old-task --json
agent-scheduler ui
```

> **PS 5.1 & gateway truth notes**: PowerShell 5.1 strips inner double quotes when passing JSON flags like `--targets-json $var` to `agent-scheduler.exe`—use atomic subcommands (`add-target` / `remove-target`) or invoke via Python `subprocess.run`. Always query local gateway `/v1/models` (`reasoning_levels`) instead of hand-editing gateway-managed `cordis.patch.yml`.

## Repo Task Lifecycle (`scheduler_ctl.py`)

Run repo-local commands inside a repository via `uv run scripts/scheduler_ctl.py` (or installed `agent-scheduler`):

```bash
# Initialize repo scheduler, register task, install 5-min silent OS tick, and verify
uv run scripts/scheduler_ctl.py init --operator-tz Asia/Shanghai
uv run scripts/scheduler_ctl.py add --id daily-digest --name "Daily Digest" --cron "CRON_TZ=Asia/Shanghai 0 9 * * 1-5" --prompt "Summarize recent repo changes."
uv run scripts/scheduler_ctl.py install --interval 5
uv run scripts/scheduler_ctl.py doctor --smoke-test

# Inspect, trigger, stage priority overrides, check desktop readiness, or retire cleanly
uv run scripts/scheduler_ctl.py list
uv run scripts/scheduler_ctl.py tick --async
uv run scripts/scheduler_ctl.py run --id daily-digest --force
uv run scripts/scheduler_ctl.py queue-add --task-id daily-digest --title "Urgent hotfix" --payload-json '{"target":"hotfix"}'
uv run scripts/scheduler_ctl.py check-desktop --app ego-lite --wait 20
uv run scripts/scheduler_ctl.py retire daily-digest --reason "replaced"
uv run scripts/scheduler_ctl.py export-plugin --dest ~/.gemini/config/plugins/multi-agent-scheduler --overwrite --json
```

> **Ego Lite headless automation rules**: Probe readiness with `ego-browser nodejs -e "const spaces = await listTaskSpaces(); console.log('ego-ready:' + spaces.length);"` without `--timeout-ms` (`--timeout-ms` requires `--session <1-64 [a-z0-9-]>`). On Windows PowerShell 5.1, write UTF-8 `.mjs` files using a fresh filename per edit and run `ego-browser nodejs --session <id> --timeout-ms 120000 -e "(await import('file:///...')).default"`. On login, 2FA, QR, or CAPTCHA screens, stop without bypassing, keep the tab open, call `await task.handOff()`, and emit `NEEDS_HUMAN_INPUT: <reason>`.

## Headless Runner Hardening, Magpie Pooling & Pre-Migration Gate

- **Headless `codex exec` on Windows**: Keep `[mcp_servers.node_repl]` untouched in `~/.codex/config.toml` for Codex Desktop, and pass `--dangerously-bypass-approvals-and-sandbox -c mcp_servers.node_repl.enabled=false` in headless automation to avoid both Windows restricted-token `CreateProcessAsUserW` error 5 (`--approve-for-me`) and 120s desktop-pipe startup hangs. Give complex browser runs `>= 450s` timeout and configure a secondary failover target (`claude`/`agy`) for upstream relay `unexpected EOF` drops.
- **DSH (`headless`/`web`/`desktop`) alignment & lazy MCP**: Prefer multimodal `deepseek-v4.1-flash` (`max`) over text-only `deepseek-v4-pro`. Align capability plugins (`@yilinxiao/dsh-mcp-lazy`, `dsh-video2agent`) across profiles without copying desktop-only UI plugins; if DSH runtime version checks block install, approve explicitly via `dsh plugin --profile <prof> allow-version <pkg@ver> --dsh-version <ver> --accept-risk`. In `dsh --json` parsers, treat a clean `type="final"` + `rc=0` as success even when earlier recoverable `tool_result` events contained `"error"` fields.
- **Magpie expiry-proof two-layer routing**: Keep Magpie on `routing: "drain"` + `freeOnly: true` (preserving Prompt Cache hits across multi-account rotation; remove permanently exhausted accounts) and point `agent-scheduler`'s `dsh_default` Priority 1 to Magpie's virtual routing group `auto/deepseek-v4.1-flash` with paid low-cost relays at Priority 2/3 so time-limited promos expire with zero downtime.
- **Pre-migration benchmark gate**: Before moving production schedules to alternate runners: (1) verify repo `.agents/skills/` are mirrored into `.claude/skills/` for Claude Code (`codex`/`dsh` share `~/.agents/skills/`); (2) run a read-only full-stack smoke test (`AGENTS.md` + skill + `web-gateway` + browser probe) and inspect actual relay billing for Prompt Cache discounts; (3) when benchmarking under a harness-held workspace lease (e.g. `resource:space1`), explicitly declare lease ownership in the prompt so rule-abiding runners do not self-block; (4) keep open-ended unfamiliar buyer-facing DOM sends on frontier models (`codex`/`claude`/`agy`) rather than `v4.1-flash`.

## New-Task Cache & Cost Design Pre-Flight (Agent Guidance)

Runtime safeguards (`execute_task` tail-appending `[TIME CONTEXT]` & priority blocks, tail-appended L1/L2 retries, headless `codex exec --disable memories`) are only a safety net. Before creating any new scheduled or `once` task, review and advise the user on 5 points:

1. **0-Token precheck**: Hourly/faster crons must attach `--precheck-cmd` returning `{"skip": true}` on empty queues or unchanged hashes.
2. **Lean 3-tier escalation**: Never route scraping, sweeping, or CAPTCHA-prone tasks to flagship escalation—use a mid-tier low-cost fallback.
3. **Static-first & slim context**: Keep top of prompts 100% static (no inline dates/IDs/dynamic JSON), body `<= 12 KB`, and deep tactics in `references/`.
4. **Decouple >5m I/O from 5m-TTL / high-cost models**: Run slow browser/scraping on low-cost runners (`DeepSeek` / low-rate `Sol`), and hand compact fact packets to short (`1–3` turn) frontier review.
5. **Block vs. retry separation**: Route deterministic blockers (missing files/CAPTCHAs) straight to human/QA gate (`0` auto-retries); cap transient retries at `<= 2` with cooldown.

`agent-scheduler add` and `doctor` emit non-blocking `cost_cache_hints` to surface these checks during task creation.

## Verification

Run the built-in self-test suite after edits to scheduler logic:

```bash
uv run scripts/test_scheduler_ctl.py -v
```

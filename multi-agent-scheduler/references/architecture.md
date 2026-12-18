# Multi-Agent Scheduler Architecture

## 1. Repository Layout

Everything lives cleanly under `.agent-scheduler/` inside the target repository (typically gitignore runtime artifacts `state.db`, `config.json`, `logs/`, `inbox/`, while tracking `registry.json` and `prompts/*.md`):

```text
.agent-scheduler/
  registry.json          # Git-tracked task catalog & retired tombstones
  prompts/<id>.md        # Agent-neutral task prompts
  priority-queue.json    # Operator-approved one-off override items & statuses
  config.json            # Host-local toggles, runner order, OS scheduler state
  state.db               # SQLite: slot_leases, runner_health, review_items
  inbox/REVIEW_INBOX.md  # Async human review workbench for NEEDS_HUMAN_INPUT items
  logs/tick.log          # Silent OS tick heartbeat log
```

## 2. Three-Layer Time Standard

1. **Internal clock**: Every lease, cooldown, log event, and backup archive stores ISO-8601 `UTC` (`...Z`).
2. **Market / task trigger TZ**: Each task uses `CRON_TZ=<IANA_TZ> <5-field cron>` (e.g. `CRON_TZ=Europe/London 35 9-16 * * 1-5`), evaluated via `zoneinfo` + `tzdata` for exact DST transitions.
3. **Operator display**: All CLI diagnostics, `logs`, `doctor`, and `REVIEW_INBOX.md` headers format timestamps in `operator_timezone` (default `Asia/Shanghai`).

## 3. Headless Runner Adapters & Profiles

Default failover order: `agy -> dsh -> codex -> claude`. Per-runner model, effort, mode, and route settings live under `runner_profiles` in `.agent-scheduler/config.json`.

| Runner | Default Non-Interactive Flags | Prompt Transport |
| --- | --- | --- |
| `agy` | `--input-format stream-json --output-format stream-json --mode accept-edits --effort high --dangerously-skip-permissions --print-timeout <N>s` (plus `--model` if set) | NDJSON on `stdin` |
| `dsh` | `--profile headless [--patch <overlay.yml>] --json --permission-mode workspace-write --approval-policy never -` | Raw text on `stdin` |
| `codex` | `exec --json --approve-for-me -c model_reasoning_effort="high" [-m <model>] -C <repo> -` (uses `-s workspace-write` only when `approve_for_me` is false) | Raw text on `stdin` |
| `claude` | `-p --output-format json --session-id <uuid> --effort max --permission-mode bypassPermissions --allowedTools <tools>` (plus `--model` if set) | Raw text on `stdin` |

### Dynamic `dsh` Provider Discovery & Reasoning Effort Overlays

- `discover_dsh_providers()` merges `llm-pi-ai` providers from `~/.dsh/profiles/headless/cordis.patch.yml` and `desktop/cordis.patch.yml` (emitting metadata and credential reference names only, never secret values) alongside built-in `deepseek-official`.
- `_normalize_yaml_keys()` restores YAML 1.1 unquoted boolean keys (`False -> "off"`, `True -> "on"`) and writes temporary `--patch` overlays as JSON (strict YAML 1.2) so `max` reasoning effort passes Cordis schema validation cleanly.
- If a route rejects a reasoning level with `UNSUPPORTED_REASONING_EFFORT`, `scheduler_ctl.py` retries once on the same provider with `fallback_reasoning_effort` before moving to the next configured or auto-discovered route.

When stderr/stdout matches quota or rate-limit signatures (`429`, `quota`, `rate limit`, `resource_exhausted`, `insufficient credits`), `runner_health` sets `cooldown_until_utc = now + cooldown_minutes` and immediately tries the next runner.

## 4. Human Review Handoff Protocol

Every prompt runs with an injected UTC + operator-TZ header instructing the headless agent: if information, layout approval, or human judgment is missing, emit a line `NEEDS_HUMAN_INPUT: <short title>` (plus context) instead of blocking. `scheduler_ctl.py` records the item in SQLite `review_items`, updates `.agent-scheduler/inbox/REVIEW_INBOX.md`, and frees the runner cleanly.

## 5. OS Tick & Host Migration

- **Windows**: `schtasks /Create /F /SC MINUTE /MO <N> /TN \AgentScheduler\<repo-slug>` resolves a verified GUI PE (`Subsystem=2`) `pythonw.exe` (bypassing `uv` CUI shims) and applies `CREATE_NO_WINDOW` + `SW_HIDE` across the hidden tick wrapper (`tick-hidden.pyw`), detached async workers, `--precheck-cmd` checks, and headless runner subprocesses.
- **Linux**: User `crontab` entry marked `# AGENT_SCHEDULER_<repo-slug>` running `tick --async`.
- **macOS**: User `~/Library/LaunchAgents/io.agent-scheduler.<repo-slug>.plist` loaded via `launchctl` running `tick --async`.
- **Clean retirement & migration**: `retire <id>` moves a task to `retired_automations` while keeping historical `slot_leases` rows; `uninstall` removes the OS tick with zero-residual check; `decommission` creates a portable `.zip` state archive and prints `.env` key names (never secret values) before uninstalling.

## 6. Priority One-Off Override Queue

- Stored in `.agent-scheduler/priority-queue.json` and protected by `priority-queue.lock` + atomic replace.
- Managed via `queue-add` (`--task-id`, `--title`, `--payload-json`/`--payload-file`, `--not-before-utc`, `--approved-by`), `queue-list`, and `queue-mark <id> --status done|skipped|cancelled|approved`.
- During `execute_task()`, due approved items (`not_before_utc <= now_utc`) are exported to prechecks via `SCHEDULER_PRIORITY_COUNT` and `SCHEDULER_PRIORITY_JSON` and prepended as a `[PRIORITY OVERRIDE QUEUE]` directive ahead of the scheduled task prompt.
- `REVIEW_INBOX.md` and `doctor` surface open priority-queue counts alongside open human-review items.

## 7. Desktop App / Browser Readiness & Detached GUI Auto-Launch

- Scheduled tasks can declare `desktop_app` (`ego-lite`) or custom `desktop_probe_cmd`, `desktop_launch_cmd`, and `desktop_wait_seconds`.
- Before invoking any LLM runner, `execute_task()` runs the probe silently (`CREATE_NO_WINDOW` on Windows, `stdin=DEVNULL`). If offline, it spawns the GUI process detached (`DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP` on Windows — **never** `CREATE_NO_WINDOW` on GUI apps — or `start_new_session=True` on POSIX) and polls at `2s` intervals up to `desktop_wait_seconds`.
- If readiness still fails, `execute_task()` records a `review_items` entry, closes the slot lease with `status="needs_human_input"` and `zero_token=True`, and exits cleanly.
- Built-in `ego-lite` adapter:
  - Probes via `ego-browser nodejs -e "const spaces = await listTaskSpaces(); console.log('ego-ready:' + spaces.length);"` (do not pass `--timeout-ms` without `--session <id>`).
  - Resolves `ego.exe` from `EGO_LITE_EXE`, standard `C:/Program Files/Citro Labs/ego lite/Application/ego.exe`, `%LOCALAPPDATA%/Programs/ego lite/ego.exe`, `/Applications/ego lite.app/Contents/MacOS/ego`, or `PATH`.
  - Runs multi-step browser automation via fresh UTF-8 `.mjs` files (`--session <id> --timeout-ms 120000 -e "(await import('file:///...')).default"`) and calls `await task.handOff()` + `NEEDS_HUMAN_INPUT:` immediately on login/QR/2FA/CAPTCHA screens without bypassing.

## 8. v2.2 Global Config (Schema v3), Quality Gate & Local Web Console

- **Global directory (`~/.agent-scheduler/` or `$AGENT_SCHEDULER_HOME`)**:
  - `global.json` (`schema_version: 3`):
    - `mode` (`single_primary` default -> `canary_split` -> `full_tiered_split`), `single_primary_profile` (`all-agy`), and `default_escalation_profile` (`escalation-pro`).
    - `provider_settings`: global master `enabled` switches and `max_concurrency` limits keyed by `<agent>:<provider>` (for example `dsh:magpie`, `agy:native`, `claude:gateway`, `codex:gateway`; legacy `cc-switch` aliases normalize automatically); newly discovered `dsh` providers register here automatically without scrambling curated pools.
    - `provider_pools`: named pools scoped by `agent` (such as `dsh_default` or custom user pools), each holding ordered explicit `(provider, model, effort, enabled, priority, max_concurrency)` route steps.
    - `profiles`: ordered `targets[]` mixing `route_mode: "direct"` (`agent`, `provider`, `model`, `effort`) and `route_mode: "pool"` (`agent`, `pool`, optional overriding `effort`; empty `effort` follows each pool route's configured effort, clamped to model-supported levels).
    - `repos` (`standard` or `pengbridge`), `canary_tasks`, and `task_routes`.
  - `snapshots/`: automatic pre-save snapshots (max `30`) enabling one-command `audit rollback`.
  - `locks/provider-slots.json`: cross-process TTL concurrency slots preventing parallel sweeps from saturating one proxy.
  - `provider-health.db` (SQLite WAL): dual-level `provider_health` (`agent:provider` for gateway-wide `401`/`403`/`502`/`503`/`504`/`ECONNREFUSED` failures; `agent:provider::model` for model-specific errors like `UNKNOWN_MODEL` so sibling models on the same provider stay healthy and roll up as `partial_cooldown`), `task_circuit_breakers`, `config_audit`, `audit_runs`, and `l3_spot_audits`.
- **Agent-First CLI surface (`agent-scheduler` / `asched`)**:
  - `status --json`, `catalog list --json` (including `agy:native` `efforts: false` for Orchestrator models + `cli_settings`), `pool {list,show,create,delete,add-route,remove-route,toggle-route,reorder,set-routes}`, `profile {list,show,create,delete,add-target,remove-target,reorder,set-targets,toggle-target}`, `provider {list,health,set,sync-dsh,align-dsh,smoke,enable,disable,set-order,set-concurrency,reset}`, and `audit {report,runs,snapshots,rollback,prune}` (with daily automatic tick pruning).
- **Subprocess tree timeout safety**: `runner_engine.run_subprocess_tree()` isolates child process groups (`CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP` on Windows; `start_new_session=True` on POSIX) and performs tree termination (`taskkill /T /F` / `os.killpg`) on timeout so grandchildren never hold stdout pipes open.
- **Three-tier quality gate (`quality_gate.py`)**:
  - L1 deterministic verifier runs on every task; failed outputs trigger 1 same-profile retry then escalation to `escalation_profile`.
  - L2 read-only audit runs ONLY when L1 emits anomaly flags (`PASS` / `ESCALATE_RERUN` / `BLOCK_NOTIFY`).
  - Two consecutive non-primary failures trip `task_circuit_breakers` back to `single_primary_profile`.
- **On-demand Web Console (`agent-scheduler ui` / `asched ui`)**:
  - Binds exclusively to `127.0.0.1` (`8787`, scanning `+20` if busy) with a per-session random `token`. `GET /` requires `?token=<token>` to embed `<meta name="asched-token">`; every `/api/*` endpoint enforces `X-Scheduler-Token` (`403` otherwise).
  - Features a DeepSeek Harness-style grouped searchable `(agent, provider, model)` picker, collapsible left profiles + sticky right panel (`路由池` / `供应商总控`) with live incremental smoke progress, operator timezone display (Beijing `UTC+8` default), `/api/audit/runs` & `/api/audit/snapshots` pagination + `/api/audit/prune`, plus `/api/pool/*`, `/api/profile/*`, `/api/provider/settings`, and `/api/provider/smoke`.

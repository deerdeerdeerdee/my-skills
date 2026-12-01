# Multi-Agent Scheduler Architecture

## 1. Repository Layout

Everything lives cleanly under `.agent-scheduler/` inside the target repository (typically gitignore runtime artifacts `state.db`, `config.json`, `logs/`, `inbox/`, while tracking `registry.json` and `prompts/*.md`):

```text
.agent-scheduler/
  registry.json          # Git-tracked task catalog & retired tombstones
  prompts/<id>.md        # Agent-neutral task prompts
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

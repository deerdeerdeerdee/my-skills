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

## 3. Headless Runner Adapters

Default failover order: `agy -> dsh -> codex -> claude`.

| Runner | Non-interactive invocation | Prompt transport |
| --- | --- | --- |
| `agy` | `--input-format stream-json --output-format stream-json --mode auto --print-timeout <N>s` | NDJSON on `stdin` |
| `dsh` | `--profile headless --json --permission-mode workspace-write --approval-policy never -` | Raw text on `stdin` |
| `codex` | `exec --json -s workspace-write --approve-for-me -C <repo> -` | Raw text on `stdin` |
| `claude` | `-p --output-format json --session-id <uuid> --allowedTools Read,Write,Edit,Glob,Grep` | Raw text on `stdin` |

When stderr/stdout matches quota or rate-limit signatures (`429`, `quota`, `rate limit`, `resource_exhausted`, `insufficient credits`), `runner_health` sets `cooldown_until_utc = now + cooldown_minutes` and immediately tries the next runner.

## 4. Human Review Handoff Protocol

Every prompt runs with an injected UTC + operator-TZ header instructing the headless agent: if information, layout approval, or human judgment is missing, emit a line `NEEDS_HUMAN_INPUT: <short title>` (plus context) instead of blocking. `scheduler_ctl.py` records the item in SQLite `review_items`, updates `.agent-scheduler/inbox/REVIEW_INBOX.md`, and frees the runner cleanly.

## 5. OS Tick & Host Migration

- **Windows**: `schtasks /Create /F /SC MINUTE /MO <N> /TN \AgentScheduler\<repo-slug>` launching `pythonw.exe` silently (`CREATE_NO_WINDOW`).
- **Linux**: User `crontab` entry marked `# AGENT_SCHEDULER_<repo-slug>`.
- **macOS**: User `~/Library/LaunchAgents/io.agent-scheduler.<repo-slug>.plist` loaded via `launchctl`.
- **Clean retirement & migration**: `retire <id>` moves a task to `retired_automations` while keeping historical `slot_leases` rows; `uninstall` removes the OS tick with zero-residual check; `decommission` creates a portable `.zip` state archive and prints `.env` key names (never secret values) before uninstalling.

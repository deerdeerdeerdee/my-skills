# multi-agent-scheduler

Repo-hosted deterministic task scheduler and headless multi-agent failover system (`agy -> dsh -> codex -> claude`) packaged as a standalone PEP 723 `uv run` skill.

## Features

- **Zero IDE lock-in**: Runs from one silent OS tick (`Windows Task Scheduler`, `Linux crontab`, or `macOS LaunchAgent`) per repository with optional `--async` detached dispatch so long runs never hold `tick.lock`.
- **Zero duplicate triggers**: SQLite `BEGIN IMMEDIATE` lease locks on `(task_id, slot_key)` plus cross-process file locking.
- **Priority one-off override queue**: Queue approved one-off directives (`queue-add` / `queue-list` / `queue-mark`) that bypass empty-queue prechecks via `SCHEDULER_PRIORITY_COUNT` and run before routine backlog.
- **Desktop browser readiness & auto-launch**: Verify local browser/GUI dependencies (including built-in `ego-lite` IPC probe and detached GUI relaunch) before spending LLM tokens, failing cleanly to `REVIEW_INBOX.md` at zero token cost when unavailable.
- **Global DST precision**: Powered by Python `zoneinfo` + `tzdata` with `CRON_TZ=<IANA_TZ>`, `UTC` internal timestamps, and operator-timezone presentation.
- **Per-runner profiles & dynamic `dsh` routing**: Explicit model/effort overrides for `agy`, `dsh`, `codex`, and `claude`, automatic discovery of `dsh` providers across `headless` and `desktop` profiles, JSON-YAML 1.2 `--patch` overlays enabling true `max` thinking effort, and built-in `deepseek-official` toggling.
- **Automatic quota failover & smoke testing**: Detects HTTP 429 / quota / capacity limits, puts the exhausted runner into cooldown, fails over down the configured order, and supports `doctor --smoke-test` + `reset-health`.
- **Clean lifecycle management**: Includes `disable`, `pause-all`, `retire` (with tombstone + retained history), `uninstall`, `decommission`, and `export-plugin`.

## Install via `npx skills`

```bash
npx --yes skills add <your-skills-repo> --skill multi-agent-scheduler --copy -y
```

## Verify Locally

```bash
uv run scripts/test_scheduler_ctl.py -v
```

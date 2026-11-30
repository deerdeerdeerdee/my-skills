# multi-agent-scheduler

Repo-hosted deterministic task scheduler and headless multi-agent failover system (`agy -> dsh -> codex -> claude`) packaged as a standalone PEP 723 `uv run` skill.

## Features

- **Zero IDE lock-in**: Runs from one silent OS tick (`Windows Task Scheduler`, `Linux crontab`, or `macOS LaunchAgent`) per repository.
- **Zero duplicate triggers**: SQLite `BEGIN IMMEDIATE` lease locks on `(task_id, slot_key)` plus cross-process file locking.
- **Global DST precision**: Powered by Python `zoneinfo` + `tzdata` with `CRON_TZ=<IANA_TZ>`, `UTC` internal timestamps, and operator-timezone presentation.
- **Automatic quota failover**: Detects HTTP 429 / quota / capacity limits, puts the exhausted runner into cooldown, and continues down the configured order.
- **Clean lifecycle management**: Includes `disable`, `pause-all`, `retire` (with tombstone + retained history), `uninstall`, `decommission`, and `export-plugin`.

## Install via `npx skills`

```bash
npx --yes skills add <your-skills-repo> --skill multi-agent-scheduler --copy -y
```

## Verify Locally

```bash
uv run scripts/test_scheduler_ctl.py -v
```

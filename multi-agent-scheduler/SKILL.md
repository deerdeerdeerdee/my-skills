---
name: multi-agent-scheduler
description: >-
  Manage repo-hosted scheduled and recurring agent tasks with deterministic UTC
  and IANA DST cron slots, headless multi-agent failover (agy -> dsh -> codex ->
  claude), SQLite slot idempotency, human review inbox handoff, clean task
  retirement, and optional IDE plugin export. Use when decoupling scheduled
  prompts from a single AI desktop client or migrating automations across hosts.
---

# Multi-Agent Repo Scheduler

Keep scheduled and recurring tasks inside your repository instead of tying them to one desktop IDE or one agent subscription quota.

## Core Architecture

1. **One silent OS tick**: Register a single OS scheduler job (Windows Task Scheduler / Linux user cron / macOS LaunchAgent) that scans `.agent-scheduler/registry.json` every N minutes with zero popups.
2. **Sandwich zero-token prechecks**: Run an optional deterministic `--precheck-cmd` before waking any LLM; skip empty queues at zero token cost.
3. **Global UTC + DST time engine**: Compute cron due slots using `zoneinfo` (`tzdata`) and `CRON_TZ=<IANA_TZ>`, store UTC internally, and render reports in the operator's primary timezone.
4. **Quota failover & slot locks**: Acquire an atomic SQLite `(task_id, slot_key)` lease (`BEGIN IMMEDIATE`) so multiple ticks or agents never double-run a slot, and automatically cool down and fail over across `agy -> dsh -> codex -> claude`.
5. **Repo inbox for human input**: When a headless run outputs `NEEDS_HUMAN_INPUT:`, log it to `.agent-scheduler/inbox/REVIEW_INBOX.md` for async review in any IDE.

See [architecture.md](references/architecture.md) for layout, CLI adapters, and protocol details.

## Quick Start

All commands run standalone with PEP 723 `uv run` (zero project dependency setup):

```bash
# 1. Initialize .agent-scheduler/ inside the current repo
uv run scripts/scheduler_ctl.py init --operator-tz Asia/Shanghai

# 2. Register a scheduled task
uv run scripts/scheduler_ctl.py add \
  --id daily-digest \
  --name "Daily Repo Digest" \
  --cron "CRON_TZ=Asia/Shanghai 0 9 * * 1-5" \
  --prompt "Summarize recent repo changes and open blockers."

# 3. Install silent OS tick and verify health
uv run scripts/scheduler_ctl.py install --interval 5
uv run scripts/scheduler_ctl.py doctor
```

## Daily Operations & Lifecycle

```bash
# Inspect tasks, recent runs, or resume command for headless logs
uv run scripts/scheduler_ctl.py list
uv run scripts/scheduler_ctl.py logs --limit 20
uv run scripts/scheduler_ctl.py resume --last

# Run one tick or trigger one task immediately
uv run scripts/scheduler_ctl.py tick
uv run scripts/scheduler_ctl.py run --id daily-digest --force

# Adjust failover priority, pause, resume, or resolve human review items
uv run scripts/scheduler_ctl.py set-order agy,dsh,codex,claude
uv run scripts/scheduler_ctl.py pause-all
uv run scripts/scheduler_ctl.py resume-all
uv run scripts/scheduler_ctl.py resolve-review <item-id>

# Retire a task permanently (keeps SQLite run history; --purge-files also deletes prompt)
uv run scripts/scheduler_ctl.py retire daily-digest --reason "replaced"
uv run scripts/scheduler_ctl.py retire daily-digest --purge-files --dry-run

# Clean host uninstall or full machine migration backup
uv run scripts/scheduler_ctl.py uninstall
uv run scripts/scheduler_ctl.py decommission

# Optional: export a standalone IDE plugin bundle (never touches ~/.gemini/config/config.json)
uv run scripts/scheduler_ctl.py export-plugin --dest ~/.gemini/config/plugins/multi-agent-scheduler
```

## Verification

Run the built-in self-test suite after edits to scheduler logic:

```bash
uv run scripts/test_scheduler_ctl.py -v
```

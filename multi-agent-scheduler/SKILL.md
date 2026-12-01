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

1. **One silent OS tick (`--async`)**: Register a single OS scheduler job (Windows Task Scheduler / Linux user cron / macOS LaunchAgent) that scans `.agent-scheduler/registry.json` every N minutes and dispatches due runs asynchronously without blocking the tick lock.
2. **Sandwich zero-token prechecks**: Run an optional deterministic `--precheck-cmd` before waking any LLM; skip empty queues at zero token cost.
3. **Global UTC + DST time engine**: Compute cron due slots using `zoneinfo` (`tzdata`) and `CRON_TZ=<IANA_TZ>`, store UTC internally, and render reports in the operator's primary timezone.
4. **Per-runner profiles & dynamic `dsh` routing**: Configure explicit model/effort profiles for `agy`, `dsh`, `codex`, and `claude` inside `.agent-scheduler/config.json`; `dsh` dynamically discovers providers across `headless` and `desktop` configs, emits JSON-YAML 1.2 `--patch` overlays (fixing YAML 1.1 `off` -> `false` so `max` reasoning effort validates cleanly), and supports built-in `deepseek-official` toggling.
5. **Quota failover, slot locks & review inbox**: Acquire an atomic SQLite `(task_id, slot_key)` lease (`BEGIN IMMEDIATE`) so multiple ticks never double-run a slot, fail over across `agy -> dsh -> codex -> claude`, and log `NEEDS_HUMAN_INPUT:` lines to `.agent-scheduler/inbox/REVIEW_INBOX.md`.

See [architecture.md](references/architecture.md) for layout, CLI adapters, and protocol details.

## Quick Start

All commands run standalone with PEP 723 `uv run` (`Python >= 3.12`, zero project dependency setup):

```bash
# 1. Initialize .agent-scheduler/ inside the current repo
uv run scripts/scheduler_ctl.py init --operator-tz Asia/Shanghai

# 2. Register a scheduled task
uv run scripts/scheduler_ctl.py add \
  --id daily-digest \
  --name "Daily Repo Digest" \
  --cron "CRON_TZ=Asia/Shanghai 0 9 * * 1-5" \
  --prompt "Summarize recent repo changes and open blockers."

# 3. Install silent OS tick and verify health (+ optional live runner smoke test)
uv run scripts/scheduler_ctl.py install --interval 5
uv run scripts/scheduler_ctl.py doctor
uv run scripts/scheduler_ctl.py doctor --smoke-test
```

## Runner Profiles, Dynamic `dsh` Routes & Lifecycle

```bash
# Inspect discovered dsh providers/models/efforts and effective route order
uv run scripts/scheduler_ctl.py dsh-providers

# Set explicit dsh failover routes or enable/prioritize DeepSeek Official API
uv run scripts/scheduler_ctl.py set-dsh-routes --routes "provider-a:deepseek-v4.1-flash:max,provider-b:deepseek-v4.1-flash:high" --auto-discover true
uv run scripts/scheduler_ctl.py set-dsh-routes --enable-official --official-model deepseek-flash --official-effort max --official-priority last

# Pin explicit models and efforts for agy / codex / claude (inherits active proxy/cc-switch baseURL+key)
uv run scripts/scheduler_ctl.py set-runner-profile agy --mode accept-edits --effort high --skip-permissions true
uv run scripts/scheduler_ctl.py set-runner-profile codex --model gpt-custom --effort high
uv run scripts/scheduler_ctl.py set-runner-profile claude --model sonnet --effort max

# Clear stale cooldowns, inspect tasks/runs, or resume a headless session
uv run scripts/scheduler_ctl.py reset-health
uv run scripts/scheduler_ctl.py list
uv run scripts/scheduler_ctl.py logs --limit 20
uv run scripts/scheduler_ctl.py resume --last

# Run one tick (or async tick) or trigger one task immediately
uv run scripts/scheduler_ctl.py tick --async
uv run scripts/scheduler_ctl.py run --id daily-digest --force

# Adjust failover priority, pause, resume, or resolve human review items
uv run scripts/scheduler_ctl.py set-order agy,dsh,codex,claude
uv run scripts/scheduler_ctl.py pause-all
uv run scripts/scheduler_ctl.py resume-all
uv run scripts/scheduler_ctl.py resolve-review <item-id>

# Retire a task permanently (keeps SQLite run history; --purge-files also deletes prompt)
uv run scripts/scheduler_ctl.py retire daily-digest --reason "replaced"
uv run scripts/scheduler_ctl.py retire daily-digest --purge-files --dry-run

# Clean host uninstall, full machine migration backup, or standalone IDE plugin export
uv run scripts/scheduler_ctl.py uninstall
uv run scripts/scheduler_ctl.py decommission
uv run scripts/scheduler_ctl.py export-plugin --dest ~/.gemini/config/plugins/multi-agent-scheduler --overwrite
```

## Verification

Run the built-in self-test suite after edits to scheduler logic:

```bash
uv run scripts/test_scheduler_ctl.py -v
```

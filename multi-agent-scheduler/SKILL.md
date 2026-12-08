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

## Core Architecture (v2 Three-Layer Routing + Quality Gate)

1. **Three-layer configuration (`~/.agent-scheduler/global.json`)**:
   - **Global provider pools (`provider_pools`)**: manage upstream `dsh` routes, priorities, manual switches, `max_concurrency` semaphores, and `provider-health.db` (`403` balance disable vs `503`/`429` cooldown); `claude`/`codex` strictly inherit `cc-switch`.
   - **Named execution profiles (`profiles`)**: ordered multi-target chains (`targets[]`) allowing mixed agents, providers, models, and efforts inside one profile (`all-agy`, `deep-work`, `browser-pro`, `fast-copy`, `escalation-pro`, `codex-lab` with `codex` disabled by default).
   - **Repo task routing (`repos` + `mode`)**: supports `single_primary` (default `all-agy`), `canary_split`, and `full_tiered_split` modes so all tasks can stay on `agy` or canary-shift selectively.
   - **Agents MUST manage schedules and routes exclusively through CLI subcommands (`agent-scheduler` / `asched`), never hand-editing `global.json` or `registry.json` directly.** Every save creates an atomic backup snapshot (up to `30`) with one-command `rollback`.
2. **One silent OS tick (`--async`) + process-tree timeout cleanup**: Cross-platform tree termination (`taskkill /T /F` on Windows, `killpg` on POSIX) prevents orphaned CLI grandchildren from stalling pipe reads on timeouts.
3. **Sandwich zero-token prechecks & desktop readiness**: Skip empty queues and check `desktop_app` / exclusive browser leases before waking any LLM.
4. **Three-tier quality gate (`quality_gate.py`)**:
   - **L1** deterministic verify (`@json` or `--verify-cmd`) runs on every run (0 tokens); fails retry once on same profile, then escalate to `escalation-pro`;
   - **L2** read-only strong-model audit triggers ONLY on L1 anomaly flags (`PASS` / `ESCALATE_RERUN` / `BLOCK_NOTIFY`); consecutive non-primary failures trip a task circuit breaker back to `single_primary_profile`;
   - **L3** periodic spot audits feed the 7-day scorecard (`asched audit report`).
5. **On-demand local Web Console (`asched ui`)**: Localhost-only (`127.0.0.1:8787`) session-token-gated UI with 4 views (`总览` / `任务控制` / `档位与渠道池` / `日志与质检`).

See [architecture.md](references/architecture.md) for layout, CLI adapters, quality-gate contracts, and Web UI APIs.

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

# Stage or close approved one-off overrides ahead of routine task queues
uv run scripts/scheduler_ctl.py queue-add --task-id daily-digest --title "Special hotfix check" --payload-json '{"target":"hotfix"}'
uv run scripts/scheduler_ctl.py queue-list --due-only
uv run scripts/scheduler_ctl.py queue-mark <item-id> --status done

# Register a desktop-browser task and test readiness / detached auto-launch directly
uv run scripts/scheduler_ctl.py add --id browser-batch --name "Browser Batch" --cron "CRON_TZ=UTC 30 * * * *" --prompt "Run batch" --desktop-app ego-lite
uv run scripts/scheduler_ctl.py check-desktop --app ego-lite --wait 20
```

> **Ego Lite headless automation rules**: Always probe `ego-browser nodejs -e "const spaces = await listTaskSpaces(); console.log('ego-ready:' + spaces.length);"` without `--timeout-ms` (`--timeout-ms` requires `--session <1-64 [a-z0-9-]>`). On Windows PowerShell 5.1, write UTF-8 `.mjs` files with a fresh filename per edit and run `ego-browser nodejs --session <id> --timeout-ms 120000 -e "(await import('file:///...')).default"`. On login, 2FA, QR, or CAPTCHA screens, stop without bypassing, call `await task.handOff()`, and emit `NEEDS_HUMAN_INPUT: <reason>`.

```bash
# Global console & v2 multi-repo commands (available anywhere once installed via uv tool)
asched ui                                              # Launch on-demand local Web console on 127.0.0.1:8787
asched repo register . --slug my-repo                  # Register repo in ~/.agent-scheduler/global.json
asched mode set canary_split --primary-profile all-agy # Switch global mode: single_primary | canary_split | full_tiered_split
asched task-route set daily-digest --repo my-repo --profile deep-work --escalation escalation-pro
asched task-route canary-add daily-digest --repo my-repo
asched provider list
asched provider set-order xcodexs02x,qimux03x,codekey
asched provider set-concurrency xcodexs02x 2
asched audit report --repo my-repo --days 7
asched audit rollback                                  # Roll back to latest pre-change snapshot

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

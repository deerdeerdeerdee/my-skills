---
name: multi-agent-scheduler
description: >-
  Agent-first cross-repo multi-agent task scheduler (`agent-scheduler` / `asched`)
  with two single-source YAML configs (`~/.agent-scheduler/config.yaml` and
  repo-local `.agent-scheduler/scheduler.yaml`), unified 4-agent adapters (`agy`,
  `claude`, `codex`, `dsh`), isolated workspaces (`repo`/`isolated`/`worktree`),
  static-first prompt assembly, verify-retry-escalate pipelines, cross-agent
  review, a single SQLite ledger with raw error transparency, and a local Web
  console that writes YAML directly. Use when registering a repo for scheduled
  or one-shot tasks, dispatching background agent work from an interactive
  session, checking 4-agent model/MCP/skill alignment, or inspecting run results.
  Do NOT use for single-turn inline answers, direct browser automation, or
  managing upstream API gateways.
---

# Multi-Agent Scheduler

An **Agent-First** cross-repository scheduler decoupled from upstream model gateways and specific business domains. It only knows the 4 native agent CLIs (`agy`, `claude`, `codex`, `dsh`) and the models each agent exposes.

## Two Single Sources of Truth

1. **Machine config (`~/.agent-scheduler/config.yaml`)**: Registered repos, 4-agent binary overrides & concurrency caps, retention days, Web UI port, and optional cross-machine `model_aliases`.
2. **Repo config (`<repo>/.agent-scheduler/scheduler.yaml`, committed to Git)**: Project-owned `tiers` (ordered `(agent, model, effort)` lists + optional `prompt_hint`), `tasks` (Cron + `steps`), defaults, and failure hook.

Runtime artifacts live under `<repo>/.agent-scheduler/runs/<run_id>/` (gitignored, auto-pruned) and the single run ledger lives at `~/.agent-scheduler/scheduler.db`.

## 7 Core Verbs (Always `--json`)

```bash
# 1. Onboard any repository (creates .agent-scheduler/scheduler.yaml, updates .gitignore, registers repo)
agent-scheduler init --repo . --id my-project --timezone Asia/Shanghai --json

# 2. Audit 4-agent CLIs, live model references, MCP gaps, and .agents/skills <-> .claude/skills parity
agent-scheduler doctor --repo . --json
agent-scheduler doctor --repo . --sync-skills --json

# 3. Query real-time available models & effort levels from each agent CLI
agent-scheduler models --json
agent-scheduler models --agent codex --json

# 4. Dispatch an ad-hoc headless task via a repo tier (sync or --async; use --prompt-file for long prompts)
agent-scheduler exec --repo . --tier bulk --prompt-file prompt.md --workspace isolated --require-key status --json
agent-scheduler exec --repo . --tier pro --prompt-file review.md --forbid-agent dsh --timeout 1800 --idle-timeout 480 --async --json

# 5. Trigger a declared task from scheduler.yaml (supports --resume-from <run_id> checkpoint resume)
agent-scheduler run --repo . --task my-task --dry-run --json
agent-scheduler run --repo . --task my-task --resume-from <failed_run_id> --json

# 6. Run an ad-hoc multi-step workflow without editing scheduler.yaml (parallel bulk shards -> pro synth -> cross-agent review)
agent-scheduler workflow run --repo . --spec job.json --dry-run --json
agent-scheduler workflow run --repo . --spec job.json --async --json
agent-scheduler workflow run --repo . --spec job.json --resume-from <failed_run_id> --json

# 7. Schedule or run a silent one-shot job (immediate --now, relative --in 2h, or absolute --at)
agent-scheduler once add --repo . --id check-2h --title "Follow-up check" --in 2h --task my-task --json
agent-scheduler once add --repo . --id bg-job --title "Background script" --now --cmd "uv run scripts/job.py" --json
agent-scheduler once list --repo-id my-project --all --json
agent-scheduler once cancel --id check-2h --json

# 8. Inspect run outcome, output_path, artifacts_dir, and raw per-attempt errors (token-efficient by default)
agent-scheduler inspect <run_id> --json
agent-scheduler inspect <run_id> --full --json
```

Operational helpers:
- `agent-scheduler tick --window 5 --json` — OS scheduler entrypoint for cron slots & due one-shot jobs.
- `agent-scheduler gc --json` — Prune expired run directories and SQLite history.
- `agent-scheduler ui` — Optional localhost Web console (directly edits `scheduler.yaml` / `config.yaml` with optimistic locking so `git diff` / `git checkout` always stays authoritative).

## Standard Operating Rules for Calling Agents

1. **Always check live models before editing tiers**: Run `agent-scheduler models --json` first; never invent model IDs from memory.
2. **Keep prompts static-first**: Pass static instructions via `--prompt-file` and dynamic payloads via `--input <json>`; the engine automatically appends dynamic timestamps, paths, and verification retry errors at the tail to preserve prompt prefix caching.
3. **Choose the right workspace mode**:
   - `repo` (default): Read-only research or scripts writing to shared repo databases.
   - `isolated`: Clean empty working dir inside `runs/<run_id>/work/` so scratch files never pollute the repo.
   - `worktree`: Automatic temporary Git worktree (`sched/<run_id>`) + `artifacts/diff.patch` for unattended code edits without colliding with the active branch.
4. **Slice heavy workloads for low-cost models (Pit of Success)**: Never dump a 30+ minute or 50-item batch (research, lead enrichment, cataloging, code audit) into one monolithic `exec`. Slice into clean bounded shards (e.g. 5–10 items or 3–5 angles per shard) and dispatch via `agent-scheduler workflow run --spec <job.json> [--async]`: `parallel` (`bulk` tier, fast/cheap) -> deterministic `shell` verify -> `agent` synthesis (`pro` tier) -> `review` (`forbid_agent: "$prev.agent"`). Use `--idle-timeout 480` on slow frontier reasoning steps and `--resume-from <run_id>` if a late stage needs retry without re-burning earlier shards.
5. **Cross-agent verification**: For blind reviews, use `--forbid-agent <author_agent>` (or `kind: review` with `forbid_agent: "$prev.agent"` in `scheduler.yaml` / workflow specs).
6. **Token discipline on inspection**: Read `inspect <run_id> --json` first (compact summary + `output_path`), then read `output_path` directly instead of dumping raw stdout logs into context.

## Reference Playbooks

- Architecture, YAML Schemas & SQLite ledger: [references/architecture.md](references/architecture.md)
- 4-Agent CLI contracts & `doctor` capability alignment: [references/agent-adapters.md](references/agent-adapters.md)
- Headless prompt assembly, `prompt_hint`, and dual-stage orchestration: [references/prompt-and-contract-guide.md](references/prompt-and-contract-guide.md)
- 10-minute repository onboarding checklist: [references/repo-onboarding.md](references/repo-onboarding.md)

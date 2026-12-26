# Multi-Agent Scheduler (`agent-scheduler` / `asched`)

Clean, **Agent-First** cross-repository multi-agent task scheduler decoupled from upstream model gateways and business logic.

## Design Principles

- **Zero Gateway Coupling**: Talks only to the 4 local agent CLIs (`agy`, `claude`, `codex`, `dsh`) and the models each CLI exposes. Whether an agent uses an official subscription, direct API key, or any local gateway is completely opaque to the scheduler.
- **Two Single Sources of Truth**:
  - Machine config: `~/.agent-scheduler/config.yaml` (registered repos, 4-agent concurrency caps & binary overrides, optional `model_aliases`).
  - Repo config: `<repo>/.agent-scheduler/scheduler.yaml` (committed to Git: project `tiers`, `tasks`, defaults, failure hook).
- **Unified Kernel**: Cron schedules, silent one-shot jobs (`once`), multi-step/parallel/review pipelines, and ad-hoc `agent-scheduler exec` calls share one executor and one SQLite WAL ledger (`~/.agent-scheduler/scheduler.db`) with raw root-cause error penetration.
- **Direct-YAML Web Console**: `agent-scheduler ui` edits `scheduler.yaml` and `config.yaml` atomically with `mtime` conflict checks—no shadow config copies or proprietary rollback snapshots.

## Install & Verify

```bash
uv tool install --reinstall --no-cache ./multi-agent-scheduler
agent-scheduler init --repo . --json
agent-scheduler doctor --repo . --json
```

See [SKILL.md](SKILL.md) and `references/` for full CLI usage, schemas, and onboarding steps.

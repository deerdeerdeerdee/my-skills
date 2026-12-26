# Architecture, Schemas & Ledger Reference

## Layer Separation

| Layer | File / Location | Owns | Must NOT Contain |
| --- | --- | --- | --- |
| **Machine** | `~/.agent-scheduler/config.yaml` | Registered repos, 4-agent binaries & concurrency limits, retention days, Web UI host/port, optional `model_aliases` | Business tiers, task schedules, gateway keys |
| **Repository** | `<repo>/.agent-scheduler/scheduler.yaml` | Project `tiers` (ordered `(agent, model, effort)` steps + `prompt_hint`), `tasks`, `defaults`, `on_failure_cmd` | Host-specific absolute paths, CLI invocation code |
| **Engine** | `src/agent_scheduler/` | 4-agent adapters, workspace isolation, static-first prompt builder, executor, pipeline, cron, doctor, SQLite ledger, Web UI | Gateway/provider names, model pricing tables, repo-specific logic |

## SQLite Ledger (`~/.agent-scheduler/scheduler.db`)

Five WAL tables:
1. `runs`: Top-level run metadata (`run_id`, `repo_id`, `task_id`, `trigger_kind`, `slot_key`, `status`, `run_dir`, `output_path`, `artifacts_dir`, `summary`, timestamps, `elapsed_seconds`).
2. `step_runs`: Per-step status, `tier_used`, `retry_index`, and `error_summary`.
3. `attempts`: Every individual `(agent, model, effort)` try with `exit_code`, `error_kind`, `raw_error`, `session_id`, and `elapsed_seconds`.
4. `oneshot_jobs`: Delayed or immediate background jobs (`pending | running | succeeded | failed | cancelled`).
5. `resource_locks`: Named mutual-exclusion locks (`res:<name>`) and per-agent concurrency slots (`agent:<name>:<slot>`).

## Engineering Guardrails

Enforced automatically by `tests/test_architecture_guards.py`:
- Every `.py` module under `src/agent_scheduler/` must stay `<= 500` LOC (total core budget `<= 3,500` LOC).
- Zero gateway/provider or business-repo identifiers in `src/agent_scheduler/`.
- Zero implicit config write-back or silent legacy migrations: invalid YAML fails fast with `ConfigError`.
- All unit tests run in isolated temp directories with injected mock adapters.

# 10-Minute Repository Onboarding Checklist

Any new repository needs **zero scheduler code** and **no custom scheduler skill**.

## 1. Initialize & Register

```bash
agent-scheduler init --repo . --id my-repo --timezone Asia/Shanghai --json
```

Creates `<repo>/.agent-scheduler/scheduler.yaml`, creates `<repo>/.agent-scheduler/prompts/`, adds `.agent-scheduler/runs/` to `.gitignore`, and registers the repo in `~/.agent-scheduler/config.yaml`.

## 2. Inspect Available Models & Define Tiers

```bash
agent-scheduler models --json
```

Populate `tiers` in `.agent-scheduler/scheduler.yaml` (or launch `agent-scheduler ui` and edit visually—saving writes directly to `scheduler.yaml`).

## 3. Connect Business Scripts (Zero-Coupling JSON Protocol)

Business scripts do not need to import `agent_scheduler`. Communicate via stdout JSON and standard environment variables (`SCHED_RUN_ID`, `SCHED_REPO_ROOT`, `SCHED_RUN_DIR`, `SCHED_INPUT_PATH`, `SCHED_OUTPUT_PATH`, `SCHED_ARTIFACTS_DIR`):

- **Precheck (`kind: shell`)**:
  - Skip cleanly (0-Token): `{"action": "skip", "reason": "nothing due"}`
  - Proceed with data: `{"action": "run", "vars": {"batch": 1}, "input": {...}, "shards": [...]}`
- **Verify (`kind: shell`)**:
  - Pass: `{"ok": true}`
  - Fail & trigger retry/escalation: `{"ok": false, "errors": ["missing required field X"]}`

## 4. Validate & Dry-Run

```bash
agent-scheduler doctor --repo . --sync-skills --json
agent-scheduler run --repo . --task <task-id> --dry-run --json
```

## 5. Wire OS Tick (Once Per Machine)

Schedule `agent-scheduler tick --window 5` every 5 minutes in Windows Task Scheduler (via GUI `pythonw.exe` to avoid console flashes) or POSIX `crontab`. One OS tick drives all registered repos and one-shot jobs.

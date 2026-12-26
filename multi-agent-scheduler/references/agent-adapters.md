# 4-Agent Adapter Contracts & Capability Alignment

Each adapter lives in its own ~120-LOC module under `src/agent_scheduler/adapters/` and implements `resolve_binary`, `probe`, `list_models`, `list_mcps`, and `run`.

| Agent | Live Model Discovery (`list_models`) | Headless Execution (`run`) | Effort Handling |
| --- | --- | --- | --- |
| `agy` | Runs `agy models` (two-column TSV) | `agy --input-format stream-json --output-format stream-json --mode accept-edits --model <id> --print-timeout <N>s --dangerously-skip-permissions` | Omits `--effort` when model ID already encodes effort or is an orchestrator |
| `claude` | Reads `~/.claude/settings.json` `modelPicker.options` (fallback: `sonnet`/`opus`/`haiku`) | `claude -p --output-format stream-json --verbose --model <id> [--effort <level>] --permission-mode bypassPermissions` | Native `--effort`; no restrictive `--allowedTools` whitelist |
| `codex` | Reads `model_catalog_json` referenced in `~/.codex/config.toml` (excluding `visibility: "hide"`) | `codex exec --json --dangerously-bypass-approvals-and-sandbox --disable memories -c mcp_servers.node_repl.enabled=false -m <id> [--effort <level>] -C <cwd> -o <last.txt> -` | Native `--effort` (never deprecated `-c model_reasoning_effort`) |
| `dsh` | Runs `dsh <profile> --dump-config` with permissive YAML loader | `dsh --profile <profile> [--patch <5-line json>] --json --permission-mode danger-full-access -` (prompt via stdin) | Minimal temporary `--patch` before app flags targeting `agent-default-model`; never mutates user config |

## Process-Tree Cleanup

`adapters/base.py` spawns every CLI in its own process group without console flashes:
- Windows: `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP` + `taskkill /PID <pid> /T /F` on timeout.
- POSIX: `start_new_session=True` + `os.killpg(..., SIGKILL)` on timeout.

## Aligning Headless Capabilities with Interactive Sessions

1. **Skill Parity**: Run `agent-scheduler doctor --repo . --sync-skills --json` to mirror `<repo>/.agents/skills/` into `<repo>/.claude/skills/` so Claude Code sees the exact same project skills as AGY, Codex, and DSH.
2. **MCP Audit**: Declare `required_mcps: [...]` on tasks in `scheduler.yaml`. `doctor` compares each agent's configured MCP list and warns immediately if any target agent in a task's tier is missing a required MCP.
3. **Optional `preload_skills`**: For strict/smaller models that may skip reading skills on their own, list 1–2 skill names in `preload_skills` so the scheduler embeds their stripped `SKILL.md` bodies in the static prompt header.

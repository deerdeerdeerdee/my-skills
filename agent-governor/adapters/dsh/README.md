# dsh-agov-guard

Zero-dependency Cordis plugin for DeepSeek Harness (`dsh`) bridging governed repositories to `agent-governor` (`agov`).

## Cross-Project Zero-Interference Guarantee

- On every hook entry, the plugin resolves the session's working directory and walks upward stopping at the nearest `.git` boundary (cached in memory).
- If `.agent-governor/governor.yaml` is absent, the plugin short-circuits in memory (`< 0.01 ms` cached): **0 child processes, 0 file writes, 0 prompt injections, 0 tool blocks**.
- Inside governed repositories, it bridges:
  - `agent/session-start` + `systemPrompt.section` -> `agov hook dsh SessionStart`
  - `agent/pre-step` -> `agov hook dsh PreStep`
  - `tools/pre-execute` -> `agov hook dsh PreToolUse` (`{ kind: 'deny' | 'ask', reason }` or `{ kind: 'allow' }`)
  - `tools/post-execute` -> `agov hook dsh PostToolUse` (usage telemetry, `agov find` tracking, and mid-trajectory path triggers)

## Installation

Install cleanly into DSH profiles via the official CLI (or `agov sync-dsh --json`):

```bash
dsh plugin --profile headless add ./adapters/dsh
dsh plugin --profile web add ./adapters/dsh
dsh plugin --profile desktop add ./adapters/dsh
```

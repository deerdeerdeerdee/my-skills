# Agent Governor (`agent-governor` / `agov`)

Cross-repository, cross-machine, cross-host agent capability governance kernel for **Antigravity (`agy`)**, **Claude Code (`claude`)**, **Codex (`codex`)**, and **DeepSeek Harness (`dsh`)**.

## Design Principles

1. **Control Plane vs. Reasoning Plane Separation**:
   - **Class A (`A_MANDATORY`)**: Fail-closed SQLite Receipt Gates (`capability_receipts`) with SHA-256 content binding and TTLs, enforced identically across all 4 hosts regardless of native hook support.
   - **Class B (`B_CONTEXT_PUSH`)**: 0-Token deterministic routing (`< 150ms`, `<= 800B` per-turn injection) fed via `SessionStart` / `PreInvocation` / `UserPromptSubmit` hooks and background `task_prefetch`.
   - **Class C (`C_ON_DEMAND`)**: Single low-friction capability discovery entrypoint (`agov find "<intent>" --json`) backed by a zero-copy `stat()`-fingerprinted capability graph.
2. **Three-Layer Portability**:
   - **Generic Engine (`uv tool install`)**: Zero project-specific business logic.
   - **Repo Declaration (`.agent-governor/governor.yaml` + portable `.agents/hooks.json`)**: Pure declarative YAML/JSON committed in any repo.
   - **Machine Runtime (gitignored)**: Compiled cache, rendered `.claude/settings.json`, SQLite receipts, and JSONL usage/miss telemetry.

## Quick Start (5-Minute New Repo Onboarding)

```bash
uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-governor"
agov init --repo . --id my-project --json
agov sync --repo . --json
agov doctor --repo . --json
agov find "deploy site" --repo . --json
```

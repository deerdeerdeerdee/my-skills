# Media Forge Agent Maintainer & Upgrade Guide

> Any Agent modifying, upgrading, or debugging `media-forge` MUST follow this contract so changes stay clean, tested, and identically synced across all 4 Agent hosts (Antigravity, Claude Code, Codex, DeepSeek Harness).

## 1. Single Source of Truth & Hard Invariants

- **Canonical source**: Edit ONLY the `my-skills/media-forge/` repository copy. **Never edit installed copies** under `~/.gemini/config/skills/media-forge`, `~/.agents/skills/media-forge`, or `~/.claude/skills/media-forge` directly (they are overwritten on sync).
- **Architecture ceilings** (hard-enforced by `tests/test_arch_hygiene.py`):
  - Every Python module under `scripts/media_forge_pkg/` MUST stay **`<= 400` lines** (`scripts/media_forge_ctl.py <= 100` lines). Split cohesive submodules rather than inflating one file.
  - `SKILL.md` MUST stay **`<= 160` lines** and **`<= 7,500` bytes**. Put detailed SOPs into `references/`.
  - **Zero private leakage**: Never hardcode personal relay domains, API keys, or machine-local home paths in tracked source or tests.
- **Test isolation**: All unit tests MUST pass `include_home=False` and an isolated temp `project_dir=tmp_path / ...` to `load_config(...)` so tests never read or mutate `~/.media-forge/` or the host workspace's `ledger.db`.

## 2. Standard Change -> Test -> Reinstall -> 4-Agent Sync Loop

```bash
# 1. Run full unit + architecture hygiene suite (from my-skills/media-forge)
uv run --project ./media-forge --extra dev pytest -v ./media-forge/tests

# 2. Reinstall mf CLI preserving rapidocr-onnxruntime (avoids proxy wheel stalls)
uv tool install --force --reinstall-package media-forge --with rapidocr-onnxruntime ./media-forge

# 3. Sync identical copies (excluding __pycache__, .venv, .pytest_cache, .git, uv.lock) to:
#    - ~/.gemini/config/skills/media-forge
#    - ~/.agents/skills/media-forge
#    - ~/.claude/skills/media-forge
#    and verify identical SHA-256 tree hashes across all 4 locations.

# 4. Run skill quality gate against a synced copy (not the .venv repo dir)
knowledge-guard check-skill --path ~/.gemini/config/skills/media-forge --strict-quality

# 5. Live smoke checks (zero cost)
mf doctor --hygiene
mf evolve scorecard
mf dashboard
```

## 3. Extension Points (Prefer Configuration Over Code)

- **New relay / API**: Use `mf relay add --api-key-stdin` + `mf relay audit` + `mf relay promote` (or `mf relay add-channel --protocol http_async_template`) — zero code edits required.
- **New project recipe or Style Kit**: Add under `<repo>/.media-forge.yaml` (`recipes:`) or `<repo>/.media-forge/styles/<id>/style.yaml` — keep `media-forge` core domain-agnostic.
- **New business sink**: Add a small module under `scripts/media_forge_pkg/sinks/` and register it in `pipeline.py` (`_sync_project_sink`).

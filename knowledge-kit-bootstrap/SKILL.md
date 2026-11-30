---
name: knowledge-kit-bootstrap
description: Bootstrap or diagnose the cross-OS Video & Text Knowledge Engineering toolkit (`video2agent` CLI + `uv run` Python >=3.12 guardrails + `npx skills add`) onto a new machine or any existing repository without copying template scripts or pre-creating rigid folders.
---

# Knowledge Kit Bootstrap

Set up the video + primary-text learning mechanism across **Windows / macOS / Linux** and across repositories using `uv` + `npx skills add` — **never by copy-pasting tool scripts or pre-drawing business directories**.

## 1. Host Setup (`uv` + Python >=3.12 + `video2agent`)

Run host diagnostics in any repo with `video-knowledge-ingest` installed:

```bash
uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py doctor
```

Install missing system components per OS (never into bare system Python):

| Component | Windows | macOS | Linux |
|---|---|---|---|
| **uv** | `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 \| iex"` | `curl -LsSf https://astral.sh/uv/install.sh \| sh` | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| **Python >=3.12** | `uv python install 3.12` | `uv python install 3.12` | `uv python install 3.12` |
| **FFmpeg** | `winget install Gyan.FFmpeg` | `brew install ffmpeg` | `sudo apt install -y ffmpeg` |
| **Video2Agent** | `uv tool install "video2agent[ocr,browser]"` | `uv tool install "video2agent[ocr,browser]"` | `uv tool install "video2agent[ocr,browser]"` |

Optional offline/login steps (never bypass CAPTCHA/login checks):
- `video2agent models download --model small` · `video2agent biliauth` · `video2agent douyin login`

## 2. Install & One-Step Setup Into a Target Repository

**Default (project-level install with `--copy` — avoids Windows symlink issues and leaves software repos untouched)**:

```bash
npx skills add deerdeerdeerdee/my-skills --skill video2agent-cli video-knowledge-ingest knowledge-kit-bootstrap --copy -y
```

> **Windows / Multi-Agent Pitfall Guardrails**:
> - Always include `--copy` on Windows (prevents symlink permission issues across agents).
> - If `npx skills add` only populates `.claude/skills/` instead of `.agents/skills/`, `setup-repo` automatically copies those skills into `.agents/skills/` and appends `skills-lock.json` to `.gitignore`.
> - Global `-g` remains strictly optional for users who use video learning in almost every repo.

Then run the idempotent repo wiring command (auto-detects Chinese vs English `AGENTS.md`, heals `.claude -> .agents/skills/`, updates `.gitignore` + `skills-lock.json`, detects native repo check scripts, never creates blank folders, and checks `doctor`):

```bash
uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py setup-repo --root .
# Optional: add --with-commands to copy bundled shortcuts (commands/*.md) into project .claude/commands/
```

## 3. Keep `my-skills` Clean & CLI Graduation Path

- Maintain only cross-repo generic skills in `my-skills` (`video2agent-cli`, `video-knowledge-ingest`, `knowledge-kit-bootstrap`). Never commit domain notes, `.video2agent/`, cookies, `.dsh-project-memory/`, or local machine paths.
- Before pushing: run `uv run video-knowledge-ingest/scripts/test_knowledge_guard.py -v` and `check-skill` (`ERROR=0`).
- **CLI graduation**: `knowledge_guard.py` is currently a PEP 723 single-file script. When subcommands grow, add `pyproject.toml` (`[project.scripts]`) for `uv tool install` / `uvx` without changing CLI flags or `SKILL.md` thin shells.

---
name: knowledge-kit-bootstrap
description: Bootstrap or diagnose the cross-OS Video & Text Knowledge Engineering toolkit (`video2agent` CLI + `uv run` Python >=3.12 guardrails + `npx skills add`) onto a new machine or any existing repository without copying template scripts or pre-creating rigid folders.
---

# Knowledge Kit Bootstrap

Set up the video + primary-text learning mechanism across **Windows / macOS / Linux** and across repositories using native package managers (`uv` + `npx skills add`) — **never by copy-pasting scripts or pre-drawing business directories**.

## 1. Host Setup (`uv` + Python >=3.12 + `video2agent`)

Check host readiness via any installed `video-knowledge-ingest` skill:

```bash
uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py doctor
```

Install missing system components per OS (never install into bare system Python):

| Component | Windows | macOS | Linux |
|---|---|---|---|
| **uv** | `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 \| iex"` | `curl -LsSf https://astral.sh/uv/install.sh \| sh` | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| **Python >=3.12** | `uv python install 3.12` | `uv python install 3.12` | `uv python install 3.12` |
| **FFmpeg** | `winget install Gyan.FFmpeg` | `brew install ffmpeg` | `sudo apt install -y ffmpeg` |
| **Video2Agent** | `uv tool install "video2agent[ocr,browser]"` | `uv tool install "video2agent[ocr,browser]"` | `uv tool install "video2agent[ocr,browser]"` |

Optional offline/login steps (never bypass CAPTCHA/login checks):
- `video2agent models download --model small`
- `video2agent biliauth` / `video2agent douyin login`

## 2. Install Into Any Target Repository (`npx skills add`)

Install only the **generic learning capability** into the target repo — do NOT create preset `研究/<Domain>` directories or copy pilot notes:

```bash
npx skills add deerdeerdeerdee/my-skills@video-knowledge-ingest
npx skills add deerdeerdeerdee/my-skills@video2agent-cli
# Optional: also install knowledge-kit-bootstrap for future setup checks
```

Then let the Agent read the target repo's `README.md`, `AGENTS.md`, and directory tree so new knowledge merges organically into where work already happens. Keep tool invocation short in the target repo's `AGENTS.md` / `CLAUDE.md` (load `video-knowledge-ingest` when ingesting videos/primary texts; run `uv run ... knowledge_guard.py` before high-stakes delivery).

## 3. Maintain the Tool Distribution Repo (`my-skills`) & CLI Graduation

- **What belongs in `my-skills`**: Only cross-project generic skills (`video2agent-cli`, `video-knowledge-ingest`, `knowledge-kit-bootstrap`). Never commit domain notes, `.video2agent/`, cookies, or local machine paths.
- **Pre-push check**: Run `uv run <path-to-knowledge_guard.py> check-skill --path <skill-dir>` (`ERROR = 0`) before pushing updates to `my-skills`.
- **Graduation path to standalone CLI**: `knowledge_guard.py` is currently a single-file PEP 723 script (`requires-python = ">=3.12"`). Once subcommands grow, promote it to a `pyproject.toml` package installed via `uv tool install` / `uvx` while keeping `SKILL.md` as a thin decision shell pointing Agents to `<cli> --help` and `guide --json`.

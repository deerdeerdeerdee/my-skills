---
name: knowledge-kit-bootstrap
description: Bootstrap or diagnose the cross-OS Video & Text Knowledge Engineering toolkit (`video2agent` CLI + `uv run` Python >=3.12 guardrails + `npx skills add`) onto a new machine or any existing repository without copying template scripts or pre-creating rigid folders. Do NOT use for listing a creator, inspecting a video, or distilling a lesson in an already configured workspace.
---

# Knowledge Kit Bootstrap

Set up the video + primary-text learning mechanism across **Windows / macOS / Linux** and across repositories using `uv` + `npx skills add` — **never by copy-pasting tool scripts or pre-drawing business directories**.

## 1. Host Setup (`uv` + Python >=3.12 + `video2agent` + `knowledge-guard`)

Run host diagnostics (`knowledge-guard` if installed globally, or `uv run` in any repo with `video-knowledge-ingest`):

```bash
knowledge-guard doctor
# or fallback without global install:
uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py doctor
```

Install missing system components per OS (never into bare system Python):

| Component | Windows | macOS | Linux |
|---|---|---|---|
| **uv** | `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 \| iex"` | `curl -LsSf https://astral.sh/uv/install.sh \| sh` | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| **Python >=3.12** | `uv python install 3.12` | `uv python install 3.12` | `uv python install 3.12` |
| **FFmpeg** | `winget install Gyan.FFmpeg` | `brew install ffmpeg` | `sudo apt install -y ffmpeg` |
| **Video2Agent** | `uv tool install --with "av<17" "video2agent[asr,fast-asr,ocr,browser]>=0.8.0"` | `uv tool install --with "av<17" "video2agent[asr,fast-asr,ocr,browser]>=0.8.0"` | `uv tool install --with "av<17" "video2agent[asr,fast-asr,ocr,browser]>=0.8.0"` |
| **knowledge-guard** | `uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git"` | `uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git"` | `uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git"` |

*(Adding `fast-asr` enables 4-tier `sherpa-onnx` local ASR with `sensevoice` default; pinning `av<17` keeps `faster-whisper` fallback working against PyAV 17+/19—repair via `uv pip install --python <v2a-python> "av<17"`. Windows/macOS also support built-in OS OCR without `[ocr]`.)*

Optional offline/login steps (never bypass CAPTCHA/login checks):
- For DSH, match the engine and plugin releases across installed profiles. Follow `video2agent-cli` setup and verify creator discovery with `video2agent discover --help` before listing Bilibili uploads.
- `video2agent models setup` (default `sensevoice` ~229 MB; legacy Whisper models remain compatible) · `video2agent biliauth` · `video2agent douyin login`

## 2. First-Time Install Into a Target Repository (Run Inside Target Root)

**Default (project-level install with `--copy` — avoids Windows symlink issues and leaves dev repos untouched)**:

```bash
cd <target-repo>
npx skills add deerdeerdeerdee/my-skills --skill video2agent-cli video-knowledge-ingest knowledge-kit-bootstrap skill-creator -a antigravity claude-code --copy -y
```

**Recommended global tool install (`skill-creator`)**: Installing `skill-creator` globally ensures any repo on the machine can design and A/B-gate skills even before onboarding the full learning kit:

```bash
npx skills add deerdeerdeerdee/my-skills --skill skill-creator -g -a antigravity claude-code --copy -y
```

> - Always include `--copy` on Windows; `-g` global install is optional for repo-specific kits and recommended for `skill-creator`.
> - If `.claude/skills/` exists without `.agents/skills/`, `setup-repo` copies it across and ignores `skills-lock.json`.

`setup-repo` is a **subcommand of `knowledge-guard`** (or bundled in `video-knowledge-ingest`), run from `<target-repo>` (or ask an Agent *"用 `knowledge-kit-bootstrap` 初始化当前仓库"* / run `/knowledge-setup`):

```bash
knowledge-guard setup-repo --root . --with-commands --with-hooks
# or fallback: uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py setup-repo --root . --with-commands --with-hooks
```

## 3. Iterate & Upgrade Existing Repositories (Zero Business Pollution)

1. **Three-tier workflow**: Prototype in sandbox (`agent_daily_chat`) -> publish generic updates to `deerdeerdeerdee/my-skills` -> pull into business repos (`foreign-trade`, etc.). Never edit generic skills directly in a business repo.
   - **Previewing local `my-skills` edits**: Never run `npx skills add <local-path>` inside a business repo (it overwrites `skills-lock.json`'s upstream GitHub source). Push `my-skills` first and pull from `deerdeerdeerdee/my-skills`, or test locally via `uv tool install <local-my-skills> --force`.
2. **Global guardrail CLI upgrade** (updates `knowledge-guard` / `kguard` across all repos in one command):
   ```bash
   uv tool upgrade knowledge-guard
   ```
3. **Routine skill/prompt upgrade** (refreshes both `.agents/skills/` and `.claude/skills/` with zero Git diff in business repos; run `npx --yes skills update -g -y` to update global `skill-creator`):
   ```bash
   npx --yes skills add deerdeerdeerdee/my-skills --skill video2agent-cli video-knowledge-ingest knowledge-kit-bootstrap skill-creator -a antigravity claude-code --copy -y
   ```
   *(Keep both `.agents/skills/` and `.claude/skills/` on Windows — never delete `.claude/skills/` as a "duplicate", because Claude Code and multi-agent failover depend on it without symlink pitfalls. Note `npx skills update -p -y` only refreshes `.agents/skills/`; if used, follow with `setup-repo --upgrade` below to sync `.claude/skills/`.)*
4. **Entry-rule or slash-command template upgrade**:
   ```bash
   knowledge-guard setup-repo --root . --with-commands --with-hooks --upgrade
   ```
   *(If `video2agent-cli/SKILL.md` changed, refresh any global IDE plugin copy separately. Passing `--with-hooks` also registers `knowledge-guard hook-stop` in `.agents/hooks.json` so Agents with uncommitted `视频学习/` or triage-ledger edits cannot stop without running `knowledge-guard check-handoff`. Keep rules and hooks repo-scoped via `--with-hooks` rather than a global IDE plugin so pure software repositories stay untouched across Antigravity, DSH, Claude Code, and Codex.)*

## 4. Two-Tier Skill Assets (`my-skills` vs Repo-Owned) & CLI Graduation

- **Generic cross-repo skills (`my-skills`)**: Maintain domain-agnostic skills in `my-skills` (distributed via `npx skills add ... --copy -y`; ignored by business `.gitignore`). Promote repo-created skills here once generalized cleanly without private brand/path ties.
- **Project-owned skills (business repo)**: Keep domain-bound skills in `<repo>/.agents/skills/<name>/` and allowlist them in `.gitignore` (`!.agents/skills/<name>/`) so `git clone` migrates them automatically; verify via `knowledge-guard check-skill --path .agents/skills --repo-root . --strict-tracking`.
- **CI validation boundary**: Because generic skills (`knowledge_guard.py`) are gitignored in business repos, CI (`check.yml`) must NOT invoke `.agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py` directly on a clean checkout or commit generic skills into business Git. Validate allowlisted project-owned skills inside the repo's own native checker (e.g., `scripts/check-docs.mjs` reading `.gitignore`'s `!.agents/skills/<name>/` allowlist).
- Never commit domain notes, `.video2agent/`, cookies, `.dsh-project-memory/`, or local paths into `my-skills`.
- Before pushing: run `uv run video-knowledge-ingest/scripts/test_knowledge_guard.py -v` and `check-skill` (`ERROR=0`).
- **CLI packaging**: `knowledge_guard.py` is packaged via root `pyproject.toml` (`[project.scripts]` -> `knowledge-guard` / `kguard`, bundling `knowledge-kit-bootstrap/commands`) with zero third-party dependencies, so `uv tool install` / `uv tool upgrade knowledge-guard` updates all repos globally while keeping `uv run <skill>/scripts/knowledge_guard.py` 100% compatible.

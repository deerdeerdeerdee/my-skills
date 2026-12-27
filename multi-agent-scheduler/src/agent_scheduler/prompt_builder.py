"""Static-first, dynamic-last prompt assembler for high cache hit rates across all 4 agents."""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

from .workspace import RunWorkspace

_FRONTMATTER_RE = re.compile(r"\A---\r?\n.*?\r?\n---\r?\n*", re.DOTALL)

_HEADLESS_DISCIPLINE = """\
## Headless Execution Discipline
- You are running unattended. Never ask clarifying questions or wait for user confirmation.
- Write your structured final result JSON to the exact `OUTPUT_PATH` provided in the runtime context below.
- If a genuine login, QR scan, 2FA, payment, or interactive CAPTCHA blocks progress, do NOT bypass it: write `{"status": "NEEDS_HUMAN", "reason": "<exact blocker>"}` to `OUTPUT_PATH` and stop immediately.
"""


def load_skill_body(
    skill_name: str,
    *,
    repo_root: Path,
    user_home: Path | None = None,
) -> str:
    clean = str(skill_name or "").strip()
    if not clean:
        return ""
    home = user_home or Path.home()
    candidates = [
        repo_root / ".agents" / "skills" / clean / "SKILL.md",
        repo_root / ".claude" / "skills" / clean / "SKILL.md",
        home / ".agents" / "skills" / clean / "SKILL.md",
        home / ".claude" / "skills" / clean / "SKILL.md",
        home / ".gemini" / "config" / "skills" / clean / "SKILL.md",
    ]
    for path in candidates:
        if path.is_file():
            raw = path.read_text(encoding="utf-8-sig").strip()
            return _FRONTMATTER_RE.sub("", raw, count=1).strip()
    return ""


def _render_static_placeholders(text: str, repo_root: Path) -> str:
    return text.replace("{{REPO_ROOT}}", str(repo_root))


def build_prompt(
    *,
    base_prompt: str,
    ws: RunWorkspace,
    tier_prompt_hint: str = "",
    preload_skills: list[str] | None = None,
    dynamic_vars: dict[str, Any] | None = None,
    dynamic_context_md: str = "",
    retry_errors: list[str] | None = None,
    timeout_seconds: int | None = None,
    now_utc: dt.datetime | None = None,
    timezone_name: str = "UTC",
    user_home: Path | None = None,
) -> str:
    """Assemble prompt with strictly static prefix first and dynamic runtime context last."""
    sections: list[str] = []

    # 1. Static business prompt
    sections.append(_render_static_placeholders(base_prompt.strip(), ws.repo_root))

    # 2. Optional preloaded skill bodies (static)
    if preload_skills:
        skill_blocks: list[str] = []
        for sname in preload_skills:
            body = load_skill_body(sname, repo_root=ws.repo_root, user_home=user_home)
            if body:
                skill_blocks.append(f"### Preloaded Skill: `{sname}`\n{body}")
        if skill_blocks:
            sections.append("## Preloaded Required Skills\n\n" + "\n\n".join(skill_blocks))

    # 3. Tier execution style hint (static per tier)
    hint = (tier_prompt_hint or "").strip()
    if hint:
        sections.append(f"## Tier Execution Style\n{hint}")

    # 4. Universal headless discipline (static)
    sections.append(_HEADLESS_DISCIPLINE.strip())

    # 5. Dynamic runtime context (always at tail to preserve prompt prefix cache)
    ts = now_utc or dt.datetime.now(dt.timezone.utc)
    ts_iso = ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    runtime_lines = [
        "## Runtime Context (Dynamic)",
        f"- UTC Timestamp: `{ts_iso}` (Project Timezone: `{timezone_name}`)",
        f"- Working Directory (`CWD`): `{ws.cwd}`",
        f"- Repository Root: `{ws.repo_root}`",
        f"- Output JSON Path (`OUTPUT_PATH`): `{ws.output_path}`",
        f"- Artifacts Directory (`ARTIFACTS_DIR`): `{ws.artifacts_dir}`",
    ]
    if ws.input_path.is_file():
        runtime_lines.append(f"- Input Packet Path (`INPUT_PATH`): `{ws.input_path}`")
    if isinstance(timeout_seconds, int) and timeout_seconds > 0:
        mins = max(1, round(timeout_seconds / 60))
        runtime_lines.append(
            f"- Soft Time Budget: ~{mins}m ({timeout_seconds}s ceiling). Flush incremental progress to `OUTPUT_PATH` early and wrap up cleanly before budget expires."
        )
    if dynamic_vars:
        runtime_lines.append("- Dynamic Vars: `" + json.dumps(dynamic_vars, ensure_ascii=False) + "`")
    if dynamic_context_md.strip():
        runtime_lines.append("\n" + dynamic_context_md.strip())
    sections.append("\n".join(runtime_lines))

    # 6. Optional verify/review correction feedback (appended at very end on retry)
    if retry_errors:
        err_lines = "\n".join(f"- {e}" for e in retry_errors)
        sections.append(
            "## Correction Required (Previous Verification Failed)\n"
            "Fix every issue below and rewrite `OUTPUT_PATH` cleanly:\n"
            f"{err_lines}"
        )

    return "\n\n".join(s for s in sections if s.strip()) + "\n"

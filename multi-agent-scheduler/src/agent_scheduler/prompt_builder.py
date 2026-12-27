"""Static-first, dynamic-last prompt assembler for high cache hit rates across all 4 agents."""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

from .workspace import RunWorkspace

_FRONTMATTER_RE = re.compile(r"\A---\r?\n.*?\r?\n---\r?\n*", re.DOTALL)
_CONTEXT_INLINE_MAX_BYTES = 16_384

_HEADLESS_DISCIPLINE = """\
## Headless Execution Discipline
- You are running unattended. Never ask clarifying questions or wait for user confirmation.
- Write your structured final result JSON to the exact `OUTPUT_PATH` provided in the runtime context below.
- If a genuine login, QR scan, 2FA, payment, or interactive CAPTCHA blocks progress, do NOT bypass it: write `{"status": "NEEDS_HUMAN", "reason": "<exact blocker>"}` to `OUTPUT_PATH` and stop immediately.
"""

_PARALLEL_ISOLATION = """\
## Parallel Shard Discipline
- Process ONLY the scope assigned in your `INPUT_PATH` and `Role Focus`.
- Write ONLY to your own `OUTPUT_PATH` and `ARTIFACTS_DIR`. Never mutate shared databases, CSVs, or sibling shard files.
"""

_RELAY_HANDOFF_PROTOCOL = """\
## Serial Relay Handoff Protocol (Mandatory)
- You are one baton in a serial relay sharing the same workspace. Never redo work listed in `Previous Handoff.completed` unless fixing a concrete bug.
- Your final JSON at `OUTPUT_PATH` MUST include a concise `handoff` object with all 5 keys:
  - `completed`: list of short strings describing what this baton completed.
  - `artifacts`: list of file paths created or modified in this baton.
  - `decisions`: list of locked conventions/rules/assumptions downstream batons must preserve.
  - `next_focus`: single concise instruction telling the next baton where to start.
  - `control`: `"CONTINUE"` (pass baton immediately), `"DONE_ALL"` (entire task is finished; stop relay early), or `"NEEDS_HUMAN"` (blocked on login/CAPTCHA/human decision).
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


def _render_context_files(context_files: list[str] | None, repo_root: Path) -> str:
    if not context_files:
        return ""
    resolved: list[tuple[str, Path, int]] = []
    total = 0
    for cf in context_files:
        p = Path(str(cf))
        full = p if p.is_absolute() else (repo_root / p)
        if full.is_file():
            sz = full.stat().st_size
            total += sz
            resolved.append((str(cf), full, sz))
    if not resolved:
        return ""
    if total <= _CONTEXT_INLINE_MAX_BYTES:
        blocks = [f"### Shared Context: `{label}`\n{full.read_text(encoding='utf-8-sig').strip()}" for label, full, _ in resolved]
        return "## Shared Baseline Context\n\n" + "\n\n".join(blocks)
    lines = ["## Shared Baseline Context (Read on Demand)"]
    for label, full, sz in resolved:
        lines.append(f"- `{label}` ({sz} bytes): `{full}`")
    return "\n".join(lines)


def _render_output_contract(contract: dict[str, Any] | None) -> str:
    if not isinstance(contract, dict) or not contract:
        return ""
    lines = ["## Output Contract (Enforced Automatically on `OUTPUT_PATH`)"]
    req_keys = [str(k) for k in (contract.get("required_keys") or []) if str(k)]
    if req_keys:
        lines.append("- Required top-level JSON keys: `" + "`, `".join(req_keys) + "`")
    if contract.get("require_non_empty"):
        lines.append("- Every required key must be non-empty.")
    status_field = str(contract.get("status_field") or "").strip()
    if status_field:
        lines.append(f"- Status field `{status_field}` must be present and valid.")
    return "\n".join(lines) if len(lines) > 1 else ""


def build_prompt(
    *,
    base_prompt: str,
    ws: RunWorkspace,
    tier_prompt_hint: str = "",
    preload_skills: list[str] | None = None,
    context_files: list[str] | None = None,
    output_contract: dict[str, Any] | None = None,
    execution_mode: str = "",
    step_inputs: dict[str, str] | None = None,
    role_hint: str = "",
    prev_handoff: dict[str, Any] | None = None,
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

    # 3. Optional shared baseline context files (static across all shards -> high cache hit)
    ctx_block = _render_context_files(context_files, ws.repo_root)
    if ctx_block:
        sections.append(ctx_block)

    # 4. Tier execution style hint (static per tier)
    hint = (tier_prompt_hint or "").strip()
    if hint:
        sections.append(f"## Tier Execution Style\n{hint}")

    # 5. Universal headless discipline + mode protocol + output contract (static)
    sections.append(_HEADLESS_DISCIPLINE.strip())
    if execution_mode == "parallel":
        sections.append(_PARALLEL_ISOLATION.strip())
    elif execution_mode == "relay":
        sections.append(_RELAY_HANDOFF_PROTOCOL.strip())
    contract_block = _render_output_contract(output_contract)
    if contract_block:
        sections.append(contract_block)

    # 6. Dynamic runtime context (always at tail to preserve prompt prefix cache)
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
    if step_inputs:
        runtime_lines.append("- Immutable Upstream Step Outputs (read directly for cross-checking):")
        for dep_id, dep_path in step_inputs.items():
            runtime_lines.append(f"  - `{dep_id}`: `{dep_path}`")
    if isinstance(timeout_seconds, int) and timeout_seconds > 0:
        mins = max(1, round(timeout_seconds / 60))
        runtime_lines.append(
            f"- Soft Time Budget: ~{mins}m ({timeout_seconds}s ceiling). Flush incremental progress to `OUTPUT_PATH` early and wrap up cleanly before budget expires."
        )
    if role_hint.strip():
        runtime_lines.append(f"- Role Focus: {role_hint.strip()}")
    if dynamic_vars:
        runtime_lines.append("- Dynamic Vars: `" + json.dumps(dynamic_vars, ensure_ascii=False) + "`")
    if isinstance(prev_handoff, dict) and prev_handoff:
        runtime_lines.append(
            "- Previous Relay Handoff (continue directly from this state):\n```json\n"
            + json.dumps(prev_handoff, ensure_ascii=False, indent=2)
            + "\n```"
        )
    if dynamic_context_md.strip():
        runtime_lines.append("\n" + dynamic_context_md.strip())
    sections.append("\n".join(runtime_lines))

    # 7. Optional verify/review correction feedback (appended at very end on retry)
    if retry_errors:
        err_lines = "\n".join(f"- {e}" for e in retry_errors)
        sections.append(
            "## Correction Required (Previous Verification Failed)\n"
            "Fix every issue below and rewrite `OUTPUT_PATH` cleanly:\n"
            f"{err_lines}"
        )

    return "\n\n".join(s for s in sections if s.strip()) + "\n"

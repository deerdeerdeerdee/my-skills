#!/usr/bin/env python3
"""Canonical single-command installer & docs-only skill synchronizer for my-skills uv tools.

Enforces clean separation of concerns:
- Executable Python code lives ONLY in the installed `uv tool` environment (`~/.local/bin/` + `uv tool dir`).
- Skill directories (`~/.gemini/config/skills/`, `~/.agents/skills/`, `~/.claude/skills/`, and optional `<repo>/.agents/skills/`)
  receive ONLY documentation (`SKILL.md` + `references/`), and any stale shadow `src/` / `scripts/` / `tests/` directories
  inside those skill roots are actively purged so old copies can NEVER hijack new upgrades.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Map skill folder name -> uv tool package name (all packaged as standalone uv tools)
UV_TOOL_MAP: dict[str, str] = {
    "multi-agent-scheduler": "agent-scheduler",
    "agent-web-gateway": "agent-web-gateway",
    "agent-contact-gateway": "agent-contact-gateway",
    "media-forge": "media-forge",
    "agent-hands": "agent-hands",
    "cad-forge": "cad-forge",
    "agent-governor": "agent-governor",
}

SHADOW_DIRS = ("src", "scripts", "tests", "__pycache__")
SHADOW_FILES = ("pyproject.toml", "uv.lock")


def _uv_tool_dir() -> Path:
    res = subprocess.run(["uv", "tool", "dir"], capture_output=True, text=True, check=True)
    return Path(res.stdout.strip())


def _tool_python(tool_name: str) -> Path | None:
    base = _uv_tool_dir() / tool_name
    for cand in (base / "Scripts" / "python.exe", base / "bin" / "python"):
        if cand.is_file():
            return cand
    return None


def install_uv_tool(skill_name: str, *, full_reinstall: bool = False) -> None:
    pkg_dir = REPO_ROOT / skill_name
    tool_name = UV_TOOL_MAP[skill_name]
    if not (pkg_dir / "pyproject.toml").is_file():
        raise FileNotFoundError(f"Missing pyproject.toml in {pkg_dir}")
    py = _tool_python(tool_name)
    if py is not None and not full_reinstall:
        # Fast, Windows-lock-safe in-place wheel upgrade inside existing tool venv
        cmd = ["uv", "pip", "install", "--no-deps", "--force-reinstall", "--no-cache", "--python", str(py), str(pkg_dir)]
    else:
        cmd = ["uv", "tool", "install", "--force", "--reinstall", "--no-cache", str(pkg_dir)]
    print("RUN:", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def sync_docs_only(skill_name: str, *, extra_repos: list[Path] | None = None) -> list[str]:
    src_dir = REPO_ROOT / skill_name
    src_skill = src_dir / "SKILL.md"
    if not src_skill.is_file():
        raise FileNotFoundError(f"Missing SKILL.md in {src_dir}")
    src_refs = src_dir / "references"

    home = Path.home()
    targets: list[Path] = [
        home / ".gemini" / "config" / "skills" / skill_name,
        home / ".agents" / "skills" / skill_name,
        home / ".claude" / "skills" / skill_name,
    ]
    for repo in extra_repos or []:
        r = repo.expanduser().resolve()
        if (r / ".agents" / "skills" / skill_name).is_dir():
            targets.append(r / ".agents" / "skills" / skill_name)
        if (r / ".claude" / "skills" / skill_name).is_dir():
            targets.append(r / ".claude" / "skills" / skill_name)

    synced: list[str] = []
    for dst in targets:
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_skill, dst / "SKILL.md")
        if src_refs.is_dir():
            dst_refs = dst / "references"
            if dst_refs.exists():
                shutil.rmtree(dst_refs)
            shutil.copytree(src_refs, dst_refs)
        # Actively purge shadow code copies so old code can never hijack installed uv tools
        for sd in SHADOW_DIRS:
            sp = dst / sd
            if sp.is_dir():
                shutil.rmtree(sp)
        for sf in SHADOW_FILES:
            fp = dst / sf
            if fp.is_file():
                fp.unlink()
        synced.append(str(dst))
    return synced


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Upgrade my-skills uv tool(s) and sync docs-only skills across all hosts.")
    p.add_argument("skills", nargs="*", help=f"Skill names to upgrade/sync (default: all -> {', '.join(UV_TOOL_MAP)})")
    p.add_argument("--repo", action="append", default=[], help="Optional project repo root to also mirror docs-only skills into")
    p.add_argument("--docs-only", action="store_true", help="Skip uv package reinstall; only sync SKILL.md/references & purge shadow code")
    p.add_argument("--full-reinstall", action="store_true", help="Force full `uv tool install --force --reinstall --no-cache`")
    args = p.parse_args(argv)

    targets = args.skills or list(UV_TOOL_MAP.keys())
    unknown = [s for s in targets if s not in UV_TOOL_MAP]
    if unknown:
        print(f"ERROR: unknown uv-managed skill(s): {unknown}. Valid: {list(UV_TOOL_MAP)}", file=sys.stderr)
        return 2

    repos = [Path(r) for r in args.repo]
    for sk in targets:
        if not args.docs_only:
            install_uv_tool(sk, full_reinstall=args.full_reinstall)
        synced = sync_docs_only(sk, extra_repos=repos)
        print(f"[OK] {sk}: synced docs-only to {len(synced)} root(s) (shadow code purged)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

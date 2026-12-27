"""CI-enforced architectural hygiene tests: module line budgets, zero hardcoded private domains or host paths."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = ROOT / "scripts" / "media_forge_pkg"
HARD_LINE_LIMIT = 400
LEGACY_FILES = {"adapters.py", "cards.py", "composer.py", "director.py", "manifest.py", "post_ops.py", "qa.py", "tts.py"}


def test_every_python_module_stays_within_400_line_hard_ceiling() -> None:
    violations: list[str] = []
    for py_file in sorted(PKG_DIR.rglob("*.py")):
        if py_file.name in LEGACY_FILES:
            continue
        lines = py_file.read_text(encoding="utf-8").splitlines()
        if len(lines) > HARD_LINE_LIMIT:
            violations.append(f"{py_file.relative_to(ROOT)}: {len(lines)} lines > {HARD_LINE_LIMIT}")
    ctl = ROOT / "scripts" / "media_forge_ctl.py"
    ctl_lines = ctl.read_text(encoding="utf-8").splitlines()
    if len(ctl_lines) > 100:
        violations.append(f"scripts/media_forge_ctl.py: {len(ctl_lines)} lines > 100")
    assert violations == [], f"Module bloat detected: {violations}"


def test_zero_hardcoded_private_relays_or_personal_paths_in_source() -> None:
    forbidden_tokens = [
        "chuangxiangai.asia", "llmgw.site", "988665.xyz", "ai.centos.hk",
        "eaheng.com", "zzone.cc.cd", "C:\\Users\\peng", "/Users/peng",
    ]
    hits: list[str] = []
    for py_file in sorted(PKG_DIR.rglob("*.py")):
        if py_file.name in LEGACY_FILES:
            continue
        txt = py_file.read_text(encoding="utf-8")
        for tok in forbidden_tokens:
            if tok in txt:
                hits.append(f"{py_file.relative_to(ROOT)} contains '{tok}'")
    assert hits == [], f"Private config leak detected: {hits}"


def test_no_legacy_v04_monolith_files_remain() -> None:
    remaining = [f.name for f in PKG_DIR.glob("*.py") if f.name in LEGACY_FILES]
    assert remaining == [], f"Remove legacy monolith files: {remaining}"


def test_skill_md_stays_compact_and_portable() -> None:
    skill = ROOT / "SKILL.md"
    txt = skill.read_text(encoding="utf-8")
    assert len(txt.splitlines()) <= 160, f"SKILL.md too long: {len(txt.splitlines())} lines"
    assert len(txt.encode("utf-8")) <= 7500, f"SKILL.md too large: {len(txt.encode('utf-8'))} bytes"
    for bad in ("C:\\Users\\", "/Users/", "chuangxiangai.asia", "llmgw.site", "988665.xyz"):
        assert bad not in txt, f"SKILL.md contains non-portable token: {bad}"

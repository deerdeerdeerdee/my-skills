"""Automated architecture guardrails: LOC cap, zero gateway/business terms, and skill hygiene."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

PKG_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = PKG_ROOT / "src" / "agent_scheduler"

MAX_PY_LOC = 500
MAX_TOTAL_PY_LOC = 6800

FORBIDDEN_GATEWAY_TERMS = (
    "magpie",
    "cc-switch",
    "cc_switch",
    "easytokens",
    "foye",
    "zzone",
    "provider_pool",
    "gateway_key",
)
FORBIDDEN_BUSINESS_TERMS = (
    "foreign-trade",
    "pengbridge",
    "outreach",
    "soho",
)


class ArchitectureGuardTests(unittest.TestCase):
    def test_single_file_and_total_loc_budget(self) -> None:
        total = 0
        oversized: list[str] = []
        for py in sorted(SRC_ROOT.rglob("*.py")):
            lines = len(py.read_text(encoding="utf-8").splitlines())
            total += lines
            if lines > MAX_PY_LOC:
                oversized.append(f"{py.relative_to(SRC_ROOT)}={lines} LOC (limit {MAX_PY_LOC})")
        self.assertEqual(oversized, [], f"Oversized modules: {oversized}")
        self.assertLessEqual(total, MAX_TOTAL_PY_LOC, f"Total core LOC {total} exceeds budget {MAX_TOTAL_PY_LOC}")

    def test_zero_gateway_or_business_leakage_in_src(self) -> None:
        pat = re.compile("|".join(re.escape(t) for t in (*FORBIDDEN_GATEWAY_TERMS, *FORBIDDEN_BUSINESS_TERMS)), re.I)
        hits: list[str] = []
        for f in sorted(SRC_ROOT.rglob("*")):
            if not f.is_file() or f.suffix not in {".py", ".html", ".js"}:
                continue
            txt = f.read_text(encoding="utf-8")
            for idx, line in enumerate(txt.splitlines(), 1):
                m = pat.search(line)
                if m:
                    hits.append(f"{f.relative_to(SRC_ROOT)}:{idx} matched '{m.group(0)}'")
        self.assertEqual(hits, [], f"Forbidden gateway/business references in src: {hits}")

    def test_skill_length_and_no_hardcoded_user_paths(self) -> None:
        skill_md = PKG_ROOT / "SKILL.md"
        lines = skill_md.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), 200, f"SKILL.md has {len(lines)} lines (limit 200)")
        path_pat = re.compile(r"([A-Za-z]:\\Users\\|/Users/[^/\s]+|/home/[^/\s]+)", re.I)
        bad_paths: list[str] = []
        for md in [skill_md, *sorted((PKG_ROOT / "references").glob("*.md"))]:
            txt = md.read_text(encoding="utf-8")
            for idx, line in enumerate(txt.splitlines(), 1):
                if path_pat.search(line):
                    bad_paths.append(f"{md.relative_to(PKG_ROOT)}:{idx}")
        self.assertEqual(bad_paths, [], f"Hardcoded user paths in skill docs: {bad_paths}")


if __name__ == "__main__":
    unittest.main()

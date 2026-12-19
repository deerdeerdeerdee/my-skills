"""Offline unit tests for scripts/sync_global_skills.py (100% isolated in TemporaryDirectory)."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import sync_global_skills as sgs  # noqa: E402


def _seed_skill(root: Path, name: str, body: str) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\n---\n{body}\n", encoding="utf-8")
    return d


class TestSyncGlobalSkills(unittest.TestCase):
    def test_apply_archives_non_active_and_aligns_all_three_roots(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            src_repo = Path(td) / "my-skills"
            roots = sgs.global_skill_roots(home)
            policy_path = sgs.default_policy_path(home)
            sgs.save_policy(policy_path, {"schema_version": 1, "active": ["agent-hands", "impeccable"]})

            # Seed source repo with newer agent-hands, gemini with older agent-hands + noisy ego-browser, claude with impeccable + hatch-pet
            _seed_skill(src_repo, "agent-hands", "v2 from repo")
            _seed_skill(roots["gemini"], "agent-hands", "v1 stale")
            _seed_skill(roots["gemini"], "ego-browser", "aggressive upstream")
            _seed_skill(roots["claude"], "impeccable", "ui skill")
            _seed_skill(roots["claude"], "hatch-pet", "pet skill")

            st_before = sgs.inspect_status(home_dir=home, source_repo=src_repo)
            self.assertFalse(st_before["in_sync"])
            self.assertIn("ego-browser", st_before["unexpected_global"])
            self.assertIn("hatch-pet", st_before["unexpected_global"])
            self.assertIn("agent-hands", st_before["drifted_active"])

            # Dry-run makes no disk changes
            dry = sgs.apply_policy(home_dir=home, source_repo=src_repo, dry_run=True)
            self.assertTrue(dry["ok"])
            self.assertTrue((roots["gemini"] / "ego-browser").is_dir())

            # Real apply archives noisy skills losslessly and mirrors active skills identically
            res = sgs.apply_policy(home_dir=home, source_repo=src_repo, dry_run=False)
            self.assertTrue(res["ok"])
            self.assertEqual(sorted(res["archived_skills"]), ["ego-browser", "hatch-pet"])
            self.assertEqual(res["status_after"]["counts_by_root"], {"gemini": 2, "agents": 2, "claude": 2})
            self.assertTrue(res["status_after"]["in_sync"])

            arch = sgs.default_archive_dir(home)
            self.assertTrue((arch / "ego-browser" / "SKILL.md").is_file())
            self.assertTrue((arch / "hatch-pet" / "SKILL.md").is_file())
            for r in roots.values():
                self.assertIn("v2 from repo", (r / "agent-hands" / "SKILL.md").read_text(encoding="utf-8"))
                self.assertFalse((r / "ego-browser").exists())

    def test_restore_to_project_and_restore_global_and_archive_single(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            proj = Path(td) / "smart-farm"
            (proj / ".claude" / "skills").mkdir(parents=True)
            arch = sgs.default_archive_dir(home)
            _seed_skill(arch, "gpt-taste", "gsap motion")
            _seed_skill(arch, "minimalist-ui", "warm editorial")

            # Restore to single project (does NOT touch global roots)
            r_proj = sgs.restore_skill("gpt-taste", to_project=proj, home_dir=home)
            self.assertTrue(r_proj["ok"])
            self.assertTrue((proj / ".agents" / "skills" / "gpt-taste" / "SKILL.md").is_file())
            self.assertTrue((proj / ".claude" / "skills" / "gpt-taste" / "SKILL.md").is_file())
            self.assertFalse((sgs.global_skill_roots(home)["gemini"] / "gpt-taste").exists())

            # Restore to global adds to all 3 roots & policy
            r_glob = sgs.restore_skill("minimalist-ui", to_global=True, home_dir=home)
            self.assertTrue(r_glob["ok"])
            for r in sgs.global_skill_roots(home).values():
                self.assertTrue((r / "minimalist-ui" / "SKILL.md").is_file())
            self.assertIn("minimalist-ui", sgs.load_policy(sgs.default_policy_path(home))["active"])

            # Archive single removes from all 3 roots & policy while keeping archive copy
            r_arc = sgs.archive_one_skill("minimalist-ui", home_dir=home)
            self.assertTrue(r_arc["ok"])
            for r in sgs.global_skill_roots(home).values():
                self.assertFalse((r / "minimalist-ui").exists())
            self.assertNotIn("minimalist-ui", sgs.load_policy(sgs.default_policy_path(home))["active"])
            self.assertTrue((arch / "minimalist-ui" / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()

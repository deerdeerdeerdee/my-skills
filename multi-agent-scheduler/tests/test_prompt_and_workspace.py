"""Unit tests for static-first prompt assembly, skill preloading, and workspace modes."""
from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from pathlib import Path

from agent_scheduler.prompt_builder import build_prompt
from agent_scheduler.workspace import prepare_workspace, prune_run_dirs


class PromptAndWorkspaceTests(unittest.TestCase):
    def test_static_prefix_precedes_dynamic_tail_and_preloads_skill(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            sk = repo / ".agents" / "skills" / "demo-skill"
            sk.mkdir(parents=True)
            (sk / "SKILL.md").write_text("---\nname: demo-skill\n---\nAlways cite evidence.\n", encoding="utf-8")

            ws = prepare_workspace(repo_root=repo, run_id="r-1", mode="isolated", input_data={"k": 1})
            self.assertEqual(ws.cwd, ws.run_dir / "work")
            self.assertTrue(ws.input_path.is_file())

            p1 = build_prompt(
                base_prompt="Do static work.",
                ws=ws,
                tier_prompt_hint="Be strict.",
                preload_skills=["demo-skill"],
                dynamic_vars={"batch": 1},
                now_utc=dt.datetime(2026, 12, 26, 10, 0, tzinfo=dt.timezone.utc),
            )
            p2 = build_prompt(
                base_prompt="Do static work.",
                ws=ws,
                tier_prompt_hint="Be strict.",
                preload_skills=["demo-skill"],
                dynamic_vars={"batch": 2},
                retry_errors=["missing field X"],
                now_utc=dt.datetime(2026, 12, 26, 11, 0, tzinfo=dt.timezone.utc),
            )
            marker = "## Runtime Context (Dynamic)"
            self.assertEqual(p1.split(marker)[0], p2.split(marker)[0])
            self.assertIn("Always cite evidence.", p1)
            self.assertNotIn("name: demo-skill", p1)
            self.assertIn("missing field X", p2.split(marker)[1])

    def test_prune_expired_run_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            ws = prepare_workspace(repo_root=repo, run_id="old-run", mode="repo")
            future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)
            removed = prune_run_dirs(repo, retention_days=14, now_utc=future)
            self.assertEqual(removed, 1)
            self.assertFalse(ws.run_dir.exists())


if __name__ == "__main__":
    unittest.main()

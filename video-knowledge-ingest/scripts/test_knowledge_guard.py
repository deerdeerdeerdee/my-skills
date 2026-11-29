#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Unit tests for knowledge_guard.py."""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import knowledge_guard as kg


class TestKnowledgeGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kg_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_json(self, argv: list[str]) -> tuple[int, dict]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = kg.main(argv + ["--json"])
        return rc, json.loads(buf.getvalue())

    def test_guide_self_describing(self) -> None:
        rc, data = self._run_json(["guide"])
        self.assertEqual(rc, 0)
        self.assertTrue(data["ok"])
        names = {s["name"] for s in data["subcommands"]}
        self.assertEqual(
            names,
            {"guide", "doctor", "verify-gates", "check-feedback", "check-skill", "check-anchors"},
        )

    def test_verify_gates_l1_and_l2(self) -> None:
        gates = {
            "domain": "sample-check",
            "required_patterns": [{"id": "G-1", "description": "cite ID", "pattern": r"KE-EX-\d+", "fix": "add ID"}],
            "forbidden_patterns": [{"id": "G-2", "description": "no spam", "pattern": "dear sir/madam", "fix": "remove"}],
            "conditional_gates": [{"id": "G-3", "description": "DE rule", "when_pattern": "Germany", "must_match_pattern": "UWG", "fix": "add UWG"}],
            "soft_warnings": [],
            "semantic_checks": [{"id": "S-1", "severity": "hard", "rule": "No cold email via Impressum", "must_verify": "Explicit consent first", "failure_example": "Cites UWG yet cold emails"}],
        }
        gates_file = self.tmp / "gates.json"
        gates_file.write_text(json.dumps(gates), encoding="utf-8")
        draft = self.tmp / "draft.md"
        draft.write_text("Germany plan using KE-EX-01 and UWG § 7.", encoding="utf-8")
        rubric = self.tmp / "rubric.md"

        rc_l1, d_l1 = self._run_json(["verify-gates", "--gates", str(gates_file), "--input", str(draft), "--emit-rubric", str(rubric)])
        self.assertEqual(rc_l1, 0)
        self.assertEqual(d_l1["semantic_state"], "pending")
        self.assertTrue(rubric.is_file())

        rc_req, _ = self._run_json(["verify-gates", "--gates", str(gates_file), "--input", str(draft), "--require-semantic"])
        self.assertEqual(rc_req, 1)

        rep_fail = self.tmp / "verdict_fail.json"
        rep_fail.write_text(json.dumps({"verdicts": [{"id": "S-1", "status": "fail", "reason": "Cold email allowed incorrectly"}]}), encoding="utf-8")
        rc_fail, d_fail = self._run_json(["verify-gates", "--gates", str(gates_file), "--input", str(draft), "--semantic-report", str(rep_fail), "--require-semantic"])
        self.assertEqual(rc_fail, 1)
        self.assertEqual(d_fail["l2_failures"], 1)

        rep_pass = self.tmp / "verdict_pass.json"
        rep_pass.write_text(json.dumps({"verdicts": [{"id": "S-1", "status": "pass", "reason": "Explicit consent required first"}]}), encoding="utf-8")
        rc_pass, d_pass = self._run_json(["verify-gates", "--gates", str(gates_file), "--input", str(draft), "--semantic-report", str(rep_pass), "--require-semantic"])
        self.assertEqual(rc_pass, 0)
        self.assertEqual(d_pass["semantic_state"], "passed")

    def test_check_feedback_window_and_two_batches(self) -> None:
        log_file = self.tmp / "feedback.md"
        rc_short, _ = self._run_json([
            "check-feedback", "--assertion", "KE-FT-14", "--market", "DE", "--stage", "outreach",
            "--batch", "b1", "--groups", "A vs B", "--sample-size", "20", "--window-days", "5",
            "--result", "0/20", "--verdict", "weak_counter", "--dry-run",
        ])
        self.assertEqual(rc_short, 1)

        rc_zero, _ = self._run_json([
            "check-feedback", "--assertion", "KE-FT-14", "--market", "DE", "--stage", "outreach",
            "--batch", "b1", "--groups", "A vs B", "--sample-size", "0", "--window-days", "14",
            "--result", "0", "--verdict", "support", "--dry-run",
        ])
        self.assertEqual(rc_zero, 1)

        rc_b1, d_b1 = self._run_json([
            "check-feedback", "--assertion", "KE-FT-14", "--market", "DE", "--stage", "outreach",
            "--batch", "2026-11-01", "--groups", "A vs B", "--sample-size", "20", "--window-days", "14",
            "--result", "A 0/10 | B 2/10", "--verdict", "weak_counter", "--log-file", str(log_file),
        ])
        self.assertEqual(rc_b1, 0)
        self.assertFalse(d_b1["revision_eligible"])

        rc_b2, d_b2 = self._run_json([
            "check-feedback", "--assertion", "KE-FT-14", "--market", "DE", "--stage", "outreach",
            "--batch", "2026-11-20", "--groups", "A vs B", "--sample-size", "25", "--window-days", "15",
            "--result", "A 0/12 | B 3/13", "--verdict", "weak_counter", "--log-file", str(log_file),
        ])
        self.assertEqual(rc_b2, 0)
        self.assertEqual(d_b2["prior_counters"], 1)
        self.assertTrue(d_b2["revision_eligible"])

    def test_check_skill_hygiene(self) -> None:
        bad = self.tmp / "bad-skill"
        bad.mkdir()
        (bad / "SKILL.md").write_text("---\nname: mismatch\ndescription: short\n---\n[missing](refs/nope.md)\n", encoding="utf-8")
        rc_bad, d_bad = self._run_json(["check-skill", "--path", str(bad)])
        self.assertEqual(rc_bad, 1)
        codes = {e["code"] for e in d_bad["skills"][0]["errors"]}
        self.assertEqual(codes, {"SKILL_NAME_MISMATCH", "SKILL_DESC_TOO_SHORT", "BROKEN_REL_LINK"})

        good = self.tmp / "good-skill"
        good.mkdir()
        (good / "references").mkdir()
        (good / "references" / "guide.md").write_text("# Guide\n", encoding="utf-8")
        (good / "SKILL.md").write_text(
            "---\nname: good-skill\ndescription: Valid test skill for automated guardrail checking.\n---\n\nSee [guide](references/guide.md).\n",
            encoding="utf-8",
        )
        rc_good, d_good = self._run_json(["check-skill", "--path", str(good)])
        self.assertEqual(rc_good, 0)
        self.assertEqual(d_good["error_count"], 0)

    def test_check_anchors_arbitrary_and_indexed(self) -> None:
        notes = self.tmp / "notes"
        notes.mkdir()
        clean_md = notes / "workflow.md"
        clean_md.write_text(
            "Use `[抖音 123456 @ 00:01:15]` and `[TEXT UWG-7 § 7 Abs.2 @ 2026-11-29]`.\n"
            "Official source: https://www.gesetze-im-internet.de/uwg_2004/__7.html\n",
            encoding="utf-8",
        )
        rc_ok, d_ok = self._run_json(["check-anchors", "--path", str(notes)])
        self.assertEqual(rc_ok, 0)
        self.assertEqual(d_ok["video_anchors"], 1)
        self.assertEqual(d_ok["text_anchors"], 1)

        bad_md = notes / "bad.md"
        leaked_path = "C:" + "\\Users\\" + "alice" + "\\secret.txt"
        bad_md.write_text(
            f"Bad link: https://www.google.com/url?q=https://example.com\nPath: {leaked_path}\nMissing date: [TEXT FTC-1 § 2]\n",
            encoding="utf-8",
        )
        rc_bad, d_bad = self._run_json(["check-anchors", "--path", str(notes)])
        self.assertEqual(rc_bad, 1)
        codes = {e["code"] for e in d_bad["errors"]}
        self.assertEqual(codes, {"REDIRECT_URL", "PRIVACY_OR_PATH_LEAK", "MALFORMED_TEXT_ANCHOR"})

        indexed = self.tmp / "indexed_topic"
        indexed.mkdir()
        (indexed / "01-知识-demo.md").write_text(
            "## KE-DM-01 First rule\n- **状态**：active\n",
            encoding="utf-8",
        )
        (indexed / "索引.md").write_text(
            "# Demo Index\n\n| Scene | Assertion |\n|---|---|\n| Start | KE-DM-01 |\n",
            encoding="utf-8",
        )
        rc_idx_ok, d_idx_ok = self._run_json([
            "check-anchors", "--path", str(indexed), "--check-index", str(indexed / "索引.md"),
        ])
        self.assertEqual(rc_idx_ok, 0, msg=f"Indexed pass failed: {d_idx_ok}")

        (indexed / "01-知识-demo.md").write_text(
            "## KE-DM-01 First rule\n- **状态**：active\n\n## KE-DM-02 Unindexed rule\n- **状态**：active\n",
            encoding="utf-8",
        )
        rc_idx_fail, d_idx_fail = self._run_json([
            "check-anchors", "--path", str(indexed), "--check-index", str(indexed / "索引.md"),
        ])
        self.assertEqual(rc_idx_fail, 1)
        self.assertEqual({e["code"] for e in d_idx_fail["errors"]}, {"UNINDEXED_ASSERTION"})


if __name__ == "__main__":
    unittest.main()

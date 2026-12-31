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
            {
                "guide",
                "doctor",
                "setup-repo",
                "triage-ledger",
                "inspect-dsh-memory",
                "verify-gates",
                "check-feedback",
                "check-skill",
                "check-anchors",
                "check-cards",
                "check-handoff",
                "hook-stop",
            },
        )

    def test_setup_repo_idempotent_and_commands(self) -> None:
        repo = self.tmp / "work_repo"
        repo.mkdir()
        (repo / "README.md").write_text("# 外贸测试仓\n\n跑 `node scripts/check-docs.mjs` 与 `python scripts/check-csv.py` 检查。\n", encoding="utf-8")
        (repo / "CLAUDE.md").write_text("# 协作规范\n", encoding="utf-8")
        (repo / ".gitignore").write_text(".agents/\nnode_modules/\n", encoding="utf-8")
        # Simulate npx skills add installing only into .claude/skills
        cl_skill = repo / ".claude" / "skills" / "video-knowledge-ingest"
        cl_skill.mkdir(parents=True)
        (cl_skill / "SKILL.md").write_text("---\nname: video-knowledge-ingest\ndescription: Test copied skill healing.\n---\n", encoding="utf-8")

        cmd_src = Path(__file__).resolve().parents[2] / "knowledge-kit-bootstrap" / "commands"

        rc_dry, d_dry = self._run_json([
            "setup-repo", "--root", str(repo), "--with-commands",
            "--commands-src", str(cmd_src), "--dry-run", "--skip-doctor",
        ])
        self.assertEqual(rc_dry, 0)
        self.assertEqual(d_dry["changes"]["language"], "zh")
        self.assertEqual(d_dry["changes"]["AGENTS.md"], "created")
        self.assertEqual(d_dry["changes"][".gitignore"], "upgraded")
        self.assertEqual(d_dry["changes"]["synced_from_claude"], ["video-knowledge-ingest"])
        self.assertFalse((repo / "AGENTS.md").exists())
        self.assertFalse((repo / ".agents" / "skills" / "video-knowledge-ingest" / "SKILL.md").exists())

        rc_1, d_1 = self._run_json([
            "setup-repo", "--root", str(repo), "--with-commands",
            "--commands-src", str(cmd_src), "--skip-doctor",
        ])
        self.assertEqual(rc_1, 0)
        agents_txt = (repo / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("## 视频与文档学习规则", agents_txt)
        self.assertIn("inspect-dsh-memory", (repo / "CLAUDE.md").read_text(encoding="utf-8"))
        gi_txt = (repo / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("!.agents/skills/", gi_txt)
        self.assertIn("skills-lock.json", gi_txt)
        self.assertIn("node_modules/", gi_txt)
        self.assertTrue((repo / ".agents" / "skills" / "video-knowledge-ingest" / "SKILL.md").is_file())
        self.assertIn("node scripts/check-docs.mjs", d_1["changes"]["native_checks_detected"])
        self.assertIn("*-workspace/", gi_txt)
        self.assertEqual(len(d_1["changes"]["commands"]["copied"]), 3)

        rc_2, d_2 = self._run_json([
            "setup-repo", "--root", str(repo), "--with-commands",
            "--commands-src", str(cmd_src), "--skip-doctor",
        ])
        self.assertEqual(rc_2, 0)
        self.assertEqual(d_2["changes"]["AGENTS.md"], "already_wired")
        self.assertEqual(d_2["changes"]["CLAUDE.md"], "already_wired")
        self.assertEqual(d_2["changes"][".gitignore"], "already_configured")
        self.assertEqual(len(d_2["changes"]["commands"]["already_current"]), 3)

    def test_setup_repo_numbered_headings_and_router_claude(self) -> None:
        repo = self.tmp / "router_repo"
        repo.mkdir()
        (repo / "AGENTS.md").write_text("# 协作规范\n\n## 1. 现有规则\n\n- 保持短句。\n", encoding="utf-8")
        (repo / "CLAUDE.md").write_text("# 入口\n\n先看 [AGENTS.md](AGENTS.md)。\n", encoding="utf-8")

        rc_1, d_1 = self._run_json(["setup-repo", "--root", str(repo), "--skip-doctor"])
        self.assertEqual(rc_1, 0)
        self.assertEqual(d_1["changes"]["AGENTS.md"], "updated")
        self.assertEqual(d_1["changes"]["CLAUDE.md"], "delegates_to_AGENTS.md")
        agents_txt = (repo / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("## 2. 视频与文档学习规则", agents_txt)
        self.assertNotIn("；", agents_txt)
        self.assertEqual((repo / "CLAUDE.md").read_text(encoding="utf-8"), "# 入口\n\n先看 [AGENTS.md](AGENTS.md)。\n")

        rc_2, d_2 = self._run_json(["setup-repo", "--root", str(repo), "--skip-doctor"])
        self.assertEqual(rc_2, 0)
        self.assertEqual(d_2["changes"]["AGENTS.md"], "already_wired")
        self.assertEqual(d_2["changes"]["CLAUDE.md"], "delegates_to_AGENTS.md")

    def test_setup_repo_upgrade_flag(self) -> None:
        repo = self.tmp / "upgrade_repo"
        repo.mkdir()
        (repo / "AGENTS.md").write_text(
            "# 协作规范\n\n## 1. 现有规则\n\n- 保持短句。\n\n## 2. 视频与文档学习规则\n\n- 旧版本规则。\n",
            encoding="utf-8",
        )
        cmd_dir = repo / ".claude" / "commands"
        cmd_dir.mkdir(parents=True)
        (cmd_dir / "learn-video.md").write_text("---\ndescription: outdated\n---\nold body\n", encoding="utf-8")
        ag_boot = repo / ".agents" / "skills" / "knowledge-kit-bootstrap"
        cl_boot = repo / ".claude" / "skills" / "knowledge-kit-bootstrap"
        ag_boot.mkdir(parents=True)
        cl_boot.mkdir(parents=True)
        (ag_boot / "SKILL.md").write_text("---\nname: knowledge-kit-bootstrap\ndescription: new bootstrap instructions for testing.\n---\nNew body.\n", encoding="utf-8")
        (cl_boot / "SKILL.md").write_text("---\nname: knowledge-kit-bootstrap\ndescription: old bootstrap instructions for testing.\n---\nOld body.\n", encoding="utf-8")
        cmd_src = Path(__file__).resolve().parents[2] / "knowledge-kit-bootstrap" / "commands"

        rc_no_upg, d_no_upg = self._run_json([
            "setup-repo", "--root", str(repo), "--with-commands", "--commands-src", str(cmd_src), "--skip-doctor",
        ])
        self.assertEqual(rc_no_upg, 0)
        self.assertEqual(d_no_upg["changes"]["AGENTS.md"], "already_wired")
        self.assertEqual(d_no_upg["changes"]["commands"]["skipped_customized"], ["learn-video.md"])
        self.assertNotIn("synced_to_claude", d_no_upg["changes"])

        rc_upg, d_upg = self._run_json([
            "setup-repo", "--root", str(repo), "--with-commands", "--commands-src", str(cmd_src), "--upgrade", "--skip-doctor",
        ])
        self.assertEqual(rc_upg, 0)
        self.assertEqual(d_upg["changes"]["AGENTS.md"], "upgraded")
        self.assertEqual(d_upg["changes"]["commands"]["upgraded"], ["learn-video.md"])
        self.assertEqual(d_upg["changes"]["synced_to_claude"], ["knowledge-kit-bootstrap"])
        self.assertEqual((cl_boot / "SKILL.md").read_text(encoding="utf-8"), (ag_boot / "SKILL.md").read_text(encoding="utf-8"))
        agents_txt = (repo / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("## 1. 现有规则", agents_txt)
        self.assertIn("## 2. 视频与文档学习规则", agents_txt)
        self.assertIn("inspect-dsh-memory", agents_txt)
        self.assertNotIn("旧版本规则", agents_txt)

        rc_again, d_again = self._run_json([
            "setup-repo", "--root", str(repo), "--with-commands", "--commands-src", str(cmd_src), "--upgrade", "--skip-doctor",
        ])
        self.assertEqual(rc_again, 0)
        self.assertEqual(d_again["changes"]["AGENTS.md"], "already_wired")
        self.assertNotIn("synced_to_claude", d_again["changes"])
        self.assertEqual(d_again["changes"]["commands"]["upgraded"], [])
        self.assertEqual(len(d_again["changes"]["commands"]["already_current"]), 3)

    def test_triage_ledger_lifecycle(self) -> None:
        repo = self.tmp / "ledger_repo"
        repo.mkdir()
        rc1, _ = self._run_json([
            "triage-ledger", "--root", str(repo), "--action", "record",
            "--source-id", "7711320421387518955", "--status", "skipped",
            "--title", "Daily vlog", "--reason", "unrelated", "--today", "2025-01-01",
        ])
        self.assertEqual(rc1, 0)
        rc2, _ = self._run_json([
            "triage-ledger", "--root", str(repo), "--action", "record",
            "--source-id", "BV1STumzxEfN", "--status", "rejected_rule",
            "--title", "Old rule", "--reason", "boss rejected", "--today", "2026-11-30",
        ])
        self.assertEqual(rc2, 0)

        rc_f, d_f = self._run_json([
            "triage-ledger", "--root", str(repo), "--action", "filter",
            "--ids", "https://www.douyin.com/video/7711320421387518955", "BV1STumzxEfN", "BV999NEW999",
        ])
        self.assertEqual(rc_f, 0)
        self.assertEqual(d_f["unseen"], ["BV999NEW999"])
        self.assertEqual(len(d_f["already_seen"]), 2)

        rc_l, d_l = self._run_json(["triage-ledger", "--root", str(repo), "--action", "list", "--status", "rejected_rule"])
        self.assertEqual(rc_l, 0)
        self.assertEqual(d_l["total"], 1)

        rc_p, d_p = self._run_json([
            "triage-ledger", "--root", str(repo), "--action", "prune",
            "--older-than-days", "365", "--today", "2026-11-30",
        ])
        self.assertEqual(rc_p, 0)
        self.assertEqual(d_p["pruned_count"], 1)
        self.assertEqual(d_p["remaining"], 1)

    def test_inspect_dsh_memory_filtering_and_budget(self) -> None:
        empty_repo = self.tmp / "no_dsh"
        empty_repo.mkdir()
        rc_none, d_none = self._run_json(["inspect-dsh-memory", "--root", str(empty_repo)])
        self.assertEqual(rc_none, 0)
        self.assertFalse(d_none["found"])

        dsh_repo = self.tmp / "with_dsh"
        (dsh_repo / ".dsh-project-memory").mkdir(parents=True)
        (dsh_repo / "workflow.md").write_text("# 德国合规\n遵循 UWG 第7条与事前明确同意规则。\n", encoding="utf-8")
        insights = {
            "version": 3,
            "items": [
                {"id": "1", "kind": "procedure", "draft": True, "hitCount": 9, "confidence": 0.9, "title": "Draft only", "steps": ["skip"]},
                {"id": "2", "kind": "lesson", "draft": False, "hitCount": 1, "confidence": 0.9, "title": "Low hit", "choice": "c", "reason": "r"},
                {"id": "3", "kind": "decision", "draft": False, "hitCount": 4, "confidence": 0.85, "title": "德国合规 事前明确同意", "choice": "先电话获许", "reason": "UWG 第7条禁冷邮件"},
                {"id": "4", "kind": "experience", "draft": False, "hitCount": 5, "confidence": 0.95, "title": "定制报价拆分策略", "problem": "长列表不回", "solution": "A" * 300, "updatedAt": "2026-11-30T00:00:00Z"},
            ],
        }
        (dsh_repo / ".dsh-project-memory" / "insights.json").write_text(json.dumps(insights, ensure_ascii=False), encoding="utf-8")

        rc, data = self._run_json(["inspect-dsh-memory", "--root", str(dsh_repo), "--max-chars", "100"])
        self.assertEqual(rc, 0)
        self.assertTrue(data["found"])
        self.assertEqual(data["matched_count"], 2)
        self.assertEqual([x["id"] for x in data["items"]], ["4", "3"])
        self.assertLessEqual(len(data["items"][0]["digest"]), 100)
        self.assertTrue(data["items"][0]["digest"].endswith("..."))
        self.assertEqual(data["items"][0]["repo_overlap_hint"], "candidate_for_promotion")
        self.assertEqual(data["items"][1]["repo_overlap_hint"], "likely_covered")

    def test_verify_gates_l1_and_l2(self) -> None:
        gates = {
            "domain": "sample-check",
            "required_patterns": [{"id": "G-1", "description": "cite ID", "pattern": r"KE-EX-\d+", "fix": "add ID"}],
            "forbidden_patterns": [{"id": "G-2", "description": "no spam", "pattern": "dear sir/madam", "fix": "remove"}],
            "conditional_gates": [{"id": "G-3", "description": "DE rule", "when_pattern": "Germany", "must_match_pattern": "UWG", "fix": "add UWG"}],
            "soft_warnings": [
                {"id": "G-4", "description": "prefer follow-up", "when_pattern": "outreach", "prefer_pattern": "follow-up", "tip": "mention follow-up"},
                {"id": "G-5", "description": "suggest evidence", "when_pattern": "Germany", "suggest_pattern": "evidence", "fix": "include evidence"},
            ],
            "semantic_checks": [{"id": "S-1", "severity": "hard", "rule": "No cold email via Impressum", "must_verify": "Explicit consent first", "failure_example": "Cites UWG yet cold emails"}],
        }
        gates_file = self.tmp / "gates.json"
        gates_file.write_text(json.dumps(gates), encoding="utf-8")
        draft = self.tmp / "draft.md"
        draft.write_text("Germany outreach plan using KE-EX-01 and UWG § 7.", encoding="utf-8")
        rubric = self.tmp / "rubric.md"

        rc_l1, d_l1 = self._run_json(["verify-gates", "--gates", str(gates_file), "--input", str(draft), "--emit-rubric", str(rubric)])
        self.assertEqual(rc_l1, 0)
        self.assertEqual(d_l1["l1_warnings"], 2)
        self.assertIn("G-4 (warn): mention follow-up", d_l1["remedies"])
        self.assertIn("G-5 (warn): include evidence", d_l1["remedies"])
        self.assertEqual(d_l1["semantic_state"], "L2_PENDING_ROOT_REVIEW")
        self.assertTrue(d_l1["root_dispatch_prompt"])
        self.assertTrue(rubric.is_file())
        self.assertIn("Root Agent Dispatch Prompt", rubric.read_text(encoding="utf-8"))

        bad_sw = self.tmp / "bad_sw_gates.json"
        bad_sw.write_text(json.dumps({"soft_warnings": [{"id": "G-BAD", "when_pattern": "x"}]}), encoding="utf-8")
        rc_sw_err, _ = self._run_json(["verify-gates", "--gates", str(bad_sw), "--input", str(draft)])
        self.assertEqual(rc_sw_err, 2)

        rc_req, d_req = self._run_json(["verify-gates", "--gates", str(gates_file), "--input", str(draft), "--require-semantic"])
        self.assertEqual(rc_req, 1)
        self.assertEqual(d_req["semantic_state"], "L2_PENDING_ROOT_REVIEW")

        rep_no_rev = self.tmp / "verdict_no_rev.json"
        rep_no_rev.write_text(json.dumps({"verdicts": [{"id": "S-1", "status": "pass"}]}), encoding="utf-8")
        rc_no_rev, d_no_rev = self._run_json(["verify-gates", "--gates", str(gates_file), "--input", str(draft), "--semantic-report", str(rep_no_rev), "--require-semantic"])
        self.assertEqual(rc_no_rev, 1)
        self.assertEqual(d_no_rev["semantic_state"], "self_review_rejected")

        rep_self = self.tmp / "verdict_self.json"
        rep_self.write_text(json.dumps({"reviewer": "self", "verdicts": [{"id": "S-1", "status": "pass"}]}), encoding="utf-8")
        rc_self, d_self = self._run_json(["verify-gates", "--gates", str(gates_file), "--input", str(draft), "--semantic-report", str(rep_self), "--require-semantic"])
        self.assertEqual(rc_self, 1)
        self.assertEqual(d_self["semantic_state"], "self_review_rejected")

        pending_draft = self.tmp / "pending_draft.md"
        pending_draft.write_text("Germany outreach KE-EX-01 UWG\nL2_PENDING_ROOT_REVIEW\n", encoding="utf-8")
        rc_pend, d_pend = self._run_json(["verify-gates", "--gates", str(gates_file), "--input", str(pending_draft)])
        self.assertEqual(rc_pend, 1)
        self.assertGreaterEqual(d_pend["l1_failures"], 1)

        rep_fail = self.tmp / "verdict_fail.json"
        rep_fail.write_text(json.dumps({"reviewer": "readonly-subagent", "verdicts": [{"id": "S-1", "status": "fail", "reason": "Cold email allowed incorrectly"}]}), encoding="utf-8")
        rc_fail, d_fail = self._run_json(["verify-gates", "--gates", str(gates_file), "--input", str(draft), "--semantic-report", str(rep_fail), "--require-semantic"])
        self.assertEqual(rc_fail, 1)
        self.assertEqual(d_fail["l2_failures"], 1)

        rep_pass = self.tmp / "verdict_pass.json"
        rep_pass.write_text(json.dumps({"reviewer": "readonly-subagent", "verdicts": [{"id": "S-1", "status": "pass", "reason": "Explicit consent required first"}]}), encoding="utf-8")
        rc_pass, d_pass = self._run_json(["verify-gates", "--gates", str(gates_file), "--input", str(draft), "--semantic-report", str(rep_pass), "--require-semantic"])
        self.assertEqual(rc_pass, 0)
        self.assertEqual(d_pass["semantic_state"], "passed")
        self.assertEqual(d_pass["reviewer"], "readonly-subagent")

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
            "---\nname: good-skill\ndescription: Valid test skill (Python >=3.12, agy -> dsh) for guardrail checking.\n---\n\nSee [guide](references/guide.md).\n",
            encoding="utf-8",
        )
        rc_good, d_good = self._run_json(["check-skill", "--path", str(good)])
        self.assertEqual(rc_good, 0)
        self.assertEqual(d_good["error_count"], 0)

        bad_meta = self.tmp / "bad-meta"
        bad_meta.mkdir()
        (bad_meta / "SKILL.md").write_text(
            f"---\nname: bad-meta\ndescription: Contains <tag> {'x' * 1020}\n"
            f"compatibility: {'c' * 505}\ncustom-extra: warnme\n---\nBody\n",
            encoding="utf-8",
        )
        rc_bm, d_bm = self._run_json(["check-skill", "--path", str(bad_meta)])
        self.assertEqual(rc_bm, 1)
        bm_errs = {e["code"] for e in d_bm["skills"][0]["errors"]}
        bm_warns = {w["code"] for w in d_bm["skills"][0]["warnings"]}
        self.assertEqual(bm_errs, {"SKILL_DESC_TOO_LONG", "SKILL_DESC_ANGLE_BRACKETS", "SKILL_COMPAT_TOO_LONG"})
        self.assertEqual(bm_warns, {"UNEXPECTED_FM_KEYS"})

    def test_check_anchors_arbitrary_and_indexed(self) -> None:
        notes = self.tmp / "notes"
        notes.mkdir()
        clean_md = notes / "workflow.md"
        clean_md.write_text(
            "Use `[抖音 123456 @ 00:01:15]` and `[TEXT UWG-7 § 7 Abs.2 @ 2026-11-29]`.\n"
            "Official source: https://www.gesetze-im-internet.de/uwg_2004/__7.html\n",
            encoding="utf-8",
        )
        rc_ok, d_ok = self._run_json(["check-anchors", "--path", str(notes), "--today", "2026-11-30"])
        self.assertEqual(rc_ok, 0)
        self.assertEqual(d_ok["video_anchors"], 1)
        self.assertEqual(d_ok["text_anchors"], 1)
        self.assertEqual(len(d_ok["warnings"]), 0)

        old_md = self.tmp / "aged"
        old_md.mkdir()
        (old_md / "old.md").write_text("Rule `[TEXT UWG-7 § 7 @ 2025-01-01]` is marked stale here.\n", encoding="utf-8")
        rc_age, d_age = self._run_json([
            "check-anchors", "--path", str(old_md), "--stale-days", "180", "--today", "2026-11-30", "--list-stale",
        ])
        self.assertEqual(rc_age, 0)
        self.assertEqual({w["code"] for w in d_age["warnings"]}, {"ANCHOR_AGE_REVIEW"})
        self.assertEqual(d_age["stale_mentions"], 1)
        self.assertEqual(len(d_age["stale_locations"]), 1)
        self.assertEqual(d_age["stale_locations"][0]["file"], "old.md")
        self.assertEqual(d_age["stale_locations"][0]["line"], 1)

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

    def test_check_anchors_skips_dependency_and_build_dirs(self) -> None:
        repo = self.tmp / "repo_with_deps"
        repo.mkdir()
        (repo / "README.md").write_text("# Clean Repo\n", encoding="utf-8")
        nm_dir = repo / "node_modules" / "pkg"
        nm_dir.mkdir(parents=True)
        leaked_posix = "/Users/" + "alice" + "/secret.txt"
        (nm_dir / "README.md").write_text(f"Leaked path: {leaked_posix}\n", encoding="utf-8")
        dist_dir = repo / "dist"
        dist_dir.mkdir()
        (dist_dir / "README.md").write_text(f"Leaked build path: {leaked_posix}\n", encoding="utf-8")

        rc, data = self._run_json(["check-anchors", "--path", str(repo)])
        self.assertEqual(rc, 0, msg=f"Unexpected failure: {data}")
        self.assertEqual(data["files_scanned"], 1)
        self.assertEqual(data["errors"], [])

    def test_check_anchors_local_images(self) -> None:
        topic = self.tmp / "img_topic"
        assets = topic / "源文档" / "assets" / "BV1demo"
        assets.mkdir(parents=True)
        good_img = assets / "01m00s-ok.jpg"
        good_img.write_bytes(b"\xff\xd8\xff" + b"0" * 1024)

        doc = topic / "源文档" / "BV1demo-demo.md"
        doc.write_text(
            "# Demo\n\n"
            "![ok](assets/BV1demo/01m00s-ok.jpg)\n\n"
            "Inline example `![ex](assets/<id>/missing.jpg)` should be ignored.\n\n"
            "```markdown\n"
            "![fenced](assets/nonexistent.jpg)\n"
            "```\n",
            encoding="utf-8",
        )
        rc_ok, d_ok = self._run_json(["check-anchors", "--path", str(topic)])
        self.assertEqual(rc_ok, 0, msg=f"Valid image failed: {d_ok}")
        self.assertEqual(d_ok["local_images"], 1)
        self.assertEqual(d_ok["errors"], [])
        self.assertEqual(d_ok["warnings"], [])

        broken_doc = topic / "源文档" / "broken.md"
        broken_doc.write_text("![missing](assets/BV1demo/nope.jpg)\n", encoding="utf-8")
        rc_brk, d_brk = self._run_json(["check-anchors", "--path", str(broken_doc)])
        self.assertEqual(rc_brk, 1)
        self.assertEqual({e["code"] for e in d_brk["errors"]}, {"BROKEN_IMAGE_LINK"})
        broken_doc.unlink()

        abs_doc = topic / "源文档" / "abs.md"
        abs_doc.write_text(
            "![fileurl](file:///tmp/demo.jpg)\n![posix](/tmp/demo.jpg)\n",
            encoding="utf-8",
        )
        rc_abs, d_abs = self._run_json(["check-anchors", "--path", str(abs_doc)])
        self.assertEqual(rc_abs, 1)
        self.assertEqual({e["code"] for e in d_abs["errors"]}, {"LOCAL_IMAGE_ABSOLUTE_PATH"})
        abs_doc.unlink()

        large_dir = self.tmp / "large_imgs"
        large_assets = large_dir / "assets"
        large_assets.mkdir(parents=True)
        for i in range(4):
            (large_assets / f"big_{i}.jpg").write_bytes(b"0" * 600_000)
        large_doc = large_dir / "heavy.md"
        large_doc.write_text(
            "\n".join(f"![b{i}](assets/big_{i}.jpg)" for i in range(4)) + "\n",
            encoding="utf-8",
        )
        rc_warn, d_warn = self._run_json(["check-anchors", "--path", str(large_doc)])
        self.assertEqual(rc_warn, 0)
        warn_codes = {w["code"] for w in d_warn["warnings"]}
        self.assertEqual(warn_codes, {"LARGE_IMAGE_ASSET", "DOC_IMAGE_BUDGET_WARN"})

    def test_v2a_local_asr_compat_probe(self) -> None:
        from unittest import mock

        fake_report = {
            "required_ok": True,
            "checks": [{"name": "faster_whisper", "ok": True}],
            "python": {"executable": "python-fake"},
        }
        with mock.patch.object(
            kg,
            "_run_cmd",
            return_value=(0, json.dumps({"ok": False, "av_version": "19.0.2", "supports_metadata_errors": False}), ""),
        ):
            res_bad = kg._check_v2a_local_asr_compat(fake_report)
        self.assertIsNotNone(res_bad)
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["av_version"], "19.0.2")

        with mock.patch.object(
            kg,
            "_run_cmd",
            return_value=(0, json.dumps({"ok": True, "av_version": "16.1.0", "supports_metadata_errors": True}), ""),
        ):
            res_ok = kg._check_v2a_local_asr_compat(fake_report)
        self.assertIsNotNone(res_ok)
        self.assertTrue(res_ok["ok"])

    def test_doctor_v2a_05x_fast_asr_and_fallback(self) -> None:
        from unittest import mock

        fake_home = self.tmp / "fake_home"
        douyin_profile = fake_home / ".video2agent" / "browser-profiles" / "douyin"
        douyin_profile.mkdir(parents=True)

        def fake_which(cmd: str) -> str | None:
            return f"/usr/bin/{cmd}" if cmd in ("uv", "video2agent") else None

        def run_with_report(report: dict):
            def _runner(argv: list[str]) -> tuple[int, str, str]:
                if argv[1:3] == ["--version"]:
                    return (0, "uv 0.6.0", "")
                if argv[1:3] == ["doctor", "--json"]:
                    return (0, json.dumps(report), "")
                return (1, "", "unexpected")

            with (
                mock.patch.object(kg.shutil, "which", side_effect=fake_which),
                mock.patch.object(kg, "_run_cmd", side_effect=_runner),
                mock.patch.object(kg.Path, "home", return_value=fake_home),
            ):
                return kg._collect_doctor_status()

        # Case 1: v0.5.x sensevoice active + ready + persistent Douyin profile
        ok1, payload1, _ = run_with_report({
            "required_ok": True,
            "checks": [
                {"name": "ffmpeg", "ok": True},
                {"name": "sensevoice", "ok": True},
                {"name": "asr_model_cached", "ok": True},
                {"name": "rapidocr", "ok": True},
                {"name": "browser", "ok": True},
                {"name": "bilibili_login", "ok": True},
            ],
            "python": {"executable": "/usr/bin/python3"},
        })
        self.assertTrue(ok1)
        self.assertIsNone(payload1["local_asr_compat"])
        self.assertEqual(payload1["remedies"], [])

        # Case 2: sensevoice missing + model uncached + no fallback
        ok2, payload2, _ = run_with_report({
            "required_ok": True,
            "checks": [
                {"name": "ffmpeg", "ok": True},
                {"name": "sensevoice", "ok": False},
                {"name": "asr_model_cached", "ok": False},
                {"name": "rapidocr", "ok": True},
                {"name": "browser", "ok": True},
                {"name": "bilibili_login", "ok": True},
            ],
            "python": {"executable": "/usr/bin/python3"},
        })
        self.assertTrue(ok2)
        self.assertTrue(any("video2agent[asr,fast-asr,ocr,browser]" in r for r in payload2["remedies"]))
        self.assertIn("video2agent models setup", payload2["remedies"])

        # Case 3: primary uncached but asr_model_fallback=True
        ok3, payload3, _ = run_with_report({
            "required_ok": True,
            "checks": [
                {"name": "ffmpeg", "ok": True},
                {"name": "sensevoice", "ok": True},
                {"name": "asr_model_cached", "ok": False},
                {"name": "asr_model_fallback", "ok": True},
                {"name": "rapidocr", "ok": True},
                {"name": "browser", "ok": True},
                {"name": "bilibili_login", "ok": True},
            ],
            "python": {"executable": "/usr/bin/python3"},
        })
        self.assertTrue(ok3)
        self.assertNotIn("video2agent models setup", payload3["remedies"])

    def test_pipeline_rules_include_action_list_and_source_docs(self) -> None:
        self.assertIn("已顺手落地 / 当下查漏补缺与探索小实验 / 已备好待触发 / 需人拍板", kg._PIPELINE_RULES_ZH)
        self.assertIn("check-handoff", kg._PIPELINE_RULES_ZH)
        self.assertIn("视频学习/", kg._PIPELINE_RULES_ZH)
        self.assertNotIn("；", kg._PIPELINE_RULES_ZH)
        self.assertIn("Gap Fixes & Low-Cost Experiments", kg._PIPELINE_RULES_EN)
        self.assertIn("check-handoff", kg._PIPELINE_RULES_EN)
        self.assertIn("视频学习/", kg._PIPELINE_RULES_EN)

    def test_check_anchors_ledger_coverage(self) -> None:
        repo = self.tmp / "cov_repo"
        study_dir = repo / "视频学习" / "douyin-demo"
        study_dir.mkdir(parents=True)
        ledger = repo / ".agents" / ".video-triage-ledger.json"
        ledger.parent.mkdir(parents=True)
        ledger.write_text(
            json.dumps({
                "version": 1,
                "entries": {
                    "douyin:7680496009134700395": {"status": "ingested", "title": "Custom Data"},
                    "douyin:7682325245856236521": {"status": "ingested", "title": "Price Match"},
                    "douyin:9999999999999999999": {"status": "skipped", "title": "Ad"},
                },
            }),
            encoding="utf-8",
        )
        (study_dir / "README.md").write_text("# Index\n", encoding="utf-8")
        (study_dir / "7680496009134700395-custom.md").write_text(
            "# Doc 1\nPoint `[7680496009134700395 @ 00:01:00]`.\n", encoding="utf-8"
        )

        rc_warn, d_warn = self._run_json(["check-anchors", "--path", str(study_dir), "--ledger", str(ledger)])
        self.assertEqual(rc_warn, 0)
        self.assertEqual(d_warn["coverage_stats"]["covered_count"], 1)
        self.assertEqual(d_warn["coverage_stats"]["missing_count"], 1)
        self.assertEqual({w["code"] for w in d_warn["warnings"]}, {"MISSING_SOURCE_DOC"})

        rc_strict, d_strict = self._run_json([
            "check-anchors", "--path", str(study_dir), "--ledger", str(ledger), "--strict-coverage",
        ])
        self.assertEqual(rc_strict, 1)
        self.assertEqual({e["code"] for e in d_strict["errors"]}, {"MISSING_SOURCE_DOC"})

        (study_dir / "7682325245856236521-price.md").write_text(
            "# Doc 2\nPoint `[7682325245856236521 @ 00:02:15]`.\n", encoding="utf-8"
        )
        rc_ok, d_ok = self._run_json([
            "check-anchors", "--path", str(study_dir), "--ledger", str(ledger), "--strict-coverage",
        ])
        self.assertEqual(rc_ok, 0)
        self.assertEqual(d_ok["coverage_stats"]["covered_count"], 2)
        self.assertEqual(d_ok["coverage_stats"]["missing_count"], 0)
        self.assertEqual(d_ok["warnings"], [])

    def test_check_anchors_zero_video_anchors_in_study_doc(self) -> None:
        repo = self.tmp / "zero_anchor_repo"
        study_dir = repo / "视频学习" / "douyin-demo"
        study_dir.mkdir(parents=True)
        ledger = repo / ".agents" / ".video-triage-ledger.json"
        ledger.parent.mkdir(parents=True)
        ledger.write_text(
            json.dumps({
                "version": 1,
                "entries": {
                    "douyin:7656769056829579366": {"status": "ingested", "title": "Quote"},
                    "douyin:7680496009134700395": {"status": "ingested", "title": "Custom"},
                    "text:handbook-2026": {"status": "ingested", "title": "Text Policy"},
                },
            }),
            encoding="utf-8",
        )
        (study_dir / "handbook-2026.md").write_text(
            "# Text Policy\nRule `[TEXT HB-1 § 1 @ 2026-11-01]`.\n", encoding="utf-8"
        )
        ok_doc = study_dir / "7680496009134700395-custom.md"
        ok_doc.write_text("# Custom\nKey `[7680496009134700395 @ 00:01:20]`.\n", encoding="utf-8")

        # Case 1: Study doc with 0 timestamps triggers ZERO_VIDEO_ANCHORS_IN_STUDY_DOC under --ledger
        empty_doc = study_dir / "7656769056829579366-quote.md"
        empty_doc.write_text("# Quote\nPlain summary with no timestamps.\n", encoding="utf-8")
        rc_zero, d_zero = self._run_json([
            "check-anchors", "--path", str(study_dir), "--ledger", str(ledger), "--strict-coverage",
        ])
        self.assertEqual(rc_zero, 0)
        self.assertEqual(len(d_zero["warnings"]), 1)
        self.assertEqual(d_zero["warnings"][0]["code"], "ZERO_VIDEO_ANCHORS_IN_STUDY_DOC")
        self.assertEqual(d_zero["warnings"][0]["location"], "7656769056829579366-quote.md")

        # Case 2: Backtick / paren non-bracket format warns on single-file check & --require-bracket-anchors
        bad_bt_doc = empty_doc
        bad_bt_doc.write_text("# Quote\nBad anchor （`7656769056829579366 @ 00:00:39`）.\n", encoding="utf-8")
        rc_single, d_single = self._run_json(["check-anchors", "--path", str(bad_bt_doc)])
        self.assertEqual(rc_single, 0)
        self.assertEqual([w["code"] for w in d_single["warnings"]], ["ZERO_VIDEO_ANCHORS_IN_STUDY_DOC"])
        self.assertIn("检测到非方括号时间戳", d_single["warnings"][0]["detail"])

        bad_bt_doc.write_text("# Quote\nBad paren (7656769056829579366 @ 00:00:39).\n", encoding="utf-8")
        rc_strict_b, d_strict_b = self._run_json([
            "check-anchors", "--path", str(study_dir), "--ledger", str(ledger), "--require-bracket-anchors",
        ])
        self.assertEqual(rc_strict_b, 0)
        self.assertEqual([w["code"] for w in d_strict_b["warnings"]], ["ZERO_VIDEO_ANCHORS_IN_STUDY_DOC"])
        self.assertIn("检测到非方括号时间戳", d_strict_b["warnings"][0]["detail"])

        # Case 3: Standard bracket format passes cleanly with 0 warnings
        bad_bt_doc.write_text("# Quote\nFixed `[7656769056829579366 @ 00:00:39]`.\n", encoding="utf-8")
        rc_clean, d_clean = self._run_json([
            "check-anchors", "--path", str(study_dir), "--ledger", str(ledger),
            "--strict-coverage", "--require-bracket-anchors",
        ])
        self.assertEqual(rc_clean, 0)
        self.assertEqual(d_clean["warnings"], [])

    def test_check_handoff_blocks_doc_only_and_passes_grounded(self) -> None:
        repo = self.tmp / "handoff_repo"
        (repo / "项目管理").mkdir(parents=True)
        (repo / "工作流").mkdir(parents=True)
        (repo / "工作流" / "04-跟进.md").write_text("# Follow-up\n", encoding="utf-8")
        review = repo / "项目管理" / "阶段复盘.md"
        review.write_text(
            "# Review\n\n"
            "### 早期记录\n"
            "旧内容。\n\n"
            "### 本轮坏交账\n"
            "- 已顺手落地：写入 10 篇 L2 与 README。\n"
            "- 已备好待触发：以后再说。\n"
            "- 需老板拍板：0 项。\n\n"
            "### 本轮好交账（2026-12-06）\n"
            "- **现状对标**：当前在途报价 `1` 单、蓄水池 `17/50`（见项目状态）。\n"
            "- **执行栈核查**：已核对 `prompts/`、`SKILL.md` 与校验脚本，已同步更新。\n"
            "- **已顺手落地**：补入 2 篇 L2 与 [工作流/04-跟进.md](../工作流/04-跟进.md)。\n"
            "- **当下查漏补缺与探索小实验**：1. 查 UK 公开批发 PDF 校价 3 份；2. 梳理 12 月沉默老名单跟进新由头。\n"
            "- **已备好待触发**：正式合同与订舱表等收定金后启用。\n"
            "- **需老板拍板**：0 项。\n",
            encoding="utf-8",
        )

        rc_bad, d_bad = self._run_json([
            "check-handoff", "--report", str(review), "--section", "本轮坏交账", "--repo-root", str(repo),
        ])
        self.assertEqual(rc_bad, 1)
        bad_codes = {e["code"] for e in d_bad["errors"]}
        self.assertEqual(
            bad_codes,
            {"MISSING_LIVE_STATUS_GROUNDING", "MISSING_EXECUTION_STACK_AUDIT", "MISSING_FOUR_BUCKETS"},
        )

        rc_doc_only, d_doc_only = self._run_json([
            "check-handoff",
            "--text",
            (
                "- **现状对标**：在途报价 `1` 单。\n"
                "- **执行栈核查**：已核对 `prompts/` 提示词 -> 无须改动。\n"
                "- **已顺手落地**：L2 已入库。\n"
                "- **当下查漏补缺与探索小实验**：无\n"
                "- **已备好待触发**：以后再说。\n"
                "- **需老板拍板**：0 项。\n"
            ),
        ])
        self.assertEqual(rc_doc_only, 1)
        self.assertEqual({e["code"] for e in d_doc_only["errors"]}, {"DOC_ONLY_HANDOFF"})

        rc_ok, d_ok = self._run_json([
            "check-handoff", "--report", str(review), "--section", "本轮好交账", "--repo-root", str(repo), "--strict",
        ])
        self.assertEqual(rc_ok, 0, msg=f"Expected grounded handoff pass, got: {d_ok}")
        self.assertEqual(d_ok["errors"], [])

        review_bad_link = repo / "项目管理" / "坏链接.md"
        review_bad_link.write_text(
            review.read_text(encoding="utf-8") + "\n- 漏文件：[缺失](../工作流/不存在.md)\n",
            encoding="utf-8",
        )
        rc_lnk, d_lnk = self._run_json([
            "check-handoff", "--report", str(review_bad_link), "--section", "本轮好交账", "--repo-root", str(repo), "--strict",
        ])
        self.assertEqual(rc_lnk, 1)
        self.assertEqual({e["code"] for e in d_lnk["errors"]}, {"UNVERIFIED_FILE_REF"})

    def test_check_handoff_no_active_gap_reason_and_template(self) -> None:
        rc_tpl, d_tpl = self._run_json(["check-handoff", "--emit-template", "zh"])
        self.assertEqual(rc_tpl, 0)
        self.assertIn("当下查漏补缺与探索小实验", d_tpl["template"])

        rc_lazy, d_lazy = self._run_json([
            "check-handoff",
            "--text",
            (
                "- **现状对标**：当前仅基建准备（0 队列）。\n"
                "- **执行栈核查**：已查 `scripts/` 无须改动。\n"
                "- **已顺手落地**：补齐 L2 文档。\n"
                "- **当下查漏补缺与探索小实验**：本轮无现阶段动作原因：纯知识归仓\n"
                "- **已备好待触发**：后续启用。\n"
                "- **需老板拍板**：0 项。\n"
            ),
        ])
        self.assertEqual(rc_lazy, 1)
        self.assertEqual({e["code"] for e in d_lazy["errors"]}, {"DOC_ONLY_HANDOFF"})

        rc_valid, d_valid = self._run_json([
            "check-handoff",
            "--text",
            (
                "- **现状对标**：项目尚处前期建站验证阶段，0 在途报价。\n"
                "- **执行栈核查**：已核对 `prompts/` 与 `SKILL.md` 无须改动。\n"
                "- **已顺手落地**：补齐退税流程 L2 文档。\n"
                "- **当下查漏补缺与探索小实验**：本轮无现阶段动作原因：全篇仅涉及一般纳税人退税实务，当前个体户阶段尚无出口报关业务，全部并入待触发预案。\n"
                "- **已备好待触发**：接单办进出口权时启用。\n"
                "- **需老板拍板**：0 项。\n"
            ),
        ])
        self.assertEqual(rc_valid, 0, msg=f"Expected grounded NO_ACTIVE_GAP_REASON pass, got: {d_valid}")

    def test_check_handoff_require_deep_enforces_dual_track_and_deliverable(self) -> None:
        repo = self.tmp / "deep_handoff_repo"
        (repo / "项目管理").mkdir(parents=True)
        (repo / "视频学习" / "抖音-样例").mkdir(parents=True)
        (repo / "外贸SOHO" / "研究").mkdir(parents=True)
        (repo / "视频学习" / "抖音-样例" / "v1.md").write_text("# L2\n", encoding="utf-8")
        (repo / "外贸SOHO" / "研究" / "实证报告.md").write_text("# Report\n", encoding="utf-8")

        shallow_review = repo / "项目管理" / "浅层交账.md"
        shallow_review.write_text(
            "### 浅层复盘\n"
            "- **现状对标**：当前在途报价 `1` 单、蓄水池 `20/50`。\n"
            "- **执行栈核查**：已核对 `prompts/`、`SKILL.md` -> 已同步。\n"
            "- **已顺手落地**：仅写 L2 [v1.md](../视频学习/抖音-样例/v1.md)。\n"
            "- **当下查漏补缺与探索小实验**：继续按现役流程发信，后续再看。\n"
            "- **已备好待触发**：接单后启用。\n"
            "- **需老板拍板**：0 项。\n",
            encoding="utf-8",
        )
        rc_fail, d_fail = self._run_json([
            "check-handoff", "--report", str(shallow_review), "--section", "浅层复盘",
            "--repo-root", str(repo), "--strict", "--require-deep",
        ])
        self.assertEqual(rc_fail, 1)
        fail_codes = {e["code"] for e in d_fail["errors"]}
        self.assertEqual(
            fail_codes,
            {
                "MISSING_DUAL_TRACK_COVERAGE",
                "MISSING_SWARM_OR_MULTIDOMAIN_SIGNAL",
                "MISSING_VERIFIABLE_DELIVERABLE",
            },
        )

        deep_review = repo / "项目管理" / "深度交账.md"
        deep_review.write_text(
            "### 深度复盘\n"
            "- **现状对标**：当前 6 条现役赛道在途、蓄水池 `20/50`。\n"
            "- **执行栈核查**：已核对 `prompts/`、`SKILL.md` 与校验脚本 -> 已同步。\n"
            "- **已顺手落地**：完成 L2 [v1.md](../视频学习/抖音-样例/v1.md) 与 [实证报告.md](../外贸SOHO/研究/实证报告.md)。\n"
            "- **当下查漏补缺与探索小实验**：\n"
            "  - **主营提效轨**：经 `agent-scheduler` 派发 `dsh` Swarm 产出 6 赛道样品单与代码审计。\n"
            "  - **全域探索与行动轨**：按 5 大类触发矩阵跑完外部并行 Swarm + 异模型红队盲审，产出 [实证报告.md](../外贸SOHO/研究/实证报告.md)。\n"
            "- **已备好待触发**：收定金后启用合同与退税模块。\n"
            "- **需老板拍板**：0 项。\n",
            encoding="utf-8",
        )
        rc_pass, d_pass = self._run_json([
            "check-handoff", "--report", str(deep_review), "--section", "深度复盘",
            "--repo-root", str(repo), "--strict", "--require-deep",
        ])
        self.assertEqual(rc_pass, 0, msg=f"Expected --require-deep pass, got: {d_pass}")
        self.assertEqual(d_pass["errors"], [])

        rc_tpl, d_tpl = self._run_json(["check-handoff", "--emit-template", "zh"])
        self.assertEqual(rc_tpl, 0)
        self.assertIn("主营提效轨", d_tpl["template"])
        self.assertIn("全域探索与行动轨", d_tpl["template"])

    def test_check_handoff_v030_anti_bypass_housekeeping_batch_and_swarm_dir(self) -> None:
        repo = self.tmp / "anti_bypass_repo"
        (repo / "项目管理").mkdir(parents=True)
        (repo / "视频学习" / "抖音-样例").mkdir(parents=True)
        (repo / "外贸SOHO" / "研究").mkdir(parents=True)
        (repo / "项目管理" / "项目状态.md").write_text("# Status\n", encoding="utf-8")
        (repo / "项目管理" / "任务看板.csv").write_text("ID,任务\n1,test\n", encoding="utf-8")
        for i in (1, 2, 3):
            (repo / "视频学习" / "抖音-样例" / f"v{i}.md").write_text(f"# L2 {i}\n", encoding="utf-8")
        (repo / "外贸SOHO" / "研究" / "新赛道实证.md").write_text("# Real Deliverable\n", encoding="utf-8")

        # Case 1: Only linking housekeeping files (项目状态.md / 任务看板.csv) + batch 3 L2s + 单域说明 fails both
        bypass_review = repo / "项目管理" / "绕过复盘.md"
        bypass_review.write_text(
            "### 2026-12-24 绕过样本\n"
            "- **现状对标**：参照 [项目状态](项目状态.md) 与 [任务看板](任务看板.csv)，0 首单。\n"
            "- **执行栈核查**：扫了 5 大类（单域说明：当前冻结期未触发 Swarm），已核对 `prompts/` 与 `SKILL.md`。\n"
            "- **已顺手落地**：完成 [v1](../视频学习/抖音-样例/v1.md)、[v2](../视频学习/抖音-样例/v2.md)、[v3](../视频学习/抖音-样例/v3.md)。\n"
            "- **当下查漏补缺与探索小实验**：\n"
            "  - **主营提效轨**：继续跟进现役客户。\n"
            "  - **全域探索与行动轨**：0 首单且冻结期只修不建，暂留待触发。\n"
            "- **已备好待触发**：接单后再看。\n"
            "- **需老板拍板**：0 项。\n",
            encoding="utf-8",
        )
        rc_b, d_b = self._run_json([
            "check-handoff", "--report", str(bypass_review), "--section", "绕过样本",
            "--repo-root", str(repo), "--strict", "--require-deep",
        ])
        self.assertEqual(rc_b, 1)
        codes = {e["code"] for e in d_b["errors"]}
        self.assertIn("BATCH_SWARM_REQUIRED", codes)
        self.assertIn("MISSING_VERIFIABLE_DELIVERABLE", codes)

        # Case 2: --swarm-dir catches failed/empty Swarm dir and passes real verified Swarm dir
        bad_swarm = self.tmp / "bad_swarm"
        bad_swarm.mkdir()
        (bad_swarm / "swarm-summary.json").write_text(json.dumps({"ok": False}), encoding="utf-8")
        rc_sw_bad, d_sw_bad = self._run_json([
            "check-handoff", "--report", str(bypass_review), "--section", "绕过样本",
            "--repo-root", str(repo), "--strict", "--require-deep", "--swarm-dir", str(bad_swarm),
        ])
        self.assertEqual(rc_sw_bad, 1)
        self.assertIn("INVALID_SWARM_EVIDENCE", {e["code"] for e in d_sw_bad["errors"]})

        good_swarm = self.tmp / "good_swarm"
        good_swarm.mkdir()
        (good_swarm / "swarm-summary.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
        (good_swarm / "00-redteam-audit.md").write_text("# Redteam\n" + ("PASS audit detail.\n" * 40), encoding="utf-8")
        (good_swarm / "01-deliverable.md").write_text("# Deliverable\n" + ("Empirical data row.\n" * 80), encoding="utf-8")
        real_review = repo / "项目管理" / "实证复盘.md"
        real_review.write_text(
            "### 2026-12-24 实证收口\n"
            "- **现状对标**：参照 [项目状态](项目状态.md)，现役 6 赛道推进中。\n"
            "- **执行栈核查**：已核对 `prompts/`、`SKILL.md` 并经 `agent-scheduler` 跑完 5 大类外部 Swarm 与异模型红队盲审。\n"
            "- **已顺手落地**：完成 [v1](../视频学习/抖音-样例/v1.md)、[v2](../视频学习/抖音-样例/v2.md)、[v3](../视频学习/抖音-样例/v3.md) 与 [新赛道实证](../外贸SOHO/研究/新赛道实证.md)。\n"
            "- **当下查漏补缺与探索小实验**：\n"
            "  - **主营提效轨**：完成只读代码审计与脱敏菜单落地。\n"
            "  - **全域探索与行动轨**：经外部并行 Swarm + 异模型红队产出 [新赛道实证](../外贸SOHO/研究/新赛道实证.md)。\n"
            "- **已备好待触发**：收定金后启用。\n"
            "- **需老板拍板**：0 项。\n",
            encoding="utf-8",
        )
        rc_sw_ok, d_sw_ok = self._run_json([
            "check-handoff", "--report", str(real_review), "--section", "实证收口",
            "--repo-root", str(repo), "--strict", "--require-deep", "--require-swarm", "--swarm-dir", str(good_swarm),
        ])
        self.assertEqual(rc_sw_ok, 0, msg=f"Expected verified swarm handoff pass, got: {d_sw_ok}")
        self.assertIn("外贸SOHO/研究/新赛道实证.md", d_sw_ok["verified_deliverables"])
        self.assertNotIn("项目管理/项目状态.md", d_sw_ok["verified_deliverables"])

    def test_hook_stop_loop_safe_and_dual_host(self) -> None:
        from unittest import mock

        repo = self.tmp / "hook_repo"
        (repo / "视频学习").mkdir(parents=True)

        def run_hook(payload: dict, git_stdout: str = "") -> dict:
            buf = io.StringIO()
            stdin_mock = io.StringIO(json.dumps(payload, ensure_ascii=False))
            with mock.patch("sys.stdin", stdin_mock), mock.patch.object(
                kg, "_run_cmd", return_value=(0, git_stdout, "")
            ), contextlib.redirect_stdout(buf):
                rc = kg.main(["hook-stop"])
            self.assertEqual(rc, 0)
            return json.loads(buf.getvalue())

        # Loop guard: continuationActive / stop_hook_active returns empty {}
        self.assertEqual(run_hook({"cwd": str(repo), "continuationActive": True}, " M 视频学习/a.md"), {})
        self.assertEqual(run_hook({"cwd": str(repo), "stop_hook_active": True}, " M 视频学习/a.md"), {})

        # Clean git or unrelated changes return empty {}
        self.assertEqual(run_hook({"cwd": str(repo), "hookEventName": "Stop"}, ""), {})
        self.assertEqual(run_hook({"cwd": str(repo), "hookEventName": "Stop"}, " M README.md"), {})

        # Dirty learning artifact without check-handoff triggers Antigravity continue & Claude Code block
        agy_out = run_hook({"cwd": str(repo), "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"}, "?? 视频学习/demo.md")
        self.assertEqual(agy_out["decision"], "continue")
        self.assertIn("check-handoff", agy_out["reason"])

        cc_out = run_hook({"cwd": str(repo), "hook_event_name": "Stop"}, " M .agents/.video-triage-ledger.json")
        self.assertEqual(cc_out["decision"], "block")
        self.assertIn("check-handoff", cc_out["reason"])

        # Conversation-text bypass (L3010) is REMOVED: transcript mentioning check-handoff or swarm MUST NOT unlock Stop
        transcript = self.tmp / "transcript.jsonl"
        transcript.write_text(
            '{"role":"user","text":"finish learning batch 1"}\n'
            '{"role":"assistant","tool":"knowledge-guard check-handoff --report x.md"}\n',
            encoding="utf-8",
        )
        blocked_text_bypass = run_hook(
            {
                "cwd": str(repo),
                "hookEventName": "Stop",
                "terminationReason": "NO_TOOL_CALL",
                "lastUserInput": "finish learning batch 1",
                "transcriptPath": str(transcript),
            },
            "?? 视频学习/demo.md",
        )
        self.assertEqual(blocked_text_bypass["decision"], "continue")

        # Non-NO_TOOL_CALL terminationReason (e.g. USER_CANCELLED) cleanly escapes Stop without looping
        self.assertEqual(
            run_hook(
                {"cwd": str(repo), "hookEventName": "Stop", "terminationReason": "USER_CANCELLED"},
                "?? 视频学习/demo.md",
            ),
            {},
        )

        # Failed check-handoff or >=2 L2 files without verified receipt still blocks stop
        fail_transcript = self.tmp / "fail_transcript.jsonl"
        fail_transcript.write_text(
            '{"role":"user","text":"finish batch 2"}\n'
            '{"role":"assistant","tool":"knowledge-guard check-handoff --report x.md","output":"{\\"ok\\": false}"}\n',
            encoding="utf-8",
        )
        still_blocked = run_hook(
            {
                "cwd": str(repo),
                "hookEventName": "Stop",
                "terminationReason": "NO_TOOL_CALL",
                "lastUserInput": "finish batch 2",
                "transcriptPath": str(fail_transcript),
            },
            "?? 视频学习/a.md\n?? 视频学习/b.md",
        )
        self.assertEqual(still_blocked["decision"], "continue")

        # Transcript mentioning agent-scheduler once add alone MUST NOT bypass Stop either
        swarm_transcript = self.tmp / "swarm_transcript.jsonl"
        swarm_transcript.write_text(
            '{"role":"user","text":"finish batch 2"}\n'
            '{"role":"assistant","tool":"agent-scheduler once add --repo demo --id sw1 --run-now --json","output":"{\\"ok\\": true, \\"status\\": \\"dispatched_via_tick\\"}"}\n',
            encoding="utf-8",
        )
        swarm_blocked = run_hook(
            {
                "cwd": str(repo),
                "hookEventName": "Stop",
                "terminationReason": "NO_TOOL_CALL",
                "lastUserInput": "finish batch 2",
                "transcriptPath": str(swarm_transcript),
            },
            "?? 视频学习/a.md\n?? 视频学习/b.md",
        )
        self.assertEqual(swarm_blocked["decision"], "continue")

    def test_hook_stop_session_scope_and_workspace_receipt(self) -> None:
        from unittest import mock

        repo = self.tmp / "hook_scoped_repo"
        (repo / "视频学习" / "抖音-样例").mkdir(parents=True)
        (repo / ".agents").mkdir(parents=True)
        l2_a = repo / "视频学习" / "抖音-样例" / "v1.md"
        l2_b = repo / "视频学习" / "抖音-样例" / "v2.md"
        l2_a.write_text("# v1\n", encoding="utf-8")
        l2_b.write_text("# v2\n", encoding="utf-8")

        def run_hook(payload: dict, git_stdout: str) -> dict:
            buf = io.StringIO()
            stdin_mock = io.StringIO(json.dumps(payload, ensure_ascii=False))
            with mock.patch("sys.stdin", stdin_mock), mock.patch.object(
                kg, "_run_cmd", return_value=(0, git_stdout, "")
            ), contextlib.redirect_stdout(buf):
                rc = kg.main(["hook-stop"])
            self.assertEqual(rc, 0)
            return json.loads(buf.getvalue())

        dirty_two = "?? 视频学习/抖音-样例/v1.md\n?? 视频学习/抖音-样例/v2.md\n"

        # 1. Antigravity read-only / unrelated session must NOT be blocked by peer dirty learning files
        agy_ro = self.tmp / "agy_ro.jsonl"
        agy_ro.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "check quota"}) + "\n"
            + json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "git status --short"}},
                    {"name": "edit_file", "args": {"Path": "c:/repo/scripts/other.py", "Replacement": "视频学习/"}},
                ],
            }) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(
            run_hook({"cwd": str(repo), "hookEventName": "Stop", "transcriptPath": str(agy_ro)}, dirty_two),
            {},
        )

        # 2. Claude Code read-only session must NOT be blocked either
        cc_ro = self.tmp / "cc_ro.jsonl"
        cc_ro.write_text(
            json.dumps({
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "视频学习/README.md"}}],
                },
            }) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(
            run_hook({"cwd": str(repo), "hook_event_name": "Stop", "transcript_path": str(cc_ro)}, dirty_two),
            {},
        )

        # 3. Antigravity session that actually wrote 视频学习/v1.md IS blocked until verified
        agy_wr = self.tmp / "agy_wr.jsonl"
        agy_wr.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "learn video"}) + "\n"
            + json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": str(l2_a), "Content": "# v1"}},
                ],
            }) + "\n",
            encoding="utf-8",
        )
        blocked = run_hook({"cwd": str(repo), "hookEventName": "Stop", "transcriptPath": str(agy_wr)}, dirty_two)
        self.assertEqual(blocked["decision"], "continue")

        # 4. Workspace receipt written with require_deep=False does NOT unlock >=2 L2 docs
        with mock.patch.object(kg, "_run_cmd", return_value=(0, dirty_two, "")):
            kg._write_handoff_receipt(repo, require_deep=False)
        still_blocked = run_hook({"cwd": str(repo), "hookEventName": "Stop", "transcriptPath": str(agy_wr)}, dirty_two)
        self.assertEqual(still_blocked["decision"], "continue")

        # 5. Workspace receipt written with require_deep=True uses schema_version=2 topics[slot] and unlocks turns
        with mock.patch.object(kg, "_run_cmd", return_value=(0, dirty_two, "")):
            kg._write_handoff_receipt(repo, require_deep=True, topic_key="topic-a")
            kg._write_handoff_receipt(repo, require_deep=True, topic_key="topic-b")
        hv_data = json.loads((repo / ".agents" / ".handoff-verified.json").read_text(encoding="utf-8"))
        self.assertEqual(hv_data["schema_version"], 2)
        self.assertIn("topic-a", hv_data["topics"])
        self.assertIn("topic-b", hv_data["topics"])
        unlocked = run_hook({"cwd": str(repo), "hookEventName": "Stop", "transcriptPath": str(agy_wr)}, dirty_two)
        self.assertEqual(unlocked, {})

        # 5b. Corrupt .handoff-verified.json triggers fail-closed CORRUPT_DERIVED_PROJECTION
        (repo / ".agents" / ".handoff-verified.json").write_text("{corrupt_json", encoding="utf-8")
        corrupt_block = run_hook({"cwd": str(repo), "hookEventName": "Stop", "transcriptPath": str(agy_wr)}, dirty_two)
        self.assertEqual(corrupt_block["decision"], "continue")
        self.assertIn("CORRUPT_DERIVED_PROJECTION", corrupt_block["reason"])
        with mock.patch.object(kg, "_run_cmd", return_value=(0, dirty_two, "")):
            kg._write_handoff_receipt(repo, require_deep=True, topic_key="topic-a")

        # 6. Further editing v1.md invalidates the fingerprint receipt and re-arms the hook
        l2_a.write_text("# v1 updated\n", encoding="utf-8")
        rearmed = run_hook({"cwd": str(repo), "hookEventName": "Stop", "transcriptPath": str(agy_wr)}, dirty_two)
        self.assertEqual(rearmed["decision"], "continue")

    def test_setup_repo_with_hooks(self) -> None:
        repo = self.tmp / "hooks_repo"
        (repo / ".agents").mkdir(parents=True)
        hooks_file = repo / ".agents" / "hooks.json"
        hooks_file.write_text(
            json.dumps({"existing-linter": {"PostToolUse": [{"matcher": "edit_file", "hooks": [{"command": "lint"}]}]}}),
            encoding="utf-8",
        )
        rc, d = self._run_json(["setup-repo", "--root", str(repo), "--with-hooks", "--skip-doctor"])
        self.assertEqual(rc, 0)
        self.assertEqual(d["changes"]["hooks"], "added")
        saved = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertIn("existing-linter", saved)
        self.assertIn("knowledge-handoff-guard", saved)
        self.assertEqual(saved["knowledge-handoff-guard"]["Stop"][0]["command"], "knowledge-guard hook-stop")

        rc2, d2 = self._run_json(["setup-repo", "--root", str(repo), "--with-hooks", "--skip-doctor"])
        self.assertEqual(rc2, 0)
        self.assertEqual(d2["changes"]["hooks"], "already_configured")

    def test_check_skill_repo_tracking(self) -> None:
        repo = self.tmp / "skill_track_repo"
        skills_dir = repo / ".agents" / "skills"
        for name in ("video-knowledge-ingest", "skill-creator", "custom-ops", "brand-site"):
            d = skills_dir / name
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: Valid skill description for tracking test.\n---\nBody\n",
                encoding="utf-8",
            )
        (repo / ".gitignore").write_text(
            ".agents/*\n!.agents/skills/\n.agents/skills/*\n!.agents/skills/brand-site/\n",
            encoding="utf-8",
        )
        (repo / "skills-lock.json").write_text(json.dumps({"skills": {"extra-lock-skill": {}}}), encoding="utf-8")

        rc_w, d_w = self._run_json(["check-skill", "--path", str(skills_dir), "--repo-root", str(repo)])
        self.assertEqual(rc_w, 0)
        self.assertEqual(d_w["tracking"]["untracked_project_skills"], ["custom-ops"])
        self.assertEqual({w["code"] for w in d_w["tracking_warnings"]}, {"UNTRACKED_PROJECT_SKILL"})

        # Verify skill-creator is healed from .claude/skills to .agents/skills by setup-repo
        sc_claude = repo / ".claude" / "skills" / "skill-creator"
        sc_claude.mkdir(parents=True)
        (sc_claude / "SKILL.md").write_text("---\nname: skill-creator\ndescription: Valid skill-creator heal test.\n---\n", encoding="utf-8")
        sc_agents = skills_dir / "skill-creator"
        shutil.rmtree(sc_agents)
        rc_heal, d_heal = self._run_json(["setup-repo", "--root", str(repo), "--skip-doctor"])
        self.assertEqual(rc_heal, 0)
        self.assertIn("skill-creator", d_heal["changes"].get("synced_from_claude", []))
        self.assertTrue((sc_agents / "SKILL.md").is_file())

        rc_s, d_s = self._run_json([
            "check-skill", "--path", str(skills_dir), "--repo-root", str(repo), "--strict-tracking",
        ])
        self.assertEqual(rc_s, 1)
        self.assertEqual({e["code"] for e in d_s["tracking_errors"]}, {"UNTRACKED_PROJECT_SKILL"})

        (repo / ".gitignore").write_text(
            ".agents/*\n!.agents/skills/\n.agents/skills/*\n"
            "!.agents/skills/brand-site/\n!.agents/skills/custom-ops/\n",
            encoding="utf-8",
        )
        rc_ok, d_ok = self._run_json([
            "check-skill", "--path", str(skills_dir), "--repo-root", str(repo), "--strict-tracking",
        ])
        self.assertEqual(rc_ok, 0)
        self.assertEqual(d_ok["tracking"]["untracked_project_skills"], [])

        (repo / ".gitignore").write_text(
            ".agents/*\n!.agents/skills/\n.agents/skills/*\n!.agents/skills/ghost-skill/\n",
            encoding="utf-8",
        )
        rc_miss, d_miss = self._run_json(["check-skill", "--path", str(skills_dir), "--repo-root", str(repo)])
        self.assertEqual(rc_miss, 1)
        self.assertIn("ALLOWLISTED_SKILL_MISSING", {e["code"] for e in d_miss["tracking_errors"]})

    def test_default_commands_src_and_version(self) -> None:
        from unittest import mock

        self.assertTrue(isinstance(kg.__version__, str) and "." in kg.__version__)
        repo_cmds = Path(__file__).resolve().parents[2] / "knowledge-kit-bootstrap" / "commands"
        self.assertEqual(kg._default_commands_src(), repo_cmds)

        fake_pkg = self.tmp / "site-packages"
        bundled = fake_pkg / "knowledge_guard_data" / "commands"
        bundled.mkdir(parents=True)
        (bundled / "knowledge-setup.md").write_text("# setup\n", encoding="utf-8")
        with mock.patch.object(kg, "__file__", str(fake_pkg / "knowledge_guard.py")):
            self.assertEqual(kg._default_commands_src(), bundled)

        parser = kg.build_parser()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as ctx:
            parser.parse_args(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn(kg.__version__, buf.getvalue())

    def test_triage_ledger_deferred_and_reviewed_no_delta(self) -> None:
        repo = self.tmp / "ledger_v2_repo"
        repo.mkdir()
        rc1, _ = self._run_json([
            "triage-ledger", "--root", str(repo), "--action", "record",
            "--source-id", "7673160345192457637", "--status", "deferred",
            "--topic", "soho-entity", "--title", "8000本金做外贸", "--reason", "暂缓：后续与天天/文静横向对比",
            "--today", "2026-12-09",
        ])
        self.assertEqual(rc1, 0)
        rc2, _ = self._run_json([
            "triage-ledger", "--root", str(repo), "--action", "record",
            "--source-id", "7660900258867651173", "--status", "reviewed_no_delta",
            "--topic", "selection", "--title", "第3期选品", "--reason", "已快读转写，无新视角",
            "--today", "2026-12-09",
        ])
        self.assertEqual(rc2, 0)

        # Default filter keeps deferred out of unseen but exposes deferred_ids
        rc_f1, d_f1 = self._run_json([
            "triage-ledger", "--root", str(repo), "--action", "filter",
            "--ids", "7673160345192457637", "7660900258867651173", "7999999999999999999",
        ])
        self.assertEqual(rc_f1, 0)
        self.assertEqual(d_f1["unseen"], ["7999999999999999999"])
        self.assertEqual(d_f1["deferred_ids"], ["7673160345192457637"])

        # --include-deferred surfaces deferred entries back into unseen
        rc_f2, d_f2 = self._run_json([
            "triage-ledger", "--root", str(repo), "--action", "filter", "--include-deferred",
            "--ids", "7673160345192457637", "7660900258867651173",
        ])
        self.assertEqual(rc_f2, 0)
        self.assertEqual(d_f2["unseen"], ["7673160345192457637"])

        # list supports --topic and --query
        rc_l, d_l = self._run_json([
            "triage-ledger", "--root", str(repo), "--action", "list",
            "--status", "deferred", "--topic", "soho", "--query", "8000",
        ])
        self.assertEqual(rc_l, 0)
        self.assertEqual(d_l["total"], 1)
        self.assertEqual(d_l["items"][0]["topic"], "soho-entity")

        # strict-coverage does NOT force reviewed_no_delta or deferred to have L2 files
        study_dir = repo / "视频学习"
        study_dir.mkdir()
        (study_dir / "README.md").write_text("# 索引\n", encoding="utf-8")
        rc_an, d_an = self._run_json([
            "check-anchors", "--path", str(study_dir),
            "--ledger", str(repo / ".agents" / ".video-triage-ledger.json"),
            "--strict-coverage",
        ])
        self.assertEqual(rc_an, 0)
        self.assertEqual(len(d_an["errors"]), 0)

    def test_check_skill_quality_bloat_orphan_and_wiring(self) -> None:
        repo = self.tmp / "skill_quality_repo"
        skills_dir = repo / ".agents" / "skills"
        bloat_dir = skills_dir / "bloated-ops"
        (bloat_dir / "references").mkdir(parents=True)
        (bloat_dir / "references" / "used.md").write_text("# Used\n", encoding="utf-8")
        (bloat_dir / "references" / "orphan.md").write_text("# Orphan\n", encoding="utf-8")
        long_line = "Rule detail " * 120  # >1200 chars
        filler = ("Short line filler for byte bloat.\n" * 700)
        (bloat_dir / "SKILL.md").write_text(
            "---\nname: bloated-ops\ndescription: Handles quoting and order execution across markets.\n---\n\n"
            f"See [used](references/used.md).\n{long_line}\n{filler}",
            encoding="utf-8",
        )
        # Note: Keep lines <= 300 so we isolate byte bloat + wall line + orphan ref
        short_filler = "\n".join(f"- item {i}: " + ("a" * 240) for i in range(110))
        (bloat_dir / "SKILL.md").write_text(
            "---\nname: bloated-ops\ndescription: Handles quoting and order execution across markets.\n---\n\n"
            f"See [used](references/used.md).\n{long_line}\n{short_filler}\n",
            encoding="utf-8",
        )
        (repo / ".gitignore").write_text(
            ".agents/*\n!.agents/skills/\n.agents/skills/*\n!.agents/skills/bloated-ops/\n",
            encoding="utf-8",
        )
        (repo / "AGENTS.md").write_text("# Repo Guide\nNo skill routed here yet.\n", encoding="utf-8")

        # Default mode warns on bloat, wall line, orphan reference, and unwired skill
        rc_w, d_w = self._run_json(["check-skill", "--path", str(skills_dir), "--repo-root", str(repo)])
        self.assertEqual(rc_w, 0)
        skill_warns = {w["code"] for w in d_w["skills"][0]["warnings"]}
        self.assertIn("SKILL_BYTE_BLOAT_HIGH", skill_warns)
        self.assertIn("WALL_OF_TEXT_LINE", skill_warns)
        self.assertIn("ORPHAN_REFERENCE", skill_warns)
        self.assertEqual({w["code"] for w in d_w["wiring_warnings"]}, {"UNWIRED_PROJECT_SKILL"})

        # Strict quality + strict wiring turn them into hard errors
        rc_s, d_s = self._run_json([
            "check-skill", "--path", str(skills_dir), "--repo-root", str(repo),
            "--strict-quality", "--strict-wiring",
        ])
        self.assertEqual(rc_s, 1)
        skill_errs = {e["code"] for e in d_s["skills"][0]["errors"]}
        skill_swarns = {w["code"] for w in d_s["skills"][0]["warnings"]}
        self.assertTrue({"SKILL_BYTE_BLOAT_HIGH", "WALL_OF_TEXT_LINE", "ORPHAN_REFERENCE"}.issubset(skill_errs))
        self.assertIn("MISSING_NEGATIVE_BOUNDARY", skill_swarns)
        self.assertEqual({e["code"] for e in d_s["wiring_errors"]}, {"UNWIRED_PROJECT_SKILL"})

        # Fix quality + wire into AGENTS.md and prompt -> passes strictly with 0 errors and 0 warnings
        (bloat_dir / "SKILL.md").write_text(
            "---\nname: bloated-ops\n"
            "description: Handles formal quoting. Do NOT use for cold outreach.\n---\n\n"
            "See [used](references/used.md), [orphan](./references/orphan.md), and [guide](../../../AGENTS.md).\n",
            encoding="utf-8",
        )
        (repo / "AGENTS.md").write_text("# Repo Guide\nUse `bloated-ops` for quotes.\n", encoding="utf-8")
        (repo / "scripts" / "automations" / "prompts").mkdir(parents=True)
        (repo / "scripts" / "automations" / "prompts" / "quote.md").write_text("Load `bloated-ops`.\n", encoding="utf-8")
        rc_ok, d_ok = self._run_json([
            "check-skill", "--path", str(skills_dir), "--repo-root", str(repo),
            "--strict-tracking", "--strict-quality", "--strict-wiring",
        ])
        self.assertEqual(rc_ok, 0)
        self.assertEqual(d_ok["error_count"], 0)
        self.assertEqual(d_ok["warning_count"], 0)
        self.assertEqual(d_ok["wiring"]["wired"], ["bloated-ops"])

    def test_check_cards_stage_gate_supersedes_and_tiered_handoff(self) -> None:
        repo = self.tmp / "cards_repo"
        cards_dir = repo / "playbooks" / "cards"
        (cards_dir / "negotiation").mkdir(parents=True)
        (cards_dir / "compliance").mkdir(parents=True)
        (cards_dir / "bad_domain").mkdir(parents=True)

        # 1. Valid active stage_0_1 card + valid dormant stage_1_10 card + superseded old card
        (cards_dir / "negotiation" / "neg-old.md").write_text(
            "---\n"
            "card_id: neg-old\n"
            "title: 旧砍价卡\n"
            "business_stage: stage_0_1\n"
            "workflow_stage: [reply_negotiation]\n"
            "triggers: [PRICE_COMPARISON]\n"
            "tracks: [ALL]\n"
            "markets: [ALL]\n"
            "priority: 60\n"
            "status: superseded\n"
            "supersedes: []\n"
            "evidence_sources: ['7719121228921007361']\n"
            "updated_at: '2026-12-01'\n"
            "---\n"
            "旧版处理方式已被四维拆价卡替代。\n",
            encoding="utf-8",
        )
        (cards_dir / "negotiation" / "neg-price-split-4dim.md").write_text(
            "---\n"
            "card_id: neg-price-split-4dim\n"
            "title: 客户嫌贵比价时拆四维配置保单价\n"
            "business_stage: stage_0_1\n"
            "workflow_stage: [reply_negotiation, formal_quoting]\n"
            "triggers: [PRICE_COMPARISON, buyer_says_expensive]\n"
            "tracks: [ALL]\n"
            "markets: [ALL]\n"
            "priority: 90\n"
            "status: active\n"
            "supersedes: [neg-old]\n"
            "evidence_sources: ['7719121228921007361']\n"
            "updated_at: '2026-12-28'\n"
            "---\n"
            "拆产品、包材、物流、收款四维配置，给 A/B/C 三方案替代直接降价。\n",
            encoding="utf-8",
        )
        (cards_dir / "compliance" / "comp-1039-hosting.md").write_text(
            "---\n"
            "card_id: comp-1039-hosting\n"
            "title: 1039 市场采购托管（休眠示范）\n"
            "business_stage: stage_1_10\n"
            "workflow_stage: [customs_export]\n"
            "triggers: [1039_hosting]\n"
            "tracks: [ALL]\n"
            "markets: [ALL]\n"
            "priority: 80\n"
            "status: active\n"
            "supersedes: []\n"
            "evidence_sources: ['TEXT-CUSTOMS-1039']\n"
            "updated_at: '2026-12-28'\n"
            "---\n"
            "单票不超过 15 万美元时按 1039 市场采购出口，进入 1->10 阶段启用。\n",
            encoding="utf-8",
        )
        # Invalid domain + oversized body check
        bad_card = cards_dir / "bad_domain" / "bad-card.md"
        bad_card.write_text(
            "---\n"
            "card_id: wrong-id\n"
            "title: 错误卡\n"
            "business_stage: stage_99\n"
            "workflow_stage: []\n"
            "triggers: [x]\n"
            "tracks: [ALL]\n"
            "markets: [ALL]\n"
            "priority: 200\n"
            "status: active\n"
            "supersedes: []\n"
            "evidence_sources: []\n"
            "updated_at: 'bad-date'\n"
            "---\n"
            + ("超长正文内容" * 100) + "\n",
            encoding="utf-8",
        )
        rc_bad, d_bad = self._run_json(["check-cards", "--path", str(cards_dir), "--active-stage", "stage_0_1"])
        self.assertEqual(rc_bad, 1)
        bad_codes = {e["code"] for e in d_bad["errors"]}
        self.assertTrue(
            {
                "INVALID_CARD_DOMAIN",
                "CARD_ID_MISMATCH",
                "INVALID_BUSINESS_STAGE",
                "INVALID_CARD_PRIORITY",
                "INVALID_UPDATED_AT",
                "CARD_BODY_TOO_LONG",
            }.issubset(bad_codes),
            bad_codes,
        )

        # Remove bad card & test INDEX.md dormant leak detection
        shutil.rmtree(cards_dir / "bad_domain")
        index_md = repo / "playbooks" / "INDEX.md"
        index_md.write_text("# Index\n- neg-price-split-4dim\n- comp-1039-hosting\n", encoding="utf-8")
        rc_leak, d_leak = self._run_json(["check-cards", "--path", str(cards_dir), "--active-stage", "stage_0_1"])
        self.assertEqual(rc_leak, 1)
        self.assertIn("DORMANT_CARD_LEAKED_IN_INDEX", {e["code"] for e in d_leak["errors"]})

        # Clean INDEX.md with only stage_0_1 active card passes 100%
        index_md.write_text("# Index\n- neg-price-split-4dim: 客户嫌贵比价时拆四维配置保单价\n", encoding="utf-8")
        rc_ok, d_ok = self._run_json(["check-cards", "--path", str(cards_dir), "--active-stage", "stage_0_1", "--strict"])
        self.assertEqual(rc_ok, 0, d_ok)
        self.assertEqual(d_ok["total_cards"], 3)
        self.assertEqual(d_ok["stage_counts"]["stage_0_1"], 2)
        self.assertEqual(d_ok["stage_counts"]["stage_1_10"], 1)

        # Single-card shortcut (L2635) is REMOVED: linking 1 atomic card alone MUST NOT bypass --require-deep
        (repo / "项目管理").mkdir(parents=True)
        (repo / "视频学习" / "抖音-样例").mkdir(parents=True)
        for i in (1, 2, 3):
            (repo / "视频学习" / "抖音-样例" / f"v{i}.md").write_text(f"# L2 {i}\n", encoding="utf-8")
        tiered_review = repo / "项目管理" / "分级收口.md"
        tiered_review.write_text(
            "### 2026-12-28 谈判技巧分级收口\n"
            "- **现状对标**：当前 5 条现役赛道在途、蓄水池 `60/95`。\n"
            "- **执行栈核查**：已核对 `prompts/`、`SKILL.md` 并通过 `knowledge-guard check-cards`。\n"
            "- **已顺手落地**：完成 [v1](../视频学习/抖音-样例/v1.md)、[v2](../视频学习/抖音-样例/v2.md)、[v3](../视频学习/抖音-样例/v3.md)，并编译原子卡 [neg-price-split-4dim](../playbooks/cards/negotiation/neg-price-split-4dim.md)。\n"
            "- **当下查漏补缺与探索小实验**：\n"
            "  - **主营提效轨**：在 S09 热回复注入四维拆价原子卡并补回归 Eval。\n"
            "  - **全域探索与行动轨**：将 1039 托管规则标 `stage_1_10` 休眠入库不污染现役上下文。\n"
            "- **已备好待触发**：1039 托管等月出货破门槛启用。\n"
            "- **需老板拍板**：0 项。\n",
            encoding="utf-8",
        )
        rc_tier, d_tier = self._run_json([
            "check-handoff", "--report", str(tiered_review), "--section", "分级收口",
            "--repo-root", str(repo), "--strict", "--require-deep",
        ])
        self.assertEqual(rc_tier, 1, msg=f"Expected single-card bypass to be rejected, got: {d_tier}")
        self.assertIn("MISSING_SWARM_OR_MULTIDOMAIN_SIGNAL", {e["code"] for e in d_tier["errors"]})

    def test_resolve_repo_state_dir_env_and_worktree_isolation(self) -> None:
        import os
        from unittest import mock

        main_repo = self.tmp / "main_repo"
        (main_repo / ".soho-state").mkdir(parents=True)
        (main_repo / ".git" / "worktrees" / "wt1").mkdir(parents=True)
        wt_repo = self.tmp / "wt1"
        (wt_repo / ".agent-governor").mkdir(parents=True)
        (wt_repo / ".git").write_text(f"gitdir: {(main_repo / '.git' / 'worktrees' / 'wt1').as_posix()}\n", encoding="utf-8")

        # 1. share_state_across_worktrees: false -> stays in worktree .soho-state-pilot
        (wt_repo / ".agent-governor" / "governor.yaml").write_text(
            "project:\n  state_dir: .soho-state-pilot\n  share_state_across_worktrees: false\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"SOHO_STATE_DIR": ""}):
            self.assertEqual(kg._resolve_repo_state_dir(wt_repo), (wt_repo / ".soho-state-pilot").resolve())

        # 2. share_state_across_worktrees: true -> resolves main repo .soho-state
        (wt_repo / ".agent-governor" / "governor.yaml").write_text(
            "project:\n  state_dir: .soho-state\n  share_state_across_worktrees: true\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"SOHO_STATE_DIR": ""}):
            self.assertEqual(kg._resolve_repo_state_dir(wt_repo), (main_repo / ".soho-state").resolve())

        # 3. SOHO_STATE_DIR overrides governor.yaml regardless of share_state_across_worktrees
        iso = (self.tmp / "env_iso_state").resolve()
        with mock.patch.dict(os.environ, {"SOHO_STATE_DIR": str(iso)}):
            self.assertEqual(kg._resolve_repo_state_dir(wt_repo), iso)


if __name__ == "__main__":
    unittest.main()

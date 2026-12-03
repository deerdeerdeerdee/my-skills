#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Self-contained unit tests for skill-creator scripts."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import aggregate_benchmark as ab
import generate_review as gr
import package_skill as ps


def _write_run(
    iter_dir: Path,
    eval_id: int,
    eval_name: str,
    prompt: str,
    config: str,
    run_number: int,
    expectations: list[dict],
    tokens: int = 1000,
    time_sec: float = 12.0,
    output_text: str = "示例输出内容",
) -> Path:
    eval_dir = iter_dir / f"eval-{eval_id}-{eval_name}"
    eval_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "eval_id": eval_id,
        "eval_name": eval_name,
        "prompt": prompt,
        "expectations": [{"text": e["text"], "critical": bool(e.get("critical", False))} for e in expectations],
    }
    (eval_dir / "eval_metadata.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    run_dir = eval_dir / config / f"run-{run_number}"
    outputs_dir = run_dir / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)
    (outputs_dir / "result.md").write_text(output_text, encoding="utf-8")
    (run_dir / "transcript.md").write_text(f"## Eval Prompt\n\n{prompt}\n\n## Result\n\nDone.\n", encoding="utf-8")
    (run_dir / "timing.json").write_text(
        json.dumps({"total_tokens": tokens, "total_duration_seconds": time_sec}, ensure_ascii=False),
        encoding="utf-8",
    )

    passed = sum(1 for e in expectations if e["passed"])
    total = len(expectations)
    grading = {
        "reviewer": "readonly-subagent",
        "expectations": expectations,
        "summary": {
            "passed": passed,
            "failed": total - passed,
            "total": total,
            "pass_rate": round(passed / total, 4) if total else 0.0,
        },
        "execution_metrics": {"total_tool_calls": 3, "errors_encountered": 0, "output_chars": len(output_text)},
        "timing": {"total_duration_seconds": time_sec},
    }
    (run_dir / "grading.json").write_text(json.dumps(grading, ensure_ascii=False, indent=2), encoding="utf-8")
    return run_dir


class TestSkillCreator(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sc_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_config_ordering_with_vs_without_and_dynamic_runs(self) -> None:
        iter_dir = self.tmp / "eval-root" / "iteration-1"
        for run_num in (1, 2):
            _write_run(
                iter_dir,
                0,
                "中文用例",
                "请整理报价清单",
                "without_skill",
                run_num,
                [{"text": "包含中文表头", "passed": False}],
                tokens=1200,
            )
            _write_run(
                iter_dir,
                0,
                "中文用例",
                "请整理报价清单",
                "with_skill",
                run_num,
                [{"text": "包含中文表头", "passed": True}],
                tokens=1000,
            )

        bench = ab.generate_benchmark(iter_dir, skill_name="demo-skill", iteration=1)
        configs = [k for k in bench["run_summary"] if k != "delta"]
        self.assertEqual(configs, ["with_skill", "without_skill"])
        self.assertEqual(bench["metadata"]["runs_per_configuration"], 2)
        self.assertEqual(bench["run_summary"]["delta"]["pass_rate"], "+1.00")
        self.assertEqual(bench["auto_gate"]["verdict"], "AUTO_PASS")

    def test_auto_gate_retry_and_escalation_paths(self) -> None:
        # 1. AUTO_RETRY on iter 1 non-regression pass-rate failure
        iter1 = self.tmp / "retry" / "iteration-1"
        _write_run(iter1, 0, "c0", "prompt", "old_skill", 1, [{"text": "a1", "passed": False}], tokens=1000)
        _write_run(
            iter1,
            0,
            "c0",
            "prompt",
            "new_skill",
            1,
            [{"text": "a1", "passed": True}, {"text": "a2", "passed": False}],
            tokens=1000,
        )
        b_retry = ab.generate_benchmark(iter1, skill_name="s", iteration=1, max_retries=2)
        self.assertEqual(b_retry["auto_gate"]["verdict"], "AUTO_RETRY")

        # 2. ESCALATE_TO_HUMAN when iteration >= max_retries
        b_max = ab.generate_benchmark(iter1, skill_name="s", iteration=2, max_retries=2)
        self.assertEqual(b_max["auto_gate"]["verdict"], "ESCALATE_TO_HUMAN")

        # 3. ESCALATE_TO_HUMAN when critical assertion fails (at iter 2)
        iter_crit = self.tmp / "crit" / "iteration-2"
        _write_run(
            iter_crit,
            0,
            "crit-case",
            "prompt",
            "old_skill",
            1,
            [{"text": "禁止推塑料袋", "critical": True, "passed": False}],
        )
        _write_run(
            iter_crit,
            0,
            "crit-case",
            "prompt",
            "new_skill",
            1,
            [
                {"text": "禁止推塑料袋", "critical": True, "passed": False},
                {"text": "写清MOQ", "passed": True},
                {"text": "结构清晰", "passed": True},
                {"text": "无废话", "passed": True},
                {"text": "含问句", "passed": True},
                {"text": "字数达标", "passed": True},
                {"text": "纯文本", "passed": True},
                {"text": "标出单价", "passed": True},
                {"text": "写清交期", "passed": True},
                {"text": "写清材质", "passed": True},
            ],
        )
        b_crit = ab.generate_benchmark(iter_crit, skill_name="s", iteration=2, max_retries=2)
        self.assertEqual(b_crit["auto_gate"]["verdict"], "ESCALATE_TO_HUMAN")
        self.assertEqual(b_crit["auto_gate"]["metrics"]["critical_total"], 1)
        self.assertEqual(b_crit["auto_gate"]["metrics"]["critical_passed"], 0)

        # 4. ESCALATE_TO_HUMAN on per-eval regression even at iter 1
        iter_reg = self.tmp / "reg" / "iteration-1"
        _write_run(iter_reg, 0, "e0", "p0", "old_skill", 1, [{"text": "a", "passed": True}])
        _write_run(iter_reg, 0, "e0", "p0", "new_skill", 1, [{"text": "a", "passed": False}])
        _write_run(iter_reg, 1, "e1", "p1", "old_skill", 1, [{"text": "b", "passed": False}])
        _write_run(iter_reg, 1, "e1", "p1", "new_skill", 1, [{"text": "b", "passed": True}])
        b_reg = ab.generate_benchmark(iter_reg, skill_name="s", iteration=1, max_retries=2)
        self.assertEqual(b_reg["auto_gate"]["verdict"], "ESCALATE_TO_HUMAN")
        self.assertEqual(b_reg["auto_gate"]["metrics"]["regressed_evals"], [0])

        # 5. Token bloat without >= +0.20 gain escalates at max_retries; WITH >= +0.20 gain passes
        iter_tok = self.tmp / "tok" / "iteration-2"
        _write_run(iter_tok, 0, "e0", "p0", "old_skill", 1, [{"text": "a", "passed": True}], tokens=1000)
        _write_run(iter_tok, 0, "e0", "p0", "new_skill", 1, [{"text": "a", "passed": True}], tokens=2000)
        b_tok_fail = ab.generate_benchmark(iter_tok, skill_name="s", iteration=2, max_retries=2)
        self.assertEqual(b_tok_fail["auto_gate"]["verdict"], "ESCALATE_TO_HUMAN")

        iter_tok_ok = self.tmp / "tok_ok" / "iteration-1"
        _write_run(iter_tok_ok, 0, "e0", "p0", "old_skill", 1, [{"text": "a", "passed": False}], tokens=1000)
        _write_run(iter_tok_ok, 0, "e0", "p0", "new_skill", 1, [{"text": "a", "passed": True}], tokens=2000)
        b_tok_ok = ab.generate_benchmark(iter_tok_ok, skill_name="s", iteration=1, max_retries=2)
        self.assertEqual(b_tok_ok["auto_gate"]["verdict"], "AUTO_PASS")

        # 6. Forced escalation overrides passing metrics (e.g. L2 release)
        b_forced = ab.generate_benchmark(
            iter_tok_ok, skill_name="s", iteration=1, force_escalate_reason="L2 generic skill release"
        )
        self.assertEqual(b_forced["auto_gate"]["verdict"], "ESCALATE_TO_HUMAN")

    def test_append_history_and_cleanup_on_pass(self) -> None:
        eval_root = self.tmp / "ws"
        snapshot = eval_root / "skill-snapshot"
        snapshot.mkdir(parents=True)
        (snapshot / "SKILL.md").write_text("# old\n", encoding="utf-8")

        iter1 = eval_root / "iteration-1"
        run_old = _write_run(iter1, 0, "e0", "中文任务", "old_skill", 1, [{"text": "通过", "passed": False}])
        run_new = _write_run(iter1, 0, "e0", "中文任务", "new_skill", 1, [{"text": "通过", "passed": True}])
        history_file = eval_root / "history.jsonl"

        with mock.patch.object(
            sys,
            "argv",
            [
                "aggregate_benchmark.py",
                str(iter1),
                "--skill-name",
                "demo-cn",
                "--append-history",
                str(history_file),
                "--cleanup-on-pass",
            ],
        ):
            ab.main()

        self.assertTrue((iter1 / "benchmark.json").is_file())
        self.assertTrue((iter1 / "benchmark.md").is_file())
        self.assertFalse((run_new / "outputs").exists())
        self.assertFalse((run_old / "transcript.md").exists())
        self.assertFalse(snapshot.exists())

        lines = history_file.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        self.assertEqual(rec["skill_name"], "demo-cn")
        self.assertEqual(rec["verdict"], "AUTO_PASS")

    def test_generate_static_review_utf8(self) -> None:
        iter1 = self.tmp / "rev" / "iteration-1"
        _write_run(
            iter1,
            0,
            "中文审阅",
            "请核对中文开发信红线",
            "new_skill",
            1,
            [{"text": "中文断言", "passed": True}],
            output_text="这是中文输出正文：无塑料袋报价。",
        )
        bench = ab.generate_benchmark(iter1, skill_name="中文技能测试", iteration=1)
        bench_path = iter1 / "benchmark.json"
        bench_path.write_text(json.dumps(bench, ensure_ascii=False, indent=2), encoding="utf-8")

        out_html = iter1 / "review.html"
        with mock.patch.object(
            sys,
            "argv",
            [
                "generate_review.py",
                str(iter1),
                "--skill-name",
                "中文技能测试",
                "--benchmark",
                str(bench_path),
                "--static",
                str(out_html),
            ],
        ):
            gr.main()

        html_text = out_html.read_text(encoding="utf-8")
        self.assertIn("const EMBEDDED_DATA =", html_text)
        self.assertIn("请核对中文开发信红线", html_text)
        self.assertIn("这是中文输出正文：无塑料袋报价。", html_text)
        self.assertNotIn("Claude Code", html_text)

        # Verify _kill_port skips lsof on Windows
        with mock.patch.object(gr.os, "name", "nt"), mock.patch.object(gr.subprocess, "run") as m_run:
            gr._kill_port(3117)
            m_run.assert_not_called()

    def test_package_skill_validation_and_exclusions(self) -> None:
        good = self.tmp / "demo-pack"
        (good / "references").mkdir(parents=True)
        (good / "evals").mkdir()
        (good / "__pycache__").mkdir()
        (good / "SKILL.md").write_text(
            "---\n"
            "name: demo-pack\n"
            "description: >-\n"
            "  打包与中文校验测试技能 (Python >=3.12, agy -> dsh)，涵盖自动化门禁与跨端同步流程。\n"
            "metadata:\n"
            "  author: test\n"
            "---\n\n# Demo\n\n中文正文。\n",
            encoding="utf-8",
        )
        (good / "references" / "notes.md").write_text("# 中文参考\n", encoding="utf-8")
        (good / "evals" / "evals.json").write_text("{}", encoding="utf-8")
        (good / "__pycache__" / "mod.pyc").write_bytes(b"pyc")

        out_dir = self.tmp / "dist"
        archive = ps.package_skill(good, out_dir)
        self.assertIsNotNone(archive)
        assert archive is not None
        self.assertTrue(archive.is_file())
        with zipfile.ZipFile(archive, "r") as zf:
            names = set(zf.namelist())
        self.assertIn("demo-pack/SKILL.md", names)
        self.assertIn("demo-pack/references/notes.md", names)
        self.assertNotIn("demo-pack/evals/evals.json", names)
        self.assertNotIn("demo-pack/__pycache__/mod.pyc", names)

        # Invalid skills
        bad_angle = self.tmp / "bad-angle"
        bad_angle.mkdir()
        (bad_angle / "SKILL.md").write_text(
            "---\nname: bad-angle\ndescription: Contains <tag> which should fail validation.\n---\n",
            encoding="utf-8",
        )
        ok_a, msg_a = ps.validate_skill(bad_angle)
        self.assertFalse(ok_a)
        self.assertIn("angle brackets", msg_a)

        bad_len = self.tmp / "bad-len"
        bad_len.mkdir()
        (bad_len / "SKILL.md").write_text(
            f"---\nname: bad-len\ndescription: {'x' * 1025}\n---\n",
            encoding="utf-8",
        )
        ok_l, msg_l = ps.validate_skill(bad_len)
        self.assertFalse(ok_l)
        self.assertIn("1024", msg_l)


if __name__ == "__main__":
    unittest.main()

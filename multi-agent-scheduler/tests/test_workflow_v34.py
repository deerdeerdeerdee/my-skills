"""Tests for v3.4: immutable inputs, >32KB pass-by-reference, required_mcps, shard-level resume, relay handoff, scaffold, and source filtering."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_scheduler.adapters.base import AgentCapabilities, ModelOption, RunRequest, RunResult
from agent_scheduler.pipeline import run_workflow_spec
from agent_scheduler.schema import default_machine_config, default_repo_config, save_machine_config, save_repo_config
from agent_scheduler.store import SchedulerStore
from agent_scheduler.workflow import INLINE_MERGE_MAX_BYTES, scaffold_workflow, validate_workflow_spec


class _MockAd:
    def __init__(self, name: str, fn: Any, mcps: list[str] | None = None) -> None:
        self.name = name
        self._fn = fn
        self._mcps = list(mcps or [])

    def capabilities(self) -> AgentCapabilities:
        return AgentCapabilities(supports_stream_events=True)

    def resolve_binary(self, override: str = "") -> str:
        return override or f"/mock/{self.name}"

    def list_models(self, binary_override: str = "") -> list[ModelOption]:
        return [ModelOption("m1", "M1", ["medium", "high"])]

    def list_mcps(self, binary_override: str = "") -> list[str]:
        return list(self._mcps)

    def run(self, req: RunRequest, *, binary_override: str = "") -> RunResult:
        req.output_dir.mkdir(parents=True, exist_ok=True)
        return self._fn(req)


def _setup_env(tmp: Path) -> tuple[Path, Path]:
    home, repo = tmp / "home", tmp / "repo"
    repo.mkdir()
    save_machine_config(default_machine_config(), home)
    rcfg = default_repo_config("demo", "Demo")
    rcfg["tiers"] = {
        "bulk": {"name": "Bulk", "description": "", "prompt_hint": "", "steps": [
            {"agent": "dsh", "model": "m1", "effort": "medium", "enabled": True},
            {"agent": "codex", "model": "m1", "effort": "medium", "enabled": True},
        ]},
        "pro": {"name": "Pro", "description": "", "prompt_hint": "", "steps": [
            {"agent": "codex", "model": "m1", "effort": "high", "enabled": True},
            {"agent": "claude", "model": "m1", "effort": "high", "enabled": True},
        ]},
    }
    save_repo_config(repo, rcfg)
    return home, repo


class WorkflowV34Tests(unittest.TestCase):
    def test_parallel_shard_resume_pass_by_reference_and_multi_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, repo = _setup_env(Path(td))
            (repo / "baseline.md").write_text("Shared rule: always cite URLs.", encoding="utf-8")

            fail_s2 = [True]
            seen_prompts: list[tuple[str, str]] = []

            def dsh_fn(req: RunRequest) -> RunResult:
                seen_prompts.append(("dsh", req.prompt))
                if "s2" in str(req.output_dir) and fail_s2[0]:
                    return RunResult(False, "", "s-d2", 1, 0.1, "cli_error", "transient shard2 fail")
                # Emit >20KB per shard so 2 shards exceed 32KB and trigger reference merge mode
                big_blob = "X" * (INLINE_MERGE_MAX_BYTES // 2 + 4000)
                return RunResult(True, json.dumps({"status": "OK", "summary": "chunk ok", "blob": big_blob}), "s-d", 0, 0.1)

            def pro_fn(req: RunRequest) -> RunResult:
                seen_prompts.append(("pro", req.prompt))
                return RunResult(True, json.dumps({"status": "OK", "verdict": "PASS"}), "s-p", 0, 0.1)

            ads = {
                "dsh": _MockAd("dsh", dsh_fn, mcps=["web-gateway"]),
                "codex": _MockAd("codex", pro_fn, mcps=["web-gateway"]),
                "claude": _MockAd("claude", pro_fn, mcps=["web-gateway"]),
                "agy": _MockAd("agy", pro_fn, mcps=["web-gateway"]),
            }
            spec = {
                "id": "v34-par-test",
                "context_files": ["baseline.md"],
                "steps": [
                    {
                        "id": "gather", "kind": "parallel", "tier": "bulk", "max_workers": 2, "min_ok_shards": 2,
                        "output_contract": {"required_keys": ["status", "summary"]},
                        "shards": [{"id": "s1", "role_hint": "Focus S1", "input": {"k": 1}}, {"id": "s2", "role_hint": "Focus S2", "input": {"k": 2}}],
                        "prompt": "Gather facts.",
                    },
                    {"id": "synth", "kind": "agent", "tier": "pro", "inputs": ["gather"], "prompt": "Synthesize."},
                    {"id": "audit", "kind": "review", "tier": "pro", "forbid_agent": "$prev.agent", "inputs": ["gather", "synth"], "prompt": "Blind review."},
                ],
            }

            # Run 1: s1 succeeds, s2 fails (codex fallback also runs -> still passes? Wait: make codex also fail for s2 on bulk)
            r1 = run_workflow_spec(repo_root=repo, spec={**spec, "steps": [{**spec["steps"][0], "shards": [{"id": "s1", "tier": "bulk", "input": {"k": 1}}, {"id": "s2", "required_mcps": ["only-dsh"], "input": {"k": 2}}]}, *spec["steps"][1:]]}, home_dir=home, adapters={**ads, "dsh": _MockAd("dsh", dsh_fn, mcps=["web-gateway", "only-dsh"])}, concurrency_wait_seconds=0.0)
            self.assertFalse(r1["ok"])
            # Shards MUST live strictly inside runs/<run_id>/shards/ (no sibling run dirs!)
            runs_root = repo / ".agent-scheduler" / "runs"
            self.assertEqual(len(list(runs_root.iterdir())), 1)
            self.assertTrue((Path(r1["run_dir"]) / "shards" / "gather" / "s1" / "output.json").is_file())

            # Run 2 with --resume-from: s1 MUST be skipped (only s2 runs on dsh!)
            seen_prompts.clear()
            fail_s2[0] = False
            r2 = run_workflow_spec(
                repo_root=repo,
                spec={**spec, "steps": [{**spec["steps"][0], "shards": [{"id": "s1", "tier": "bulk", "input": {"k": 1}}, {"id": "s2", "required_mcps": ["only-dsh"], "input": {"k": 2}}]}, *spec["steps"][1:]]},
                home_dir=home, resume_from=r1["run_id"],
                adapters={**ads, "dsh": _MockAd("dsh", dsh_fn, mcps=["web-gateway", "only-dsh"])},
                concurrency_wait_seconds=0.0,
            )
            self.assertTrue(r2["ok"])
            dsh_calls = [p for ag, p in seen_prompts if ag == "dsh"]
            self.assertEqual(len(dsh_calls), 1)  # s1 resumed, only s2 ran!
            self.assertIn("Shared rule: always cite URLs.", dsh_calls[0])
            self.assertIn("Required top-level JSON keys", dsh_calls[0])
            # Parallel merge switched to pass-by-reference (>32KB)
            gather_snap = json.loads((Path(r2["artifacts_dir"]) / "step-gather.json").read_text(encoding="utf-8"))
            self.assertEqual(gather_snap["merge_mode"], "reference")
            self.assertNotIn("output", gather_snap["shards"][0])
            self.assertTrue(gather_snap["shards"][0]["output_path"])
            # Blind review prompt received BOTH immutable gather and synth artifact paths!
            audit_prompt = [p for ag, p in seen_prompts if ag == "pro"][-1]
            self.assertIn("step-gather.json", audit_prompt)
            self.assertIn("step-synth.json", audit_prompt)

    def test_relay_handoff_gate_retry_escalate_and_early_done_all(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, repo = _setup_env(Path(td))
            calls: list[tuple[str, str]] = []
            r1_bad_count = [0]

            def dsh_fn(req: RunRequest) -> RunResult:
                calls.append(("dsh", req.prompt))
                if "r1" in str(req.output_dir):
                    r1_bad_count[0] += 1
                    # Missing handoff on first attempt -> triggers retry on same tier
                    if r1_bad_count[0] == 1:
                        return RunResult(True, json.dumps({"status": "OK"}), "s1", 0, 0.1)
                    return RunResult(True, json.dumps({"status": "OK", "handoff": {"completed": ["part1"], "artifacts": ["a.md"], "decisions": ["USD"], "next_focus": "do part2", "control": "CONTINUE"}}), "s2", 0, 0.1)
                # Baton r2 declares DONE_ALL -> r3 must NOT run!
                return RunResult(True, json.dumps({"status": "OK", "handoff": {"completed": ["part2"], "artifacts": ["a.md"], "decisions": ["USD"], "next_focus": "none", "control": "DONE_ALL"}}), "s3", 0, 0.1)

            ads = {ag: _MockAd(ag, dsh_fn) for ag in ("dsh", "codex", "claude", "agy")}
            spec = {
                "id": "v34-relay",
                "steps": [{
                    "id": "write", "kind": "relay", "tier": "bulk", "retry_on_fail": 1,
                    "shards": [{"id": "r1"}, {"id": "r2"}, {"id": "r3"}],
                    "prompt": "Write report sequentially.",
                }],
            }
            res = run_workflow_spec(repo_root=repo, spec=spec, home_dir=home, adapters=ads, concurrency_wait_seconds=0.0)
            self.assertTrue(res["ok"])
            self.assertEqual(res["steps"][0]["completed_batons"], 2)
            self.assertTrue(res["steps"][0]["stopped_early"])
            # Baton r2 received baton r1's handoff in dynamic prompt!
            self.assertIn("do part2", calls[-1][1])
            self.assertEqual(len(calls), 3)  # r1(bad) + r1(ok) + r2(DONE_ALL); r3 skipped!

    def test_scaffold_dry_run_preflight_mcp_filter_and_source_pagination(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, repo = _setup_env(Path(td))
            for pat in ("map-reduce", "draft-gate-review", "chunked-batch", "relay"):
                sp = scaffold_workflow(pat)
                self.assertIn("steps", sp)

            from agent_scheduler.schema import load_machine_config, load_repo_config
            m_cfg, r_cfg = load_machine_config(home).data, load_repo_config(repo).data
            ads = {
                "dsh": _MockAd("dsh", lambda _: RunResult(True, "{}", "", 0, 0.1), mcps=[]),
                "codex": _MockAd("codex", lambda _: RunResult(True, "{}", "", 0, 0.1), mcps=["web-gateway"]),
                "claude": _MockAd("claude", lambda _: RunResult(True, "{}", "", 0, 0.1), mcps=[]),
                "agy": _MockAd("agy", lambda _: RunResult(True, "{}", "", 0, 0.1), mcps=[]),
            }
            bad_spec = {
                "id": "bad",
                "steps": [
                    {"id": "p", "kind": "parallel", "tier": "bulk", "workspace": "worktree", "required_mcps": ["missing-mcp"], "prompt": "x"},
                    {"id": "r", "kind": "review", "tier": "pro", "inputs": ["nonexistent"], "prompt": "y"},
                ],
            }
            chk = validate_workflow_spec(bad_spec, repo_root=repo, machine_cfg=m_cfg, repo_cfg=r_cfg, adapters=ads)
            self.assertFalse(chk["ok"])
            joined = " | ".join(chk["errors"])
            self.assertIn("worktree", joined)
            self.assertIn("missing-mcp", joined)
            self.assertIn("nonexistent", joined)
            self.assertTrue(any("forbid_agent" in w for w in chk["warnings"]))

            # Store trigger_kind source filter (scheduled vs adhoc)
            store = SchedulerStore(home)
            store.create_run(repo_id="demo", task_id="t-cron", trigger_kind="cron")
            store.create_run(repo_id="demo", task_id="t-wf", trigger_kind="workflow")
            self.assertEqual(store.list_runs_paginated(repo_id="demo", trigger_kind="scheduled")["total"], 1)
            self.assertEqual(store.list_runs_paginated(repo_id="demo", trigger_kind="adhoc")["total"], 1)


if __name__ == "__main__":
    unittest.main()

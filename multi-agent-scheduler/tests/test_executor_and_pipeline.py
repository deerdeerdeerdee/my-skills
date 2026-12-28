"""Unit tests for tier failover, raw error transparency, verify-retry-escalate, parallel shards, and cross-agent review."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from agent_scheduler.adapters.base import ModelOption, RunRequest, RunResult
from agent_scheduler.executor import exec_tier
from agent_scheduler.pipeline import run_task
from agent_scheduler.schema import default_machine_config, default_repo_config, save_machine_config, save_repo_config
from agent_scheduler.store import SchedulerStore


class _FakeAdapter:
    def __init__(self, name: str, handler: Any) -> None:
        self.name = name
        self._handler = handler
        self.calls: list[RunRequest] = []

    def resolve_binary(self, override: str = "") -> str:
        return f"/fake/{self.name}"

    def probe(self, binary_override: str = "") -> dict[str, Any]:
        return {"agent": self.name, "available": True, "binary": f"/fake/{self.name}"}

    def list_models(self, binary_override: str = "") -> list[ModelOption]:
        return [ModelOption(id="m1", label="M1", efforts=("medium", "high"))]

    def list_mcps(self, binary_override: str = "") -> list[str]:
        return ["web-gateway"]

    def run(self, req: RunRequest, binary_override: str = "") -> RunResult:
        self.calls.append(req)
        return self._handler(req)


class ExecutorAndPipelineTests(unittest.TestCase):
    def _setup_env(self, home: Path, repo: Path) -> None:
        m = default_machine_config()
        m["runtime"]["concurrency_wait_seconds"] = 0
        m["repos"]["demo"] = {"path": str(repo), "enabled": True}
        save_machine_config(m, home)

        r = default_repo_config("demo", "Demo", "UTC")
        r["tiers"] = {
            "bulk": {
                "name": "Bulk",
                "prompt_hint": "Strict JSON",
                "steps": [
                    {"agent": "dsh", "model": "m-fast", "effort": "high", "enabled": True},
                    {"agent": "codex", "model": "m-sol", "effort": "medium", "enabled": True},
                ],
            },
            "pro": {
                "name": "Pro",
                "prompt_hint": "Critical review",
                "steps": [
                    {"agent": "codex", "model": "m-pro", "effort": "high", "enabled": True},
                    {"agent": "claude", "model": "m-sonnet", "effort": "high", "enabled": True},
                ],
            },
        }
        save_repo_config(repo, r)

    def test_exec_tier_failover_and_raw_error_penetration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, repo = Path(td) / "home", Path(td) / "repo"
            repo.mkdir()
            self._setup_env(home, repo)

            adapters = {
                "dsh": _FakeAdapter("dsh", lambda req: RunResult(False, "", "", 1, 0.2, "timeout", "dsh upstream timed out 60s", 500, 100, 2000, 0.001)),
                "codex": _FakeAdapter("codex", lambda req: RunResult(True, '{"status":"OK","val":42}', "th-1", 0, 0.3, "", "", 1000, 200, 4000, 0.002)),
                "claude": _FakeAdapter("claude", lambda req: RunResult(True, '{"status":"OK"}', "c-1", 0, 0.1)),
                "agy": _FakeAdapter("agy", lambda req: RunResult(True, '{"status":"OK"}', "a-1", 0, 0.1)),
            }
            res = exec_tier(
                repo_root=repo, tier_name="bulk", prompt_text="Return JSON",
                home_dir=home, output_contract={"required_keys": ["status", "val"]}, adapters=adapters,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["winner"]["agent"], "codex")
            self.assertEqual(adapters["dsh"].calls[0].allowed_mcps, ())
            self.assertEqual(res["usage"]["input_tokens"], 1500)
            self.assertAlmostEqual(res["usage"]["est_cost_usd"], 0.003, places=6)
            self.assertEqual(len(res["attempts"]), 2)
            self.assertIn("dsh upstream timed out 60s", res["attempts"][0]["raw_error"])

            # When all fail, summary MUST expose every raw error (never black-box exhausted)
            fail_adapters = {
                "dsh": _FakeAdapter("dsh", lambda req: RunResult(False, "", "", 1, 0.1, "timeout", "dsh timeout 60s")),
                "codex": _FakeAdapter("codex", lambda req: RunResult(False, "", "", 1, 0.1, "cli_error", "codex tool JSON parse error")),
                "claude": _FakeAdapter("claude", lambda req: RunResult(False, "", "", 1, 0.1, "cli_error", "err")),
                "agy": _FakeAdapter("agy", lambda req: RunResult(False, "", "", 1, 0.1, "cli_error", "err")),
            }
            res2 = exec_tier(repo_root=repo, tier_name="bulk", prompt_text="Return JSON", home_dir=home, adapters=fail_adapters)
            self.assertFalse(res2["ok"])
            self.assertIn("dsh timeout 60s", res2["summary"])
            self.assertIn("codex tool JSON parse error", res2["summary"])

            # Strict atomicity: timeout MUST fail even if partial output.json exists on disk
            out_file = repo / "partial.json"

            def timeout_after_write(req: RunRequest) -> RunResult:
                out_file.write_text('{"status":"OK","val":7}', encoding="utf-8")
                return RunResult(False, "", "s-t", -1, 60.0, "timeout", "timed out after 60s")

            strict_adapters = {
                "dsh": _FakeAdapter("dsh", timeout_after_write),
                "codex": _FakeAdapter("codex", lambda req: RunResult(False, "", "", -1, 60.0, "timeout", "timed out after 60s")),
                "claude": _FakeAdapter("claude", lambda req: RunResult(False, "", "", 1, 0.1, "cli_error", "unused")),
                "agy": _FakeAdapter("agy", lambda req: RunResult(False, "", "", 1, 0.1, "cli_error", "unused")),
            }
            res3 = exec_tier(
                repo_root=repo, tier_name="bulk", prompt_text="Return JSON",
                home_dir=home, explicit_output_path=out_file,
                output_contract={"required_keys": ["status", "val"]}, adapters=strict_adapters,
            )
            self.assertFalse(res3["ok"])
            self.assertEqual(res3["status"], "failed")

            # Opt-in timeout recovery salvages valid contract-passing OUTPUT_PATH JSON
            res3_rec = exec_tier(
                repo_root=repo, tier_name="bulk", prompt_text="Return JSON",
                home_dir=home, explicit_output_path=out_file,
                output_contract={"required_keys": ["status", "val"]}, adapters=strict_adapters,
                allow_timeout_recovery=True,
            )
            self.assertTrue(res3_rec["ok"])
            self.assertEqual(res3_rec["winner"]["agent"], "dsh")

            # Independent per-attempt ceiling (healthy slow tasks are NOT chopped at 65%) + breaker skip
            seen_budgets: list[int] = []
            def record_budget_fail(req: RunRequest) -> RunResult:
                seen_budgets.append(req.timeout_seconds)
                return RunResult(False, "", "s1", -1, 1.0, "protocol_broken", "unknown option --legacy")
            def record_budget_ok(req: RunRequest) -> RunResult:
                seen_budgets.append(req.timeout_seconds)
                return RunResult(True, '{"status":"OK","val":9}', "s2", 0, 1.0)
            budget_adapters = {
                "dsh": _FakeAdapter("dsh", record_budget_fail),
                "codex": _FakeAdapter("codex", record_budget_ok),
                "claude": _FakeAdapter("claude", record_budget_ok),
                "agy": _FakeAdapter("agy", record_budget_ok),
            }
            res_b = exec_tier(
                repo_root=repo, tier_name="bulk", prompt_text="Return JSON",
                home_dir=home, timeout_seconds=600, adapters=budget_adapters,
            )
            self.assertTrue(res_b["ok"])
            self.assertEqual(seen_budgets, [600, 600])

            # Second run must skip dsh immediately via SQLite circuit breaker (protocol_broken)
            seen_budgets.clear()
            res_b2 = exec_tier(
                repo_root=repo, tier_name="bulk", prompt_text="Return JSON",
                home_dir=home, timeout_seconds=600, adapters=budget_adapters,
            )
            self.assertTrue(res_b2["ok"])
            self.assertEqual(res_b2["winner"]["agent"], "codex")
            self.assertEqual(len(seen_budgets), 1)
            self.assertEqual(res_b2["attempts"][0]["error_kind"], "breaker_open")

            # All attempts hitting auth_or_quota MUST return status='deferred_quota' (not generic failed)
            quota_adapters = {
                "dsh": _FakeAdapter("dsh", lambda req: RunResult(False, "", "", 1, 0.1, "auth_or_quota", "429 rate limit exceeded")),
                "codex": _FakeAdapter("codex", lambda req: RunResult(False, "", "", 1, 0.1, "auth_or_quota", "403 insufficient_quota")),
                "claude": _FakeAdapter("claude", lambda req: RunResult(False, "", "", 1, 0.1, "auth_or_quota", "429")),
                "agy": _FakeAdapter("agy", lambda req: RunResult(False, "", "", 1, 0.1, "auth_or_quota", "429")),
            }
            res4 = exec_tier(repo_root=repo, tier_name="bulk", prompt_text="Return JSON", home_dir=home, adapters=quota_adapters)
            self.assertFalse(res4["ok"])
            self.assertEqual(res4["status"], "deferred_quota")

    def test_pipeline_skip_and_verify_retry_and_cross_agent_review(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, repo = Path(td) / "home", Path(td) / "repo"
            repo.mkdir()
            self._setup_env(home, repo)

            # Write tiny python precheck + verify helper script
            helper = repo / "helper.py"
            helper.write_text(
                "import json, os, sys\n"
                "mode = sys.argv[1]\n"
                "if mode == 'skip':\n"
                "    print(json.dumps({'action': 'skip', 'reason': 'empty queue'}))\n"
                "elif mode == 'pre':\n"
                "    print(json.dumps({'action': 'run', 'vars': {'wave': 1}}))\n"
                "elif mode == 'verify':\n"
                "    d = json.loads(open(os.environ['SCHED_OUTPUT_PATH'], encoding='utf-8').read())\n"
                "    if d.get('score', 0) >= 90:\n"
                "        print(json.dumps({'ok': True}))\n"
                "    else:\n"
                "        print(json.dumps({'ok': False, 'errors': ['score below 90']}))\n",
                encoding="utf-8",
            )
            py = f'"{sys.executable}" "{helper}"'
            rcfg = default_repo_config("demo")
            rcfg["tiers"] = {
                "bulk": {"name": "B", "steps": [{"agent": "dsh", "model": "m1", "effort": "high", "enabled": True}]},
                "pro": {
                    "name": "P",
                    "steps": [
                        {"agent": "dsh", "model": "m1", "effort": "high", "enabled": True},
                        {"agent": "claude", "model": "m-sonnet", "effort": "high", "enabled": True},
                    ],
                },
            }
            rcfg["tasks"] = [
                {"id": "t-skip", "tier": "bulk", "steps": [{"id": "pre", "kind": "shell", "cmd": f"{py} skip"}]},
                {
                    "id": "t-full",
                    "tier": "bulk",
                    "steps": [
                        {"id": "pre", "kind": "shell", "cmd": f"{py} pre"},
                        {"id": "draft", "kind": "agent", "prompt": "Write draft"},
                        {"id": "verify", "kind": "shell", "cmd": f"{py} verify", "retry_on_fail": 1},
                        {"id": "audit", "kind": "review", "tier": "pro", "forbid_agent": "$prev.agent", "prompt": "Review draft"},
                    ],
                },
            ]
            save_repo_config(repo, rcfg)

            dsh_calls = [0]

            def dsh_fn(req: RunRequest) -> RunResult:
                dsh_calls[0] += 1
                score = 60 if dsh_calls[0] == 1 else 95
                if dsh_calls[0] == 2:
                    assert "score below 90" in req.prompt
                return RunResult(True, json.dumps({"status": "OK", "score": score}), "ds-1", 0, 0.1)

            claude_ad = _FakeAdapter("claude", lambda req: RunResult(True, json.dumps({"verdict": "PASS"}), "cl-1", 0, 0.1))
            adapters = {
                "dsh": _FakeAdapter("dsh", dsh_fn),
                "claude": claude_ad,
                "codex": _FakeAdapter("codex", lambda req: RunResult(True, "{}", "cx-1", 0, 0.1)),
                "agy": _FakeAdapter("agy", lambda req: RunResult(True, "{}", "ag-1", 0, 0.1)),
            }

            r_skip = run_task(repo_root=repo, task_id="t-skip", home_dir=home, adapters=adapters)
            self.assertEqual(r_skip["status"], "skipped")
            self.assertEqual(dsh_calls[0], 0)

            r_full = run_task(repo_root=repo, task_id="t-full", home_dir=home, adapters=adapters)
            self.assertTrue(r_full["ok"], r_full)
            self.assertEqual(dsh_calls[0], 2)
            # Review step MUST forbid dsh ($prev.agent) and route to claude
            self.assertEqual(len(claude_ad.calls), 1)
            inspected = SchedulerStore(home).inspect_run(r_full["run_id"])
            self.assertIsNotNone(inspected)


if __name__ == "__main__":
    unittest.main()

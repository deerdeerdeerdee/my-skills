"""Unit tests for the 3-signal stream monitor, circuit breakers, version fingerprints, and pagination."""
from __future__ import annotations

import datetime as dt
import tempfile
import unittest

from agent_scheduler.adapters import ModelOption, RunRequest, RunResult
from agent_scheduler.cron import run_tick
from agent_scheduler.monitor import StreamEvent, StreamMonitor, short_args_hash
from agent_scheduler.pipeline import run_workflow_spec
from agent_scheduler.schema import default_machine_config, default_repo_config, save_machine_config, save_repo_config
from agent_scheduler.store import SchedulerStore


class MonitorAndDefenseTests(unittest.TestCase):
    def test_stream_monitor_distinguishes_healthy_slow_vs_stall_vs_loop(self) -> None:
        now = [100.0]
        mon = StreamMonitor(idle_timeout_seconds=120.0, loop_repeat_threshold=4, loop_error_threshold=6, clock=lambda: now[0])

        # Healthy slow task: diverse tool calls every 60s for 10 minutes must NOT abort
        for step in range(1, 11):
            now[0] += 60.0
            mon.feed(StreamEvent(kind="tool_call", step=step, tool="fetch", args_hash=short_args_hash({"url": f"https://ex.com/{step}"})))
            mon.feed(StreamEvent(kind="tool_result", step=step, is_error=False))
            self.assertEqual(mon.check_abort(), ("", ""))

        # Silence for 130s triggers stalled
        now[0] += 130.0
        reason, detail = mon.check_abort()
        self.assertEqual(reason, "stalled")
        self.assertIn("zero output", detail)

        # Identical tool+args 4x consecutively triggers loop_detected
        mon2 = StreamMonitor(idle_timeout_seconds=120.0, loop_repeat_threshold=4, loop_error_threshold=6, clock=lambda: now[0])
        h = short_args_hash({"cmd": "same"})
        for i in range(4):
            mon2.feed(StreamEvent(kind="tool_call", step=i + 1, tool="run_code", args_hash=h))
        r2, d2 = mon2.check_abort()
        self.assertEqual(r2, "loop_detected")
        self.assertIn("repeated 'run_code'", d2)

        # Distinct URLs returning 403/timeout 6x must NOT false-positive as loop_detected!
        mon_multi = StreamMonitor(idle_timeout_seconds=120.0, loop_repeat_threshold=4, loop_error_threshold=6, clock=lambda: now[0])
        for i in range(6):
            mon_multi.feed(StreamEvent(kind="tool_call", step=i + 1, tool="gw_fetch", args_hash=short_args_hash({"url": f"https://blocked-{i}.com"})))
            mon_multi.feed(StreamEvent(kind="tool_result", step=i + 1, is_error=True))
        self.assertEqual(mon_multi.check_abort(), ("", ""))

        # Consecutive 6 identical-target tool errors triggers loop_detected
        mon3 = StreamMonitor(idle_timeout_seconds=120.0, loop_repeat_threshold=4, loop_error_threshold=6, clock=lambda: now[0])
        same_h = short_args_hash({"url": "https://same-broken.com"})
        for i in range(6):
            mon3.feed(StreamEvent(kind="tool_call", step=i + 1, tool="gw_fetch", args_hash=same_h))
            mon3.feed(StreamEvent(kind="tool_result", step=i + 1, is_error=True))
        r3, d3 = mon3.check_abort()
        self.assertEqual(r3, "loop_detected")
        self.assertIn("loop detected", d3)

    def test_store_pagination_breakers_and_version_fingerprints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SchedulerStore(td)
            t0 = dt.datetime(2026, 12, 27, 10, 0, tzinfo=dt.timezone.utc)
            for i in range(7):
                rid = store.create_run(repo_id="r1", task_id=f"t{i % 2}", trigger_kind="cron", now_utc=t0 + dt.timedelta(minutes=i))
                store.finish_run(rid, status="succeeded" if i % 2 == 0 else "failed", summary=f"run-{i}", elapsed_seconds=10.0, now_utc=t0 + dt.timedelta(minutes=i, seconds=10))

            p1 = store.list_runs_paginated(repo_id="r1", page=1, page_size=5)
            self.assertEqual(p1["total"], 7)
            self.assertEqual(p1["total_pages"], 2)
            self.assertEqual(len(p1["items"]), 5)
            p2 = store.list_runs_paginated(repo_id="r1", page=2, page_size=5)
            self.assertEqual(len(p2["items"]), 2)

            # Circuit breaker opens on 2nd auth_or_quota failure and resets cleanly
            store.record_breaker_failure("dsh", "m1", "auth_or_quota", "429", now_utc=t0)
            self.assertIsNone(store.is_breaker_open("dsh", "m1", now_utc=t0))
            store.record_breaker_failure("dsh", "m1", "auth_or_quota", "429", now_utc=t0)
            self.assertIsNotNone(store.is_breaker_open("dsh", "m1", now_utc=t0))
            self.assertEqual(store.reset_breaker("dsh:m1"), 1)
            self.assertIsNone(store.is_breaker_open("dsh", "m1", now_utc=t0))

            # Version fingerprint detects upgrade
            self.assertFalse(store.record_agent_version("dsh", "0.3.9", "/bin/dsh", now_utc=t0))
            self.assertTrue(store.record_agent_version("dsh", "0.4.0-rc.1", "/bin/dsh", now_utc=t0))
            self.assertEqual(store.list_agent_versions()["dsh"]["version"], "0.4.0-rc.1")

    def test_workflow_fanout_cross_review_resume_and_async_payload(self) -> None:
        class _FakeAd:
            def __init__(self, name: str, fn) -> None:
                self.name, self._fn = name, fn
            def resolve_binary(self, override: str = "") -> str: return f"/bin/{self.name}"
            def probe(self, override: str = "") -> dict: return {"agent": self.name, "available": True, "binary": f"/bin/{self.name}"}
            def list_models(self, override: str = "") -> list: return [ModelOption(id="m1", label="M1", efforts=("medium",))]
            def list_mcps(self, override: str = "") -> list: return []
            def run(self, req: RunRequest, binary_override: str = "") -> RunResult: return self._fn(req)

        with tempfile.TemporaryDirectory() as td:
            from pathlib import Path
            home, repo = Path(td) / "home", Path(td) / "repo"
            repo.mkdir()
            mcfg = default_machine_config()
            mcfg["repos"]["demo"] = {"path": str(repo), "enabled": True}
            save_machine_config(mcfg, home)
            rcfg = default_repo_config("demo", "Demo")
            rcfg["tiers"] = {
                "bulk": {"name": "Bulk", "description": "", "prompt_hint": "", "steps": [{"agent": "dsh", "model": "m1", "effort": "medium", "enabled": True}]},
                "pro": {"name": "Pro", "description": "", "prompt_hint": "", "steps": [
                    {"agent": "codex", "model": "m1", "effort": "medium", "enabled": True},
                    {"agent": "claude", "model": "m1", "effort": "medium", "enabled": True},
                ]},
            }
            save_repo_config(repo, rcfg)

            calls: list[tuple[str, int, int]] = []
            fail_synth = [True]

            def dsh_fn(req: RunRequest) -> RunResult:
                req.output_dir.mkdir(parents=True, exist_ok=True)
                calls.append(("dsh", req.timeout_seconds, req.idle_timeout_seconds))
                return RunResult(True, '{"status":"OK","shard":"done"}', "s-dsh", 0, 0.1)

            def codex_fn(req: RunRequest) -> RunResult:
                calls.append(("codex", req.timeout_seconds, req.idle_timeout_seconds))
                if fail_synth[0]:
                    return RunResult(False, "", "s-cx", 1, 0.1, "cli_error", "transient synth fail")
                return RunResult(True, '{"status":"OK","report":"merged"}', "s-cx", 0, 0.1)

            def claude_fn(req: RunRequest) -> RunResult:
                calls.append(("claude", req.timeout_seconds, req.idle_timeout_seconds))
                if fail_synth[0]:
                    return RunResult(False, "", "s-cl", 1, 0.1, "cli_error", "transient synth fail")
                return RunResult(True, '{"status":"OK","verdict":"approved"}', "s-cl", 0, 0.1)

            ads = {"dsh": _FakeAd("dsh", dsh_fn), "codex": _FakeAd("codex", codex_fn), "claude": _FakeAd("claude", claude_fn), "agy": _FakeAd("agy", claude_fn)}
            spec = {
                "id": "batch-demo",
                "shards": [{"id": "s1", "input": {"k": 1}}, {"id": "s2", "input": {"k": 2}}],
                "steps": [
                    {"id": "gather", "kind": "parallel", "tier": "bulk", "max_workers": 2, "prompt": "Gather slice"},
                    {"id": "synth", "kind": "agent", "tier": "pro", "idle_timeout_seconds": 480, "prompt": "Synthesize"},
                    {"id": "audit", "kind": "review", "tier": "pro", "forbid_agent": "$prev.agent", "prompt": "Blind review"},
                ],
            }

            # Run 1: Stage 1 parallel shards succeed, Stage 2 synth fails
            r1 = run_workflow_spec(repo_root=repo, spec=spec, home_dir=home, adapters=ads, concurrency_wait_seconds=0.0)
            self.assertFalse(r1["ok"])
            self.assertEqual(sum(1 for a, _, _ in calls if a == "dsh"), 2)

            # Run 2 with --resume-from: Stage 1 parallel shards MUST be skipped (0 new dsh calls!), synth runs on codex (idle=480), audit runs on claude
            calls.clear()
            fail_synth[0] = False
            r2 = run_workflow_spec(repo_root=repo, spec=spec, home_dir=home, resume_from=r1["run_id"], adapters=ads, concurrency_wait_seconds=0.0)
            self.assertTrue(r2["ok"])
            self.assertEqual(sum(1 for a, _, _ in calls if a == "dsh"), 0)
            self.assertEqual(calls[0], ("codex", 900, 480))
            self.assertEqual(calls[1][0], "claude")

            # Verify async oneshot exec preserves timeout_seconds + idle_timeout_seconds + forbid_agents
            calls.clear()
            store = SchedulerStore(home)
            store.add_oneshot(
                job_id="async-heavy", repo_id="demo", title="Heavy",
                run_at_utc="2026-01-01T00:00:00Z",
                payload={"tier": "pro", "prompt": "Deep job", "timeout_seconds": 2400, "idle_timeout_seconds": 540, "forbid_agents": ["codex"]},
            )
            t_res = run_tick(home_dir=home, adapters=ads)
            self.assertEqual(t_res["triggered_count"], 1)
            self.assertEqual(calls, [("claude", 2400, 540)])


if __name__ == "__main__":
    unittest.main()

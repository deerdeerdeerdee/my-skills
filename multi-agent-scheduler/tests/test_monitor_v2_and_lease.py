"""Unit tests for K1 StreamMonitor v2 (4-signal liveness, ping-pong loop, disk/stderr heartbeat, dynamic soft lease, and lock renewal)."""
from __future__ import annotations

import datetime as dt
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from agent_scheduler.adapters import ModelOption, RunRequest, RunResult
from agent_scheduler.executor import exec_single_prompt
from agent_scheduler.monitor import StreamEvent, StreamMonitor, short_args_hash
from agent_scheduler.process import run_process_tree
from agent_scheduler.schema import default_machine_config, default_repo_config, save_machine_config, save_repo_config
from agent_scheduler.store import SchedulerStore


class MonitorV2AndLeaseTests(unittest.TestCase):
    def test_ping_pong_sliding_window_error_rate_drift_and_first_event_grace(self) -> None:
        now = [100.0]

        # 1. First-event grace protects startup latency before first output
        mon_grace = StreamMonitor(
            idle_timeout_seconds=60.0,
            first_event_grace_seconds=180.0,
            clock=lambda: now[0],
        )
        now[0] += 120.0
        self.assertEqual(mon_grace.check_abort(), ("", ""))
        now[0] += 70.0
        r_g, _ = mon_grace.check_abort()
        self.assertEqual(r_g, "stalled")

        # 2. A->B->A->B ping-pong loop detected on 4th appearance within window=10
        mon_pp = StreamMonitor(
            idle_timeout_seconds=120.0,
            window_size=10,
            loop_repeat_threshold=4,
            clock=lambda: now[0],
        )
        h_a = short_args_hash({"file": "a.py"})
        h_b = short_args_hash({"file": "b.py"})
        for step in range(1, 5):
            mon_pp.feed(StreamEvent(kind="tool_call", step=step * 2 - 1, tool="read_file", args_hash=h_a))
            if step < 4:
                self.assertEqual(mon_pp.check_abort(), ("", ""))
            mon_pp.feed(StreamEvent(kind="tool_call", step=step * 2, tool="edit_file", args_hash=h_b))
        r_pp, d_pp = mon_pp.check_abort()
        self.assertEqual(r_pp, "loop_detected")
        self.assertIn("repeated 'read_file'", d_pp)

        # 3. Sliding-window error rate >= 75% over 12 distinct results triggers loop_detected
        mon_er = StreamMonitor(
            idle_timeout_seconds=120.0,
            loop_error_threshold=6,
            error_rate_window=12,
            error_rate_threshold=0.75,
            clock=lambda: now[0],
        )
        for i in range(12):
            mon_er.feed(StreamEvent(kind="tool_call", step=i + 1, tool="fetch", args_hash=short_args_hash({"i": i})))
            # 9 errors, 3 successes (interleaved so consecutive streak stays < 6)
            is_err = (i % 4) != 0
            mon_er.feed(StreamEvent(kind="tool_result", step=i + 1, is_error=is_err))
        r_er, d_er = mon_er.check_abort()
        self.assertEqual(r_er, "loop_detected")
        self.assertIn("75%", d_er)

        # 4. Zero-yield drift when tool steps exceed max_steps_without_output with no disk write
        with tempfile.TemporaryDirectory() as td:
            out_p = Path(td) / "out.json"
            mon_dr = StreamMonitor(
                idle_timeout_seconds=120.0,
                max_steps_without_output=3,
                watch_paths=(out_p,),
                clock=lambda: now[0],
            )
            for i in range(3):
                mon_dr.feed(StreamEvent(kind="tool_call", step=i + 1, tool="search", args_hash=short_args_hash({"q": i})))
            self.assertEqual(mon_dr.check_abort(), ("", ""))
            # Disk write resets zero-yield counter and records forward progress
            out_p.write_text('{"partial":1}', encoding="utf-8")
            self.assertTrue(mon_dr.poll_watch_paths())
            self.assertTrue(mon_dr.has_forward_progress(window_seconds=60.0))
            for i in range(4):
                mon_dr.feed(StreamEvent(kind="tool_call", step=10 + i, tool="search", args_hash=short_args_hash({"q": 10 + i})))
            r_dr, d_dr = mon_dr.check_abort()
            self.assertEqual(r_dr, "zero_yield_drift")
            self.assertIn("zero output growth", d_dr)

    def test_soft_lease_dynamic_extension_stderr_and_disk_heartbeat_vs_true_stall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_file = root / "output.json"

            # 1. Slow healthy child: stays silent on stdout, emits stderr & writes disk -> soft lease (0.8s) extends to finish at ~1.4s!
            healthy_code = (
                "import sys, time, pathlib; "
                "p = pathlib.Path(sys.argv[1]); "
                "time.sleep(0.3); sys.stderr.write('working-1\\n'); sys.stderr.flush(); "
                "p.write_text('{\"step\":1}', encoding='utf-8'); "
                "time.sleep(0.5); sys.stderr.write('working-2\\n'); sys.stderr.flush(); "
                "p.write_text('{\"step\":2,\"done\":true}', encoding='utf-8'); "
                "time.sleep(0.4); print('{\"status\":\"OK\"}', flush=True)"
            )
            mon_ok = StreamMonitor(idle_timeout_seconds=0.9, watch_paths=(out_file,))
            extensions: list[float] = []
            hb_ticks: list[float] = []
            rc, stdout, _, timed_out, elapsed = run_process_tree(
                [sys.executable, "-c", healthy_code, str(out_file)],
                cwd=root,
                timeout_seconds=5.0,
                on_stdout_line=lambda ln: mon_ok.touch("stdout"),
                on_stderr_line=lambda ln: mon_ok.touch("stderr") if ln.strip() else None,
                abort_check=mon_ok.check_abort,
                soft_lease_seconds=0.7,
                lease_extend_seconds=1.5,
                hard_ceiling_seconds=5.0,
                can_extend_lease=lambda: mon_ok.has_forward_progress(window_seconds=2.0),
                on_lease_extend=lambda new_lim: extensions.append(new_lim),
                on_heartbeat_tick=lambda el: hb_ticks.append(el),
                heartbeat_tick_interval=0.35,
                poll_interval_seconds=0.05,
            )
            self.assertEqual(rc, 0)
            self.assertFalse(timed_out)
            self.assertEqual(mon_ok.stop_reason, "")
            self.assertGreaterEqual(len(extensions), 1, f"Expected soft lease extension, elapsed={elapsed:.2f}s")
            self.assertGreaterEqual(len(hb_ticks), 1)
            self.assertIn('"OK"', stdout)

            # 2. True silent hang triggers stalled abort cleanly and terminates child fast
            hang_code = "import time; time.sleep(30)"
            mon_stall = StreamMonitor(idle_timeout_seconds=0.5)
            rc2, _, _, timed_out2, elapsed2 = run_process_tree(
                [sys.executable, "-c", hang_code],
                cwd=root,
                timeout_seconds=10.0,
                on_stdout_line=lambda ln: mon_stall.touch("stdout"),
                on_stderr_line=lambda ln: mon_stall.touch("stderr"),
                abort_check=mon_stall.check_abort,
                poll_interval_seconds=0.05,
            )
            self.assertEqual(rc2, -1)
            self.assertFalse(timed_out2)
            self.assertEqual(mon_stall.stop_reason, "stalled")
            self.assertLess(elapsed2, 3.0)

    def test_store_renew_lock_and_exec_single_prompt_liveness_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, repo = Path(td) / "home", Path(td) / "repo"
            repo.mkdir()
            store = SchedulerStore(home)
            t0 = dt.datetime(2026, 12, 29, 3, 0, tzinfo=dt.timezone.utc)
            self.assertTrue(store.acquire_lock("agent:codex:0", "run-1", ttl_seconds=60, now_utc=t0))
            before = store.list_locks(now_utc=t0)[0]["expires_at_utc"]
            t1 = t0 + dt.timedelta(seconds=45)
            self.assertTrue(store.renew_lock("agent:codex:0", "run-1", ttl_seconds=300, now_utc=t1))
            after = store.list_locks(now_utc=t1)[0]["expires_at_utc"]
            self.assertGreater(after, before)
            self.assertFalse(store.renew_lock("agent:codex:0", "wrong-owner", ttl_seconds=300, now_utc=t1))

            # Verify exec_single_prompt passes liveness policy, forbid_agents, isolated workspace & heartbeat lock renewal
            m = default_machine_config()
            m["repos"]["demo"] = {"path": str(repo), "enabled": True}
            save_machine_config(m, home)
            r = default_repo_config("demo", "Demo")
            r["tiers"] = {
                "review_cross": {
                    "name": "Cross Review",
                    "prompt_hint": "",
                    "steps": [
                        {"agent": "dsh", "model": "m-fast", "effort": "medium", "enabled": True},
                        {"agent": "codex", "model": "m-sol", "effort": "medium", "enabled": True},
                    ],
                }
            }
            save_repo_config(repo, r)

            captured: list[RunRequest] = []

            class _CapAdapter:
                def __init__(self, name: str) -> None:
                    self.name = name

                def resolve_binary(self, override: str = "") -> str:
                    return f"/bin/{self.name}"

                def probe(self, binary_override: str = "") -> dict[str, Any]:
                    return {"agent": self.name, "available": True, "binary": f"/bin/{self.name}"}

                def list_models(self, binary_override: str = "") -> list[ModelOption]:
                    return [ModelOption(id="m-sol", label="Sol", efforts=("medium",))]

                def list_mcps(self, binary_override: str = "") -> list[str]:
                    return []

                def run(self, req: RunRequest, binary_override: str = "") -> RunResult:
                    captured.append(req)
                    if callable(req.on_heartbeat_tick):
                        req.on_heartbeat_tick(60.0)
                    return RunResult(True, '{"verdict":"PASS","score":95}', "cx-1", 0, 0.1)

            ads = {k: _CapAdapter(k) for k in ("dsh", "codex", "claude", "agy")}
            res = exec_single_prompt(
                repo_root=repo,
                tier_name="review_cross",
                prompt_text="Raw prompt only",
                task_id="redteam-test",
                workspace="isolated",
                forbid_agents=["dsh"],
                liveness={
                    "first_event_grace_sec": 90,
                    "heartbeat_timeout_sec": 120,
                    "soft_lease_sec": 240,
                    "lease_extend_sec": 180,
                    "hard_ceiling_sec": 900,
                    "window_size": 10,
                    "window_repeat_limit": 4,
                    "consecutive_error_limit": 5,
                    "max_steps_without_output": 2,
                    "max_cost_usd": 0.5,
                },
                assemble_prompt=False,
                home_dir=home,
                adapters=ads,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["winner"]["agent"], "codex")
            self.assertEqual(res["output_json"]["verdict"], "PASS")
            self.assertEqual(len(captured), 1)
            req = captured[0]
            self.assertEqual(req.prompt, "Raw prompt only")
            self.assertEqual(req.first_event_grace_seconds, 90)
            self.assertEqual(req.idle_timeout_seconds, 120)
            self.assertEqual(req.soft_lease_seconds, 240)
            self.assertEqual(req.lease_extend_seconds, 180)
            self.assertEqual(req.hard_ceiling_seconds, 900)
            self.assertEqual(req.consecutive_error_limit, 5)
            self.assertEqual(req.max_steps_without_output, 2)
            self.assertAlmostEqual(req.max_cost_usd, 0.5)


if __name__ == "__main__":
    unittest.main()

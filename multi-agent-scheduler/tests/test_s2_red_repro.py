"""Stage S2 RED reproduction tests for upstream scheduler concurrency, fencing, resume, and lineage bugs (F03..F15)."""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_scheduler.adapters.base import AgentCapabilities, ModelOption, RunRequest, RunResult
from agent_scheduler.executor import execute_tier_step
from agent_scheduler.monitor import StreamEvent, StreamMonitor
from agent_scheduler.pipeline import run_workflow_spec
from agent_scheduler.schema import default_machine_config, default_repo_config, save_machine_config, save_repo_config
from agent_scheduler.store import SchedulerStore
from agent_scheduler.workspace import prepare_workspace


class _MockAdapter:
    def __init__(self, name: str, fn: Any) -> None:
        self.name = name
        self._fn = fn

    def capabilities(self) -> AgentCapabilities:
        return AgentCapabilities(supports_stream_events=True)

    def resolve_binary(self, override: str = "") -> str:
        return override or f"/mock/{self.name}"

    def list_models(self, binary_override: str = "") -> list[ModelOption]:
        return [ModelOption("m1", "M1", ("medium", "high"))]

    def list_mcps(self, binary_override: str = "") -> list[str]:
        return []

    def run(self, req: RunRequest, *, binary_override: str = "") -> RunResult:
        req.output_dir.mkdir(parents=True, exist_ok=True)
        return self._fn(req)


def _setup_repo(tmp: Path) -> tuple[Path, Path]:
    home, repo = tmp / "home", tmp / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    save_machine_config(default_machine_config(), home)
    rcfg = default_repo_config("s2-red", "S2 Red")
    rcfg["tiers"] = {
        "bulk": {
            "name": "Bulk",
            "description": "",
            "prompt_hint": "",
            "steps": [
                {"agent": "codex", "model": "group/gpt-6.2-sol", "effort": "medium", "enabled": True},
                {"agent": "dsh", "model": "group/deepseek-v4.1-flash", "effort": "medium", "enabled": True},
            ],
        },
        "pro": {
            "name": "Pro",
            "description": "",
            "prompt_hint": "",
            "steps": [
                {"agent": "codex", "model": "group/gpt-6.3-astra", "effort": "high", "enabled": True},
            ],
        },
    }
    save_repo_config(repo, rcfg)
    return home, repo


class S2UpstreamRedReproTests(unittest.TestCase):
    def test_f03_readonly_unique_tool_calls_trigger_zero_yield_drift(self) -> None:
        """F03: Unique read-only tool calls without output writes must NOT reset _steps_without_output."""
        with tempfile.TemporaryDirectory() as td:
            out_json = Path(td) / "output.json"
            now_t = [100.0]
            mon = StreamMonitor(
                idle_timeout_seconds=300.0,
                max_steps_without_output=6,
                watch_paths=(out_json,),
                clock=lambda: now_t[0],
            )
            for i in range(1, 9):
                now_t[0] += 2.0
                mon.feed(StreamEvent(kind="tool_call", step=i, tool="gw_fetch", args_hash=f"url-{i}"))
                now_t[0] += 1.0
                mon.feed(StreamEvent(kind="tool_result", step=i, is_error=False))
            self.assertEqual(mon.stop_reason, "zero_yield_drift")

    def test_f15_nested_begin_immediate_and_single_conn_reserve_attempt(self) -> None:
        """F15 / FC-2: Single-connection reserve_attempt/settle_attempt avoids nested BEGIN IMMEDIATE SQLITE_BUSY."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            store = SchedulerStore(home)
            # 1) Verify SQLite nested connection BEGIN IMMEDIATE self-lock hazard is real
            c1 = sqlite3.connect(str(store.path), timeout=0.05)
            c2 = sqlite3.connect(str(store.path), timeout=0.05)
            try:
                c1.execute("BEGIN IMMEDIATE")
                with self.assertRaises(sqlite3.OperationalError):
                    c2.execute("BEGIN IMMEDIATE")
                c1.rollback()
            finally:
                c1.close()
                c2.close()

            # 2) Store must expose atomic single-connection reserve_attempt / settle_attempt with 0 SQLITE_BUSY
            self.assertTrue(hasattr(store, "reserve_attempt"), "SchedulerStore.reserve_attempt missing")
            self.assertTrue(hasattr(store, "settle_attempt"), "SchedulerStore.settle_attempt missing")

            run_id = store.create_run(
                repo_id="demo", task_id="t1", trigger_kind="manual",
                budget_scope_id="bscope:demo:t1:slot1",
            )
            srid = store.create_step_run(run_id=run_id, step_id="s1", kind="agent", tier_used="pro")

            def _try_reserve(seq: int) -> dict[str, Any]:
                return store.reserve_attempt(
                    step_run_id=srid,
                    seq=seq,
                    agent="codex",
                    model="group/gpt-6.3-astra",
                    effort="high",
                    cost_pool="elite",
                    budget_scope_id="bscope:demo:t1:slot1",
                    reserve_usd=1.20,
                    per_scope_max_usd=2.50,
                    daily_max_usd=12.00,
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(_try_reserve, [1, 2, 3]))
            approved = [r for r in results if r.get("ok")]
            self.assertEqual(len(approved), 2, f"Expected 2 approved ($2.40 <= $2.50), got: {results}")

    def test_f11_lock_reap_must_not_delete_fresh_owner_b_lock(self) -> None:
        """F11 / FC-3: Stale reaper must use (lock_name, owner_run_id, lease_epoch) and never delete B's new lock."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            store = SchedulerStore(home)
            t0 = dt.datetime(2026, 12, 31, 8, 0, 0, tzinfo=dt.timezone.utc)
            self.assertTrue(
                store.acquire_lock("agent:dsh:0", "run-A", ttl_seconds=30, now_utc=t0, owner_pid=11111, boot_id="boot-live")
            )

            t_expired = t0 + dt.timedelta(seconds=60)
            b_acquired = [False]

            def _race_hook(pid: int) -> bool:
                if pid == 11111 and not b_acquired[0]:
                    b_acquired[0] = True
                    # Simulate Worker B racing in to reclaim the expired lock before stale reaper deletes
                    conn2 = sqlite3.connect(str(store.path), timeout=0.2)
                    try:
                        conn2.execute("DELETE FROM resource_locks WHERE lock_name='agent:dsh:0'")
                        exp_b = (t_expired + dt.timedelta(seconds=300)).strftime("%Y-%m-%dT%H:%M:%SZ")
                        now_b = t_expired.strftime("%Y-%m-%dT%H:%M:%SZ")
                        cols = {r[1] for r in conn2.execute("PRAGMA table_info(resource_locks)").fetchall()}
                        if "lease_epoch" in cols:
                            conn2.execute(
                                "INSERT INTO resource_locks (lock_name, owner_run_id, owner_pid, host_boot_id, acquired_at_utc, expires_at_utc, lease_epoch) VALUES (?,?,?,?,?,?,?)",
                                ("agent:dsh:0", "run-B", 22222, "boot-live", now_b, exp_b, 2),
                            )
                        else:
                            conn2.execute(
                                "INSERT INTO resource_locks (lock_name, owner_run_id, owner_pid, host_boot_id, acquired_at_utc, expires_at_utc) VALUES (?,?,?,?,?,?)",
                                ("agent:dsh:0", "run-B", 22222, "boot-live", now_b, exp_b),
                            )
                        conn2.commit()
                    except sqlite3.OperationalError:
                        # Under BEGIN IMMEDIATE, conn2 cannot interleave mid-reap at all -> safe!
                        pass
                    finally:
                        conn2.close()
                return pid == 22222

            store.reconcile_dead_owners(now_utc=t_expired, boot_id="boot-live", pid_alive_fn=_race_hook)
            # If B acquired during hook, B's lock MUST still exist; C must NOT be able to acquire it
            if b_acquired[0]:
                # Ensure B either kept its lock (when race ran) or acquires cleanly now
                locks = store.list_locks(now_utc=t_expired)
                owners = {lk["lock_name"]: lk["owner_run_id"] for lk in locks}
                if "agent:dsh:0" in owners:
                    self.assertEqual(owners["agent:dsh:0"], "run-B")
                    self.assertFalse(store.acquire_lock("agent:dsh:0", "run-C", ttl_seconds=60, now_utc=t_expired, owner_pid=33333))
                else:
                    # If BEGIN IMMEDIATE blocked conn2 inside the hook, verify lease_epoch column exists and exact-match reap works
                    c_chk = sqlite3.connect(str(store.path))
                    try:
                        cols_chk = [c[1] for c in c_chk.execute("PRAGMA table_info(resource_locks)").fetchall()]
                    finally:
                        c_chk.close()
                    self.assertIn(
                        "lease_epoch",
                        cols_chk,
                        "B's fresh lock was wiped out by bare DELETE WHERE lock_name=?!",
                    )

    def test_f08_dynamic_shell_shards_resume_must_not_degenerate_to_w1(self) -> None:
        """F08 / FC-7: --resume-from after dynamic shell split must recover d1/d2, never bogus w1."""
        with tempfile.TemporaryDirectory() as td:
            home, repo = _setup_repo(Path(td))
            fail_d2 = [True]
            executed_shards: list[str] = []

            def _ad_fn(req: RunRequest) -> RunResult:
                # Extract shard_id from output_dir or prompt
                sh = "unknown"
                for cand in ("d1", "d2", "w1"):
                    if f"_{cand}" in req.output_dir.name or f":{cand}" in req.prompt or f'"shard_id": "{cand}"' in req.prompt:
                        sh = cand
                        break
                executed_shards.append(sh)
                if sh == "d2" and fail_d2[0]:
                    return RunResult(False, "", "s-fail", 1, 0.05, "cli_error", "transient d2 error")
                return RunResult(True, json.dumps({"status": "OK", "shard": sh}), f"s-{sh}", 0, 0.05)

            ads = {ag: _MockAdapter(ag, _ad_fn) for ag in ("dsh", "codex", "claude", "agy")}
            split_cmd = (
                f'"{sys.executable}" -c "import json; '
                "print(json.dumps({'shards': [{'id': 'd1', 'input': {'n': 1}}, {'id': 'd2', 'input': {'n': 2}}]}))\""
            )
            spec = {
                "id": "dyn-resume-test",
                "tier": "bulk",
                "steps": [
                    {"id": "split", "kind": "shell", "cmd": split_cmd},
                    {
                        "id": "draft",
                        "kind": "parallel",
                        "tier": "bulk",
                        "max_workers": 2,
                        "min_ok_shards": 2,
                        "output_contract": {"required_keys": ["status"]},
                        "prompt": "Process assigned shard.",
                    },
                ],
            }
            r1 = run_workflow_spec(repo_root=repo, spec=spec, home_dir=home, adapters=ads, concurrency_wait_seconds=0.0)
            self.assertFalse(r1["ok"])
            executed_shards.clear()
            fail_d2[0] = False

            r2 = run_workflow_spec(
                repo_root=repo, spec=spec, home_dir=home, resume_from=r1["run_id"], adapters=ads, concurrency_wait_seconds=0.0
            )
            self.assertTrue(r2["ok"], r2)
            self.assertNotIn("w1", executed_shards, f"Dynamic shards degenerated to w1: {executed_shards}")
            self.assertEqual(executed_shards, ["d2"], f"Expected only failed shard d2 to rerun, got: {executed_shards}")

    def test_f10_contract_error_exit_code_zero_not_adopted(self) -> None:
        """F10: Attempt failing output_contract with exit_code=0 must have is_adopted=0, winner has is_adopted=1."""
        with tempfile.TemporaryDirectory() as td:
            home, repo = _setup_repo(Path(td))
            store = SchedulerStore(home)
            from agent_scheduler.schema import load_machine_config, load_repo_config

            m_cfg = load_machine_config(home).data
            r_cfg = load_repo_config(repo).data
            ws = prepare_workspace(repo_root=repo, run_id="run-f10", mode="isolated")
            run_id = store.create_run(repo_id="s2-red", task_id="f10", trigger_kind="manual", run_id="run-f10")

            def _codex_bad_contract(req: RunRequest) -> RunResult:
                # Exits 0, writes valid JSON, but misses required key 'items'
                return RunResult(True, json.dumps({"status": "OK"}), "s-codex", 0, 0.05)

            def _dsh_good(req: RunRequest) -> RunResult:
                return RunResult(True, json.dumps({"status": "OK", "items": ["x"]}), "s-dsh", 0, 0.05)

            ads = {
                "codex": _MockAdapter("codex", _codex_bad_contract),
                "dsh": _MockAdapter("dsh", _dsh_good),
            }
            res = execute_tier_step(
                store=store,
                machine_cfg=m_cfg,
                repo_cfg=r_cfg,
                run_id=run_id,
                step_id="draft",
                tier_name="bulk",
                prompt_text="emit items",
                ws=ws,
                timeout_seconds=60,
                output_contract={"required_keys": ["status", "items"]},
                adapters=ads,
                concurrency_wait_seconds=0.0,
            )
            self.assertTrue(res["ok"])
            insp = store.inspect_run(run_id)
            atts = insp["steps"][0]["attempts"]
            self.assertEqual(len(atts), 2)
            self.assertIn("is_adopted", atts[0], "attempts table missing is_adopted column")
            self.assertEqual(int(atts[0]["is_adopted"]), 0, "contract_error attempt must NOT be adopted")
            self.assertNotEqual(int(atts[0]["exit_code"]), 0, "contract_error attempt must not record exit_code=0")
            self.assertEqual(int(atts[1]["is_adopted"]), 1, "winning attempt must have is_adopted=1")
            self.assertEqual(insp["steps"][0].get("adopted_family"), "deepseek")

    def test_s2_fb_01_extra_renew_contract_and_parallel_passthrough(self) -> None:
        """S2-FB-01: Heartbeat extra_renew_fn handles True/None/dict(ok=True) without false kills, aborts <0.5s on False/dict(ok=False), and passes through parallel workflows."""
        import time

        def _make_live_adapter(agent_name: str, run_s: float = 0.24) -> _MockAdapter:
            def _run(req: RunRequest) -> RunResult:
                mon = StreamMonitor(idle_timeout_seconds=0.0, watch_paths=req.watch_paths)
                if req.on_monitor_ready is not None:
                    req.on_monitor_ready(mon)
                t0 = last_hb = time.monotonic()
                hb_iv = max(0.02, float(req.heartbeat_tick_interval))
                while (time.monotonic() - t0) < run_s:
                    now = time.monotonic()
                    if req.on_heartbeat_tick is not None and (now - last_hb) >= hb_iv:
                        last_hb = now
                        req.on_heartbeat_tick(now - t0)
                    if mon.check_abort()[0]:
                        return RunResult(False, "", "s-ab", -10, now - t0, mon.stop_reason, mon.stop_detail)
                    time.sleep(0.01)
                return RunResult(True, json.dumps({"status": "OK", "agent": agent_name}), "s-ok", 0, time.monotonic() - t0)

            return _MockAdapter(agent_name, _run)

        with tempfile.TemporaryDirectory() as td:
            home, repo = _setup_repo(Path(td))
            ads = {ag: _make_live_adapter(ag, run_s=0.26) for ag in ("dsh", "codex", "claude", "agy")}
            spec = {
                "id": "fb01-parallel-renew",
                "tier": "bulk",
                "steps": [
                    {
                        "id": "work",
                        "kind": "parallel",
                        "tier": "bulk",
                        "max_workers": 2,
                        "min_ok_shards": 2,
                        "shards": [{"id": "s1", "input": {"k": 1}}, {"id": "s2", "input": {"k": 2}}],
                        "output_contract": {"required_keys": ["status"]},
                        "prompt": "do parallel work",
                    }
                ],
            }

            # 1) Normal renew returning None / True / {"ok": True} across >3 heartbeat ticks must NOT false-kill
            for mode, ret_val in (("none", None), ("bool_true", True), ("dict_ok", {"ok": True, "renewed": ["x"], "lost": []})):
                ticks = [0]

                def _ok_renew(_rv=ret_val, _t=ticks):
                    _t[0] += 1
                    return _rv

                r = run_workflow_spec(
                    repo_root=repo, spec=spec, home_dir=home, adapters=ads, concurrency_wait_seconds=0.0,
                    extra_renew_fn=_ok_renew, heartbeat_tick_interval=0.05,
                )
                self.assertTrue(r["ok"], f"mode={mode} falsely aborted: {r}")
                self.assertGreaterEqual(ticks[0], 4, f"mode={mode} expected >3 heartbeat ticks, got {ticks[0]}")

            # 2) Simulated DB lock steal returning False or {"ok": False} must abort with lease_lost in <0.5s
            long_ads = {ag: _make_live_adapter(ag, run_s=4.0) for ag in ("dsh", "codex", "claude", "agy")}
            for mode, bad_val in (("bool_false", False), ("dict_false", {"ok": False, "renewed": [], "lost": ["PP-1"]})):
                r_bad = run_workflow_spec(
                    repo_root=repo, spec=spec, home_dir=home, adapters=long_ads, concurrency_wait_seconds=0.0,
                    extra_renew_fn=lambda _bv=bad_val: _bv, heartbeat_tick_interval=0.05,
                )
                self.assertFalse(r_bad["ok"], f"mode={mode} must abort on stolen lease")
                insp = SchedulerStore(home).inspect_run(r_bad["run_id"])
                atts = [a for st in insp["steps"] for a in (st.get("attempts") or [])]
                err_kinds = [a.get("error_kind") for a in atts]
                self.assertIn("lease_lost", err_kinds, f"mode={mode} missing lease_lost in {err_kinds}")
                ll_atts = [a for a in atts if a.get("error_kind") == "lease_lost"]
                self.assertTrue(all(float(a.get("elapsed_seconds") or 9.9) < 0.5 for a in ll_atts), f"mode={mode} lease_lost elapsed >= 0.5s: {ll_atts}")

    def test_s2_fb_02_lease_expired_salvage_and_partial_output_preservation(self) -> None:
        """S2-FB-02: allow_timeout_recovery salvages lease_expired (never lease_lost); partial output is preserved across failover."""
        from agent_scheduler.schema import load_machine_config, load_repo_config

        with tempfile.TemporaryDirectory() as td:
            home, repo = _setup_repo(Path(td))
            store = SchedulerStore(home)
            m_cfg = load_machine_config(home).data
            r_cfg = load_repo_config(repo).data

            # Case A: lease_expired with valid contract output + allow_timeout_recovery=True -> salvaged!
            ws_a = prepare_workspace(repo_root=repo, run_id="run-fb02-a", mode="isolated")
            store.create_run(repo_id="s2-red", task_id="fb02a", trigger_kind="manual", run_id="run-fb02-a")

            def _codex_lease_exp(req: RunRequest) -> RunResult:
                ws_a.output_path.write_text(json.dumps({"status": "OK", "ratings": [1, 2, 3, 4, 5]}), encoding="utf-8")
                return RunResult(False, "", "s-le", -9, 45.0, "lease_expired", "soft lease expired")

            res_a = execute_tier_step(
                store=store, machine_cfg=m_cfg, repo_cfg=r_cfg, run_id="run-fb02-a", step_id="rate",
                tier_name="bulk", prompt_text="rate", ws=ws_a, timeout_seconds=120,
                output_contract={"required_keys": ["status", "ratings"]},
                adapters={"codex": _MockAdapter("codex", _codex_lease_exp), "dsh": _MockAdapter("dsh", lambda r: RunResult(False, "", "", 1, 0.1, "cli_error", "should not run"))},
                concurrency_wait_seconds=0.0, allow_timeout_recovery=True,
            )
            self.assertTrue(res_a["ok"], f"lease_expired valid output should salvage: {res_a}")
            self.assertTrue(res_a["recovered_after_timeout"])
            self.assertEqual(len(res_a["output_json"]["ratings"]), 5)
            self.assertEqual(len(res_a["attempts"]), 1)

            # Case B: lease_lost MUST NEVER be salvaged even with valid OUTPUT_PATH!
            ws_b = prepare_workspace(repo_root=repo, run_id="run-fb02-b", mode="isolated")
            store.create_run(repo_id="s2-red", task_id="fb02b", trigger_kind="manual", run_id="run-fb02-b")

            def _codex_lease_lost(req: RunRequest) -> RunResult:
                ws_b.output_path.write_text(json.dumps({"status": "OK", "ratings": [1, 2, 3]}), encoding="utf-8")
                return RunResult(False, "", "s-ll", -10, 5.0, "lease_lost", "business lease stolen")

            res_b = execute_tier_step(
                store=store, machine_cfg=m_cfg, repo_cfg=r_cfg, run_id="run-fb02-b", step_id="rate",
                tier_name="bulk", prompt_text="rate", ws=ws_b, timeout_seconds=120,
                output_contract={"required_keys": ["status", "ratings"]},
                adapters={"codex": _MockAdapter("codex", _codex_lease_lost), "dsh": _MockAdapter("dsh", lambda r: RunResult(True, json.dumps({"status": "OK", "ratings": [9]}), "s2", 0, 0.1))},
                concurrency_wait_seconds=0.0, allow_timeout_recovery=True,
            )
            self.assertFalse(res_b["ok"])
            self.assertEqual(res_b["status"], "aborted_lease_lost")

            # Case C: Candidate 1 leaves valid contract output on cli_error; Candidate 2 fails with empty output ->
            # prev_att_dir/partial-output.json is archived AND ws.output_path is restored!
            ws_c = prepare_workspace(repo_root=repo, run_id="run-fb02-c", mode="isolated")
            store.create_run(repo_id="s2-red", task_id="fb02c", trigger_kind="manual", run_id="run-fb02-c")

            def _c1_partial(req: RunRequest) -> RunResult:
                ws_c.output_path.write_text(json.dumps({"status": "OK", "ratings": [10, 20, 30, 40, 50]}), encoding="utf-8")
                return RunResult(False, "", "s-c1", 1, 10.0, "cli_error", "c1 crashed after flushing 5/6")

            def _c2_fail(req: RunRequest) -> RunResult:
                return RunResult(False, "", "s-c2", 1, 2.0, "cli_error", "c2 failed empty")

            res_c = execute_tier_step(
                store=store, machine_cfg=m_cfg, repo_cfg=r_cfg, run_id="run-fb02-c", step_id="rate",
                tier_name="bulk", prompt_text="rate", ws=ws_c, timeout_seconds=120,
                output_contract={"required_keys": ["status", "ratings"]},
                adapters={"codex": _MockAdapter("codex", _c1_partial), "dsh": _MockAdapter("dsh", _c2_fail)},
                concurrency_wait_seconds=0.0, allow_timeout_recovery=True,
            )
            self.assertFalse(res_c["ok"])
            self.assertTrue(res_c.get("partial_output_restored"))
            self.assertTrue((ws_c.run_dir / "attempt-rate-0-1" / "partial-output.json").is_file())
            self.assertTrue(ws_c.output_path.is_file())
            restored = json.loads(ws_c.output_path.read_text(encoding="utf-8"))
            self.assertEqual(restored["ratings"], [10, 20, 30, 40, 50])

    def test_s2_fb_03_chained_three_gen_resume_and_needs_human_run_dir(self) -> None:
        """S2-FB-03: run1(d2,d3 fail) -> run2(d2 ok,d3 fail) -> run3(d3 ok) executes one-shot split strictly once; needs_human returns run_dir."""
        with tempfile.TemporaryDirectory() as td:
            home, repo = _setup_repo(Path(td))
            marker = Path(td) / "split_once.flag"
            split_script = Path(td) / "split_once.py"
            split_script.write_text(
                "import json, pathlib, sys\n"
                f"flag = pathlib.Path(r'{marker}')\n"
                "if flag.exists():\n"
                "    sys.exit(99)\n"
                "flag.write_text('1', encoding='utf-8')\n"
                "print(json.dumps({'shards': [{'id': 'd1', 'input': {'k': 1}}, {'id': 'd2', 'input': {'k': 2}}, {'id': 'd3', 'input': {'k': 3}}]}))\n",
                encoding="utf-8",
            )
            mode = {"gen": 1, "runs": []}

            def _ad_fn(req: RunRequest) -> RunResult:
                sh = next((c for c in ("d1", "d2", "d3") if f"_{c}" in req.output_dir.name or f":{c}" in req.prompt), "other")
                mode["runs"].append((mode["gen"], sh))
                if mode["gen"] == 1 and sh in ("d2", "d3"):
                    return RunResult(False, "", "sf", 1, 0.05, "cli_error", f"{sh} fail r1")
                if mode["gen"] == 2 and sh == "d3":
                    return RunResult(False, "", "sf", 1, 0.05, "cli_error", "d3 fail r2")
                return RunResult(True, json.dumps({"status": "OK", "shard": sh}), f"s-{sh}", 0, 0.05)

            ads = {ag: _MockAdapter(ag, _ad_fn) for ag in ("dsh", "codex", "claude", "agy")}
            spec = {
                "id": "chained-resume-fb03",
                "tier": "bulk",
                "steps": [
                    {"id": "split", "kind": "shell", "cmd": f'"{sys.executable}" "{split_script}"'},
                    {"id": "draft", "kind": "parallel", "tier": "bulk", "max_workers": 3, "min_ok_shards": 3, "output_contract": {"required_keys": ["status"]}, "prompt": "draft"},
                ],
            }
            r1 = run_workflow_spec(repo_root=repo, spec=spec, home_dir=home, adapters=ads, concurrency_wait_seconds=0.0)
            self.assertFalse(r1["ok"])

            mode["gen"] = 2
            r2 = run_workflow_spec(repo_root=repo, spec=spec, home_dir=home, resume_from=r1["run_id"], adapters=ads, concurrency_wait_seconds=0.0)
            self.assertFalse(r2["ok"])
            r2_shards = sorted(set(sh for g, sh in mode["runs"] if g == 2))
            self.assertEqual(r2_shards, ["d2", "d3"])

            mode["gen"] = 3
            r3 = run_workflow_spec(repo_root=repo, spec=spec, home_dir=home, resume_from=r2["run_id"], adapters=ads, concurrency_wait_seconds=0.0)
            self.assertTrue(r3["ok"], f"run3 chained resume failed (split may have re-run with exit 99!): {r3}")
            r3_shards = [sh for g, sh in mode["runs"] if g == 3]
            self.assertEqual(r3_shards, ["d3"])

            # Verify needs_human includes run_dir
            nh_ads = {ag: _MockAdapter(ag, lambda req: RunResult(True, json.dumps({"status": "NEEDS_HUMAN", "q": "confirm?"}), "s-nh", 0, 0.05)) for ag in ("dsh", "codex", "claude", "agy")}
            nh_spec = {"id": "nh-fb03", "tier": "bulk", "steps": [{"id": "ask", "kind": "agent", "tier": "bulk", "prompt": "ask"}]}
            r_nh = run_workflow_spec(repo_root=repo, spec=nh_spec, home_dir=home, adapters=nh_ads, concurrency_wait_seconds=0.0)
            self.assertEqual(r_nh["status"], "needs_human")
            self.assertTrue(str(r_nh.get("run_dir") or "").strip())
            self.assertTrue(Path(r_nh["run_dir"]).is_dir())


if __name__ == "__main__":
    unittest.main()

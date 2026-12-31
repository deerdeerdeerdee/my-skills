"""Parallel shard execution engine with per-shard lineage locking, resume fingerprinting, and family tracking."""
from __future__ import annotations

import concurrent.futures
import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .adapters import AgentAdapter
from .executor import execute_tier_step
from .plan import compute_step_input_fingerprint, save_workflow_plan, sha256_file
from .prompt_builder import build_prompt
from .store import SchedulerStore
from .workflow import build_parallel_merge
from .workspace import RunWorkspace, prepare_shard_workspace


def run_parallel_step(
    *,
    step: dict[str, Any],
    sid: str,
    step_prompt_raw: str,
    shards: list[dict[str, Any]],
    store: SchedulerStore,
    m_cfg: dict[str, Any],
    r_cfg: dict[str, Any],
    ws: RunWorkspace,
    run_id: str,
    lineage_root: str,
    default_tier: str,
    preload_skills: list[str],
    step_ctx_files: list[str],
    step_req_mcps: list[str],
    step_in_map: dict[str, str],
    ctx_vars: dict[str, Any],
    ctx_md: str,
    timeout_s: int,
    step_idle_s: int | None,
    step_recover: bool,
    step_liveness: dict[str, Any] | None,
    step_watch_paths: list[Path],
    step_max_cost_usd: float,
    step_allow_elite: bool | None,
    bscope: str,
    eff_priority: str,
    eff_deadline: Any,
    tz_name: str,
    up_hashes: dict[str, str],
    cur_fp: str,
    prior_steps: dict[str, dict[str, Any]],
    prior_plan_steps: dict[str, Any],
    plan: dict[str, Any],
    acquired_locks: list[tuple[str, int]],
    adapter_map: dict[str, AgentAdapter],
    concurrency_wait_seconds: float | None,
    now_utc: Any,
    extra_renew_fn: Callable[[], Any] | None = None,
    heartbeat_tick_interval: float = 60.0,
    adopted_from_prior: Callable[[dict[str, Any]], tuple[str, str]],
    step_liveness_opts: Callable[..., tuple[dict[str, Any] | None, list[Path], float]],
    snapshot_step: Callable[..., Path | None],
    step_outputs: dict[str, Path],
    t0: float,
) -> dict[str, Any]:
    step_tier = str(step.get("tier") or default_tier)
    max_workers = max(1, int(step.get("max_workers") or 3))
    items = step.get("shards") or shards or [{"id": "w1", "input": {}}]
    default_sh_mode = str(step.get("workspace") or "repo")
    prog_lock, prog_state = threading.Lock(), {"done": 0, "active": 0, "total": len(items)}

    def _emit_par_prog() -> None:
        with prog_lock:
            txt = f"并发 {sid}：已完成 {prog_state['done']}/{prog_state['total']} · 运行中 {prog_state['active']} 路"
        try:
            store.update_run_progress(run_id, txt)
        except Exception:
            pass

    def _run_shard(idx_item: tuple[int, dict[str, Any]]) -> dict[str, Any]:
        idx, sh = idx_item
        sh_id = str(sh.get("id") or f"w{idx}")
        sh_key = f"{sid}:{sh_id}"
        sh_ws = prepare_shard_workspace(
            parent_ws=ws, step_id=sid, shard_id=sh_id,
            mode=str(sh.get("workspace") or default_sh_mode), input_data=sh.get("input", sh),
        )
        sh_tier = str(sh.get("tier") or step_tier)
        sh_fp = compute_step_input_fingerprint(
            step={"id": sh_key, "tier": sh_tier, "input": sh.get("input", sh)},
            prompt_text=step_prompt_raw, upstream_hashes=up_hashes,
        )
        sh_prior_meta = prior_plan_steps.get(sh_key) if isinstance(prior_plan_steps.get(sh_key), dict) else {}
        sh_prior_fp = str(sh_prior_meta.get("input_fingerprint") or (prior_steps.get(sh_key) or {}).get("input_fingerprint") or "")
        if sh_key in prior_steps and (not sh_prior_fp or sh_prior_fp == sh_fp):
            p_out = Path(str(prior_steps[sh_key].get("output_path") or ""))
            if p_out.is_file():
                try:
                    parsed_prev = json.loads(p_out.read_text(encoding="utf-8-sig"))
                    sh_ws.output_path.write_bytes(p_out.read_bytes())
                    ag_p, fam_p = adopted_from_prior(prior_steps[sh_key])
                    sh_sha = str(prior_steps[sh_key].get("output_sha256") or sha256_file(sh_ws.output_path))
                    srid_r = store.create_step_run(
                        run_id=run_id, step_id=sh_key, kind="parallel",
                        tier_used=str(prior_steps[sh_key].get("tier_used") or sh_tier),
                        input_fingerprint=sh_fp, now_utc=now_utc,
                    )
                    store.finish_step_run(
                        srid_r, status="succeeded", output_path=str(sh_ws.output_path),
                        adopted_family=fam_p, output_sha256=sh_sha, elapsed_seconds=0.0, now_utc=now_utc,
                    )
                    with prog_lock:
                        prog_state["done"] += 1
                    _emit_par_prog()
                    return {
                        "shard_id": sh_id, "ok": True, "resumed": True, "output_path": str(sh_ws.output_path),
                        "output": parsed_prev, "error": "", "winner_agent": ag_p, "adopted_family": fam_p,
                        "output_sha256": sh_sha, "input_fingerprint": sh_fp,
                    }
                except Exception:
                    pass

        sh_lock = f"shard_exec:{lineage_root}:{sid}:{sh_id}"
        sh_ep = store.acquire_lock_lease(sh_lock, f"{run_id}:{sh_key}", ttl_seconds=max(300, timeout_s + 120), now_utc=now_utc)
        if sh_ep <= 0:
            return {"shard_id": sh_id, "ok": False, "output_path": str(sh_ws.output_path), "output": None, "error": f"SHARD_ALREADY_IN_PROGRESS: {sh_key}"}
        try:
            sh_to = int(sh.get("timeout_seconds") or step.get("timeout_seconds") or timeout_s)
            sh_idle = int(sh["idle_timeout_seconds"]) if isinstance(sh.get("idle_timeout_seconds"), int) else step_idle_s
            sh_skills = list(sh.get("preload_skills") if sh.get("preload_skills") is not None else (step.get("preload_skills") or preload_skills))
            sh_mcps = list(sh.get("required_mcps") if sh.get("required_mcps") is not None else step_req_mcps)
            sh_liveness, sh_watch, sh_max_cost = step_liveness_opts(sh, step_liveness, step_watch_paths, step_max_cost_usd, sh_ws.output_path)
            tier_hint = str(((r_cfg.get("tiers") or {}).get(sh_tier) or {}).get("prompt_hint") or "")
            p_txt = build_prompt(
                base_prompt=step_prompt_raw, ws=sh_ws, tier_prompt_hint=tier_hint, preload_skills=sh_skills,
                context_files=step_ctx_files, output_contract=step.get("output_contract"), execution_mode="parallel",
                step_inputs=step_in_map, role_hint=str(sh.get("role_hint") or ""),
                dynamic_vars={**ctx_vars, "shard_id": sh_id}, dynamic_context_md=ctx_md,
                timeout_seconds=sh_to, now_utc=now_utc, timezone_name=tz_name,
            )
            with prog_lock:
                prog_state["active"] += 1
            _emit_par_prog()
            try:
                res = execute_tier_step(
                    store=store, machine_cfg=m_cfg, repo_cfg=r_cfg, run_id=run_id, step_id=sh_key,
                    tier_name=sh_tier, prompt_text=p_txt, ws=sh_ws, timeout_seconds=sh_to, required_mcps=sh_mcps,
                    output_contract=step.get("output_contract"), adapters=adapter_map,
                    concurrency_wait_seconds=concurrency_wait_seconds, kind="parallel",
                    allow_timeout_recovery=step_recover, idle_timeout_seconds=sh_idle,
                    liveness=sh_liveness, watch_paths=sh_watch, max_cost_usd=sh_max_cost,
                    renew_lock_leases=acquired_locks, extra_renew_fn=extra_renew_fn,
                    heartbeat_tick_interval=heartbeat_tick_interval, allow_elite=step_allow_elite,
                    budget_scope_id=bscope, priority=eff_priority, parent_deadline_utc=eff_deadline,
                    input_fingerprint=sh_fp, progress_callback=lambda _: _emit_par_prog(), now_utc=now_utc,
                )
            finally:
                with prog_lock:
                    prog_state["active"] = max(0, prog_state["active"] - 1)
                    prog_state["done"] += 1
                _emit_par_prog()
            win = res.get("winner") or {}
            return {
                "shard_id": sh_id, "ok": res["ok"], "output_path": str(sh_ws.output_path),
                "output": res.get("output_json"), "error": res.get("error", ""),
                "winner_agent": str(win.get("agent") or ""), "adopted_family": str(win.get("family") or ""),
                "output_sha256": str(res.get("output_sha256") or sha256_file(sh_ws.output_path)),
                "input_fingerprint": sh_fp,
            }
        finally:
            store.release_lock(sh_lock, f"{run_id}:{sh_key}", lease_epoch=sh_ep)

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(items))) as pool:
        shard_results = list(pool.map(_run_shard, enumerate(items, 1)))
    for sr in shard_results:
        if sr.get("ok"):
            plan["steps"][f"{sid}:{sr['shard_id']}"] = {
                "input_fingerprint": sr.get("input_fingerprint", ""),
                "output_sha256": sr.get("output_sha256", ""),
                "adopted_families": [sr["adopted_family"]] if sr.get("adopted_family") else [],
            }
    min_ok = max(1, int(step.get("min_ok_shards") or 1))
    merged_obj = build_parallel_merge(shard_results, min_ok=min_ok)
    ws.output_path.write_text(json.dumps(merged_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    snap = snapshot_step(ws, sid, step_outputs, src_path=ws.output_path)
    par_fams = sorted({str(r.get("adopted_family") or "") for r in shard_results if r.get("ok") and r.get("adopted_family")})
    par_ags = [str(r.get("winner_agent") or "") for r in shard_results if r.get("ok") and r.get("winner_agent")]
    save_workflow_plan(ws.run_dir, plan)
    if merged_obj["ok_shards"] < min_ok:
        err = " | ".join(f"{r['shard_id']}: {r['error']}" for r in shard_results if not r["ok"])
        return {"ok": False, "error": err}
    out_sha = sha256_file(snap or ws.output_path)
    srid_p = store.create_step_run(run_id=run_id, step_id=sid, kind="parallel", tier_used=step_tier, input_fingerprint=cur_fp, now_utc=now_utc)
    store.finish_step_run(srid_p, status="succeeded", output_path=str(snap or ws.output_path), adopted_family=",".join(par_fams), output_sha256=out_sha, elapsed_seconds=time.monotonic() - t0, now_utc=now_utc)
    plan["steps"][sid] = {"input_fingerprint": cur_fp, "output_sha256": out_sha, "adopted_families": par_fams}
    save_workflow_plan(ws.run_dir, plan)
    return {
        "ok": True, "output_sha256": out_sha, "adopted_families": par_fams,
        "last_agent_winner": par_ags[-1] if par_ags else "",
        "summary": {"step_id": sid, "kind": "parallel", "status": "succeeded", "merge_mode": merged_obj["merge_mode"], "ok_shards": merged_obj["ok_shards"], "total_shards": len(items), "adopted_families": par_fams},
    }

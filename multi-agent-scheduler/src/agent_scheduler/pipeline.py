"""Unified Job -> Steps pipeline engine with workflow-plan resume, lineage locks, input invalidation, and budget scope (FC-1/3/7)."""
from __future__ import annotations

import datetime as dt
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .adapters import AgentAdapter, build_adapters
from .budget import budget_scope_context, normalize_model_family, resolve_budget_scope_id
from .executor import execute_tier_step
from .parallel import run_parallel_step
from .plan import compute_step_input_fingerprint, load_workflow_plan, resolve_parent_deadline, save_workflow_plan, sha256_file, sha256_json
from .process import run_process_tree
from .prompt_builder import build_prompt
from .schema import ConfigError, load_machine_config, load_repo_config
from .store import SchedulerStore, to_utc_iso
from .workflow import run_relay_step, validate_workflow_spec
from .workspace import RunWorkspace, finalize_workspace, prepare_workspace, write_trace


def _safe_name(val: str, fallback: str = "step") -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(val or "")).strip("_") or fallback


def _run_shell_cmd(cmd: str, *, cwd: Path, env_extra: dict[str, str], timeout_seconds: int) -> tuple[int, str, str, float]:
    rc, stdout, stderr, _, elapsed = run_process_tree(cmd, cwd=cwd, timeout_seconds=timeout_seconds, shell=True, env_extra=env_extra)
    return rc, stdout, stderr, elapsed


def _try_parse_json(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    for cand in ((raw, raw.splitlines()[-1].strip()) if raw else ()):
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _load_step_prompt(step: dict[str, Any], repo_root: Path) -> str:
    if str(step.get("prompt") or "").strip():
        return str(step["prompt"])
    pf = Path(str(step["prompt_file"]))
    return (pf if pf.is_absolute() else (repo_root / pf)).read_text(encoding="utf-8-sig")


def _snapshot_step(ws: RunWorkspace, step_id: str, step_outputs: dict[str, Path], src_path: Path | None = None, payload: Any = None) -> Path | None:
    snap = ws.artifacts_dir / f"step-{_safe_name(step_id)}.json"
    if src_path and src_path.is_file():
        snap.write_bytes(src_path.read_bytes())
        ws.input_path.write_bytes(src_path.read_bytes())
        step_outputs[step_id] = snap
        return snap
    if payload is not None:
        snap.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        step_outputs[step_id] = snap
        return snap
    return None


def _step_liveness_opts(src: dict[str, Any], default_lv: dict[str, Any] | None, default_wp: list[Path], default_mc: float, out_path: Path) -> tuple[dict[str, Any] | None, list[Path], float]:
    lv = src.get("liveness") if isinstance(src.get("liveness"), dict) else default_lv
    raw_wp = src.get("watch_paths") if src.get("watch_paths") is not None else default_wp
    return lv, [out_path, *[Path(p) for p in raw_wp if str(p).strip()]], float(src.get("max_cost_usd") if src.get("max_cost_usd") is not None else default_mc)


def _resolve_inputs(step: dict[str, Any], step_outputs: dict[str, Path]) -> dict[str, str]:
    return {str(dep): str(step_outputs[str(dep)]) for dep in (step.get("inputs") or []) if str(dep) in step_outputs and step_outputs[str(dep)].is_file()}


def _step_upstream_hashes(step: dict[str, Any], step_hashes: dict[str, str], last_step_id: str) -> dict[str, str]:
    deps = [str(d) for d in (step.get("inputs") or []) if str(d).strip()]
    return {d: step_hashes.get(d, "") for d in deps} if deps else dict(step_hashes)


def _adopted_from_prior(pst: dict[str, Any]) -> tuple[str, str]:
    fam, atts = str(pst.get("adopted_family") or "").strip(), (pst.get("attempts") or [])
    picks = [a for a in atts if int(a.get("is_adopted") or 0) == 1] or [a for a in atts if int(a.get("exit_code") or -1) == 0 and not a.get("error_kind")]
    if picks:
        win = picks[-1]
        return str(win.get("agent") or ""), fam or normalize_model_family(str(win.get("model") or ""), str(win.get("agent") or ""))
    return "", fam


def run_task(
    *, repo_root: str | Path, task_id: str, home_dir: str | Path | None = None, trigger_kind: str = "manual",
    slot_key: str = "", tier_override: str = "", resume_from: str = "", budget_scope_id: str = "",
    allow_elite: bool | None = None, priority: str = "", parent_deadline_utc: dt.datetime | None = None,
    adapters: dict[str, AgentAdapter] | None = None, concurrency_wait_seconds: float | None = None,
    extra_renew_fn: Callable[[], Any] | None = None, heartbeat_tick_interval: float = 60.0, now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    root = Path(repo_root).expanduser().resolve()
    task_obj = next((t for t in (load_repo_config(root).data.get("tasks") or []) if t.get("id") == task_id), None)
    if not isinstance(task_obj, dict):
        raise ValueError(f"Task '{task_id}' not found in {root}/.agent-scheduler/scheduler.yaml")
    return _execute_task_spec(repo_root=root, task_obj=task_obj, home_dir=home_dir, trigger_kind=trigger_kind, slot_key=slot_key, tier_override=tier_override, resume_from=resume_from, budget_scope_id=budget_scope_id, allow_elite=allow_elite, priority=priority, parent_deadline_utc=parent_deadline_utc, adapters=adapters, concurrency_wait_seconds=concurrency_wait_seconds, extra_renew_fn=extra_renew_fn, heartbeat_tick_interval=heartbeat_tick_interval, now_utc=now_utc)


def run_workflow_spec(
    *, repo_root: str | Path, spec: dict[str, Any], home_dir: str | Path | None = None, trigger_kind: str = "workflow",
    resume_from: str = "", budget_scope_id: str = "", allow_elite: bool | None = None, priority: str = "",
    parent_deadline_utc: dt.datetime | None = None, adapters: dict[str, AgentAdapter] | None = None,
    concurrency_wait_seconds: float | None = None, extra_renew_fn: Callable[[], Any] | None = None,
    heartbeat_tick_interval: float = 60.0, now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    if not isinstance(spec, dict) or not isinstance(spec.get("steps"), list) or not spec["steps"]:
        raise ValueError("Workflow spec must be an object with a non-empty 'steps' list")
    root = Path(repo_root).expanduser().resolve()
    chk = validate_workflow_spec(spec, repo_root=root, machine_cfg=load_machine_config(home_dir).data, repo_cfg=load_repo_config(root).data, adapters=adapters)
    if not chk["ok"]:
        raise ValueError("Invalid workflow spec: " + "; ".join(chk["errors"]))
    task_obj = {**spec, "id": spec.get("id") or f"wf-{uuid.uuid4().hex[:6]}"}
    return _execute_task_spec(repo_root=root, task_obj=task_obj, home_dir=home_dir, trigger_kind=trigger_kind, slot_key="", tier_override="", resume_from=resume_from, budget_scope_id=budget_scope_id, allow_elite=allow_elite, priority=priority, parent_deadline_utc=parent_deadline_utc, adapters=adapters, concurrency_wait_seconds=concurrency_wait_seconds, extra_renew_fn=extra_renew_fn, heartbeat_tick_interval=heartbeat_tick_interval, now_utc=now_utc)


def _execute_task_spec(
    *, repo_root: Path, task_obj: dict[str, Any], home_dir: str | Path | None = None, trigger_kind: str = "manual",
    slot_key: str = "", tier_override: str = "", resume_from: str = "", budget_scope_id: str = "",
    allow_elite: bool | None = None, priority: str = "", parent_deadline_utc: dt.datetime | None = None,
    adapters: dict[str, AgentAdapter] | None = None, concurrency_wait_seconds: float | None = None,
    extra_renew_fn: Callable[[], Any] | None = None, heartbeat_tick_interval: float = 60.0,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    m_cfg, r_cfg, store, root = load_machine_config(home_dir).data, load_repo_config(repo_root).data, SchedulerStore(home_dir), repo_root
    task_id, repo_id = str(task_obj.get("id") or "workflow"), str((r_cfg.get("project") or {}).get("id") or root.name)
    tz_name = str(task_obj.get("timezone") or (r_cfg.get("project") or {}).get("timezone") or "UTC")
    ws_mode = str(task_obj.get("workspace") or (r_cfg.get("defaults") or {}).get("workspace") or "repo")
    timeout_s = int(task_obj.get("timeout_seconds") or (m_cfg.get("runtime") or {}).get("default_timeout_seconds", 900))
    task_idle_s = int(task_obj["idle_timeout_seconds"]) if isinstance(task_obj.get("idle_timeout_seconds"), int) else None
    task_recover, default_tier, escalate_tier = bool(task_obj.get("allow_timeout_recovery", False)), (tier_override or str(task_obj.get("tier") or "")), str(task_obj.get("escalate_tier") or "")
    preload_skills, task_ctx_files, task_req_mcps = list(task_obj.get("preload_skills") or []), list(task_obj.get("context_files") or []), list(task_obj.get("required_mcps") or [])
    task_liveness = task_obj.get("liveness") if isinstance(task_obj.get("liveness"), dict) else None
    task_watch_paths, task_max_cost_usd = [Path(p) for p in (task_obj.get("watch_paths") or []) if str(p).strip()], float(task_obj.get("max_cost_usd") or 0.0)
    eff_allow_elite = allow_elite if allow_elite is not None else (bool(task_obj["allow_elite"]) if "allow_elite" in task_obj and task_obj["allow_elite"] is not None else None)
    eff_priority = str(priority or task_obj.get("priority") or "normal").strip().lower()
    eff_deadline = resolve_parent_deadline(parent_deadline_utc, timeout_seconds=timeout_s, now_utc=now_utc)
    prior_steps, prior_run_output, prior_plan, prev_run = {}, "", {}, (store.inspect_run(resume_from) if resume_from else None)
    if prev_run:
        prev_bscope, exp_bscope = str(prev_run.get("budget_scope_id") or "").strip(), str(budget_scope_id or "").strip()
        if exp_bscope and prev_bscope and exp_bscope != prev_bscope:
            raise ConfigError(f"BUDGET_SCOPE_CONFLICT_ON_RESUME: explicit='{exp_bscope}' != prev='{prev_bscope}'")
        bscope = prev_bscope or resolve_budget_scope_id(exp_bscope, repo_id=repo_id, task_id=task_id, slot_key=slot_key)
        prior_run_output, prior_plan = str(prev_run.get("output_path") or ""), load_workflow_plan(prev_run.get("run_dir"))
        prior_steps = {str(pst.get("step_id") or ""): pst for pst in (prev_run.get("steps") or []) if pst.get("status") == "succeeded"}
    else:
        bscope = resolve_budget_scope_id(budget_scope_id, repo_id=repo_id, task_id=task_id, slot_key=slot_key)
    run_id = f"run-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
    lineage_root = str(prior_plan.get("lineage_root_run_id") or (prev_run or {}).get("lineage_root_run_id") or resume_from or run_id)
    ws = prepare_workspace(repo_root=root, run_id=run_id, mode=ws_mode, input_data=task_obj.get("input"), explicit_output_path=task_obj.get("output_path"))
    store.create_run(run_id=run_id, repo_id=repo_id, task_id=task_id, trigger_kind=trigger_kind, slot_key=slot_key, run_dir=str(ws.run_dir), output_path=str(ws.output_path), artifacts_dir=str(ws.artifacts_dir), on_interrupt=str(task_obj.get("on_interrupt") or "abort"), budget_scope_id=bscope, lineage_root_run_id=lineage_root, now_utc=now_utc)

    acquired_locks: list[tuple[str, int]] = []
    t0 = time.monotonic()
    adapter_map = adapters or build_adapters(m_cfg)

    try:
        # FC-7: Exclusive resume_lineage lock prevents concurrent double-resume on same lineage
        if resume_from:
            res_ep = store.acquire_lock_lease(f"resume_lineage:{lineage_root}", run_id, ttl_seconds=max(300, timeout_s + 120), now_utc=now_utc)
            if res_ep <= 0:
                err = f"RESUME_ALREADY_IN_PROGRESS: lineage '{lineage_root}' is locked by another resume worker"
                store.finish_run(run_id, status="failed", summary=err, elapsed_seconds=time.monotonic() - t0, now_utc=now_utc)
                return {"ok": False, "run_id": run_id, "status": "failed", "error_code": "RESUME_ALREADY_IN_PROGRESS", "error": err, "summary": err}
            acquired_locks.append((f"resume_lineage:{lineage_root}", res_ep))

        for lname in task_obj.get("locks") or []:
            if eff_priority == "background_batch" and "account-im" in str(lname).lower():
                err = "background_batch task is forbidden from acquiring resource:account-im"
                store.finish_run(run_id, status="failed", summary=err, elapsed_seconds=time.monotonic() - t0, now_utc=now_utc)
                return {"ok": False, "run_id": run_id, "status": "failed", "error": err}
            ep = store.acquire_lock_lease(f"res:{lname}", run_id, ttl_seconds=timeout_s + 120, now_utc=now_utc)
            if ep <= 0:
                err = f"resource lock '{lname}' busy; skipped"
                store.finish_run(run_id, status="skipped", summary=err, elapsed_seconds=time.monotonic() - t0, now_utc=now_utc)
                return {"ok": True, "run_id": run_id, "status": "skipped", "summary": err}
            acquired_locks.append((f"res:{lname}", ep))

        ctx_vars: dict[str, Any] = dict(task_obj.get("vars") or {})
        ctx_md = str(task_obj.get("context_md") or "")
        shards: list[dict[str, Any]] = [s for s in (task_obj.get("shards") or prior_plan.get("shards") or []) if isinstance(s, dict)]
        step_outputs: dict[str, Path] = {}
        step_hashes: dict[str, str] = {}
        if ws.input_path.is_file():
            step_outputs["initial"] = ws.input_path
            step_hashes["initial"] = sha256_file(ws.input_path)
        plan: dict[str, Any] = {"lineage_root_run_id": lineage_root, "budget_scope_id": bscope, "shards": list(shards), "steps": {}}
        save_workflow_plan(ws.run_dir, plan)

        last_agent_step: dict[str, Any] | None = None
        last_agent_winner = ""
        last_agent_families: set[str] = set()
        last_step_id = "initial" if "initial" in step_hashes else ""
        step_summaries: list[dict[str, Any]] = []
        base_env = {
            "SCHED_RUN_ID": run_id, "SCHED_REPO_ROOT": str(root), "SCHED_RUN_DIR": str(ws.run_dir),
            "SCHED_INPUT_PATH": str(ws.input_path), "SCHED_OUTPUT_PATH": str(ws.output_path),
            "SCHED_ARTIFACTS_DIR": str(ws.artifacts_dir), "SCHED_BUDGET_SCOPE_ID": bscope,
            "SCHED_DEADLINE_UTC": to_utc_iso(eff_deadline) if eff_deadline else "",
        }
        prior_plan_steps = prior_plan.get("steps") if isinstance(prior_plan.get("steps"), dict) else {}

        with budget_scope_context(bscope):
            for step in task_obj.get("steps") or []:
                sid, kind = str(step.get("id") or "step"), str(step.get("kind") or "shell")
                step_idle_s = int(step["idle_timeout_seconds"]) if isinstance(step.get("idle_timeout_seconds"), int) else task_idle_s
                step_recover = bool(step.get("allow_timeout_recovery", task_recover))
                step_ctx_files = list(step.get("context_files") or task_ctx_files)
                step_req_mcps = list(step.get("required_mcps") if step.get("required_mcps") is not None else task_req_mcps)
                step_liveness = step.get("liveness") if isinstance(step.get("liveness"), dict) else task_liveness
                step_watch_paths = [Path(p) for p in (step.get("watch_paths") if step.get("watch_paths") is not None else task_watch_paths) if str(p).strip()]
                step_max_cost_usd = float(step.get("max_cost_usd") if step.get("max_cost_usd") is not None else task_max_cost_usd)
                step_allow_elite = bool(step["allow_elite"]) if ("allow_elite" in step and step["allow_elite"] is not None) else eff_allow_elite
                step_in_map = _resolve_inputs(step, step_outputs)
                up_hashes = _step_upstream_hashes(step, step_hashes, last_step_id)
                step_prompt_raw = _load_step_prompt(step, root) if kind in ("agent", "parallel", "relay", "review") else ""
                cur_fp = compute_step_input_fingerprint(step=step, prompt_text=step_prompt_raw, shards=shards if kind == "parallel" else None, upstream_hashes=up_hashes)

                prior_st_meta = prior_plan_steps.get(sid) if isinstance(prior_plan_steps.get(sid), dict) else {}
                prior_fp = str(prior_st_meta.get("input_fingerprint") or (prior_steps.get(sid) or {}).get("input_fingerprint") or "")
                can_resume_step = (sid in prior_steps) and (not prior_fp or prior_fp == cur_fp)

                if can_resume_step:
                    pst = prior_steps[sid]
                    p_out = str(pst.get("output_path") or prior_run_output)
                    out_sha = str(prior_st_meta.get("output_sha256") or pst.get("output_sha256") or "")
                    if p_out and Path(p_out).is_file():
                        ws.output_path.parent.mkdir(parents=True, exist_ok=True)
                        ws.output_path.write_bytes(Path(p_out).read_bytes())
                        _snapshot_step(ws, sid, step_outputs, src_path=ws.output_path)
                        out_sha = out_sha or sha256_file(ws.output_path)
                    if kind == "shell" and isinstance(prior_st_meta.get("shards"), list) and prior_st_meta["shards"]:
                        shards = list(prior_st_meta["shards"])
                        plan["shards"] = list(shards)
                    ag_prev, fam_prev = _adopted_from_prior(pst)
                    prev_fams = [str(f) for f in (prior_st_meta.get("adopted_families") or []) if str(f).strip()]
                    if fam_prev and fam_prev not in prev_fams:
                        prev_fams.append(fam_prev)
                    if ag_prev:
                        last_agent_winner = ag_prev
                    if prev_fams:
                        last_agent_families = set(prev_fams)
                    if kind in ("agent", "review"):
                        last_agent_step = step
                    step_hashes[sid] = out_sha
                    snap_out_p = step_outputs.get(sid)
                    eff_out_p = str(snap_out_p) if (snap_out_p and snap_out_p.is_file()) else (str(ws.output_path) if ws.output_path.is_file() else "")
                    srid_res = store.create_step_run(run_id=run_id, step_id=sid, kind=kind, tier_used=str(pst.get("tier_used") or step.get("tier") or default_tier or ""), input_fingerprint=cur_fp, now_utc=now_utc)
                    store.finish_step_run(srid_res, status="succeeded", output_path=eff_out_p, adopted_family=",".join(prev_fams), output_sha256=out_sha, elapsed_seconds=0.0, now_utc=now_utc)
                    plan["steps"][sid] = {"input_fingerprint": cur_fp, "output_sha256": out_sha, "adopted_families": prev_fams, "shards": list(prior_st_meta.get("shards") or [])}
                    save_workflow_plan(ws.run_dir, plan)
                    last_step_id = sid
                    step_summaries.append({"step_id": sid, "kind": kind, "status": "resumed", "from_run": resume_from})
                    continue

                if kind == "shell":
                    srid = store.create_step_run(run_id=run_id, step_id=sid, kind="shell", input_fingerprint=cur_fp, now_utc=now_utc)
                    rc, out, err, el = _run_shell_cmd(str(step["cmd"]), cwd=ws.cwd, env_extra=base_env, timeout_seconds=timeout_s)
                    parsed = _try_parse_json(out)

                    if rc == 0 and isinstance(parsed, dict) and str(parsed.get("action") or "").lower() == "skip":
                        reason = str(parsed.get("reason") or "skipped by precheck")
                        store.finish_step_run(srid, status="skipped", elapsed_seconds=el, now_utc=now_utc)
                        store.finish_run(run_id, status="skipped", summary=reason, elapsed_seconds=time.monotonic() - t0, now_utc=now_utc)
                        return {"ok": True, "run_id": run_id, "budget_scope_id": bscope, "status": "skipped", "summary": reason}

                    emitted_shards: list[dict[str, Any]] = []
                    if rc == 0 and isinstance(parsed, dict):
                        if isinstance(parsed.get("vars"), dict):
                            ctx_vars.update(parsed["vars"])
                        if isinstance(parsed.get("context_md"), str):
                            ctx_md = parsed["context_md"]
                        if "input" in parsed:
                            ws.input_path.write_text(json.dumps(parsed["input"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                            _snapshot_step(ws, sid, step_outputs, payload=parsed["input"])
                        elif parsed:
                            _snapshot_step(ws, sid, step_outputs, payload=parsed)
                        if isinstance(parsed.get("shards"), list):
                            emitted_shards = [s for s in parsed["shards"] if isinstance(s, dict)]
                            shards = list(emitted_shards)
                            plan["shards"] = list(shards)

                    verify_failed = (rc != 0) or (isinstance(parsed, dict) and parsed.get("ok") is False)
                    if not verify_failed:
                        snap_p = step_outputs.get(sid)
                        out_sha = sha256_file(snap_p) if snap_p else sha256_json(parsed or out)
                        store.finish_step_run(srid, status="succeeded", output_path=str(snap_p or ""), output_sha256=out_sha, elapsed_seconds=el, now_utc=now_utc)
                        step_hashes[sid] = out_sha
                        plan["steps"][sid] = {"input_fingerprint": cur_fp, "output_sha256": out_sha, "shards": emitted_shards}
                        save_workflow_plan(ws.run_dir, plan)
                        last_step_id = sid
                        step_summaries.append({"step_id": sid, "kind": "shell", "status": "succeeded"})
                        continue

                    errs = list(parsed.get("errors") or []) if isinstance(parsed, dict) else [err.strip() or out.strip() or f"exit={rc}"]
                    store.finish_step_run(srid, status="failed", error_summary="; ".join(errs), elapsed_seconds=el, now_utc=now_utc)
                    retries = int(step.get("retry_on_fail") or 0)
                    recovered = False
                    if last_agent_step is not None and (retries > 0 or escalate_tier):
                        active_tier = str(last_agent_step.get("tier") or default_tier)
                        retry_plans = [(active_tier, i) for i in range(1, retries + 1)]
                        if escalate_tier and escalate_tier != active_tier:
                            retry_plans.append((escalate_tier, retries + 1))
                        for retry_tier, r_idx in retry_plans:
                            tier_hint = str(((r_cfg.get("tiers") or {}).get(retry_tier) or {}).get("prompt_hint") or "")
                            retry_prompt = build_prompt(
                                base_prompt=_load_step_prompt(last_agent_step, root), ws=ws, tier_prompt_hint=tier_hint,
                                preload_skills=list(last_agent_step.get("preload_skills") or preload_skills),
                                context_files=list(last_agent_step.get("context_files") or task_ctx_files),
                                output_contract=last_agent_step.get("output_contract"), step_inputs=_resolve_inputs(last_agent_step, step_outputs),
                                dynamic_vars=ctx_vars, dynamic_context_md=ctx_md, retry_errors=errs, now_utc=now_utc, timezone_name=tz_name,
                            )
                            retry_lv, retry_wp, retry_mc = _step_liveness_opts(last_agent_step, task_liveness, task_watch_paths, task_max_cost_usd, ws.output_path)
                            re_res = execute_tier_step(
                                store=store, machine_cfg=m_cfg, repo_cfg=r_cfg, run_id=run_id, step_id=str(last_agent_step.get("id") or "agent"),
                                tier_name=retry_tier, prompt_text=retry_prompt, ws=ws, timeout_seconds=timeout_s, retry_index=r_idx,
                                output_contract=last_agent_step.get("output_contract"), required_mcps=list(last_agent_step.get("required_mcps") or task_req_mcps),
                                adapters=adapter_map, concurrency_wait_seconds=concurrency_wait_seconds, liveness=retry_lv,
                                watch_paths=retry_wp, max_cost_usd=retry_mc, renew_lock_leases=acquired_locks,
                                extra_renew_fn=extra_renew_fn, heartbeat_tick_interval=heartbeat_tick_interval,
                                allow_elite=step_allow_elite, budget_scope_id=bscope, priority=eff_priority,
                                parent_deadline_utc=eff_deadline, now_utc=now_utc,
                            )
                            if not re_res["ok"]:
                                continue
                            win = re_res.get("winner") or {}
                            last_agent_winner = str(win.get("agent") or last_agent_winner)
                            if win.get("family"):
                                last_agent_families.add(str(win["family"]))
                            _snapshot_step(ws, str(last_agent_step.get("id") or "agent"), step_outputs, src_path=ws.output_path)
                            srid2 = store.create_step_run(run_id=run_id, step_id=sid, kind="shell", retry_index=r_idx, input_fingerprint=cur_fp, now_utc=now_utc)
                            rc2, out2, err2, el2 = _run_shell_cmd(str(step["cmd"]), cwd=ws.cwd, env_extra=base_env, timeout_seconds=timeout_s)
                            p2 = _try_parse_json(out2)
                            if rc2 == 0 and not (isinstance(p2, dict) and p2.get("ok") is False):
                                store.finish_step_run(srid2, status="succeeded", elapsed_seconds=el2, now_utc=now_utc)
                                step_hashes[sid] = sha256_json(p2 or out2)
                                plan["steps"][sid] = {"input_fingerprint": cur_fp, "output_sha256": step_hashes[sid]}
                                save_workflow_plan(ws.run_dir, plan)
                                last_step_id = sid
                                step_summaries.append({"step_id": sid, "kind": "shell", "status": "succeeded", "recovered_on_tier": retry_tier})
                                recovered = True
                                break
                            errs = list(p2.get("errors") or []) if isinstance(p2, dict) else [err2.strip() or out2.strip() or f"exit={rc2}"]
                            store.finish_step_run(srid2, status="failed", error_summary="; ".join(errs), elapsed_seconds=el2, now_utc=now_utc)
                    if not recovered:
                        return _finalize_failure(store, r_cfg, root, ws, run_id, repo_id, task_id, f"step '{sid}' failed: {'; '.join(errs)}", step_summaries, t0, now_utc, budget_scope_id=bscope)

                elif kind in ("agent", "review"):
                    step_tier = str(step.get("tier") or default_tier)
                    raw_forbid_ag = step.get("forbid_agents") or ([step["forbid_agent"]] if step.get("forbid_agent") else [])
                    forbid = {last_agent_winner if str(fa).strip() == "$prev.agent" else str(fa).strip() for fa in raw_forbid_ag if str(fa).strip()}
                    forbid.discard("")
                    forbid_fams: set[str] = set()
                    for ff in (step.get("forbid_families") or []):
                        sff = str(ff).strip()
                        if sff == "$prev.families":
                            forbid_fams.update(last_agent_families)
                        elif sff:
                            forbid_fams.add(sff)
                    if kind == "review" and any(str(fa).strip() == "$prev.agent" for fa in raw_forbid_ag):
                        forbid_fams.update(last_agent_families)
                    tier_hint = str(((r_cfg.get("tiers") or {}).get(step_tier) or {}).get("prompt_hint") or "")
                    step_to = int(step.get("timeout_seconds") or timeout_s)
                    assembled = build_prompt(
                        base_prompt=step_prompt_raw, ws=ws, tier_prompt_hint=tier_hint,
                        preload_skills=list(step.get("preload_skills") or preload_skills), context_files=step_ctx_files,
                        output_contract=step.get("output_contract"), step_inputs=step_in_map, role_hint=str(step.get("role_hint") or ""),
                        dynamic_vars=ctx_vars, dynamic_context_md=ctx_md, timeout_seconds=step_to, now_utc=now_utc, timezone_name=tz_name,
                    )
                    a_res = execute_tier_step(
                        store=store, machine_cfg=m_cfg, repo_cfg=r_cfg, run_id=run_id, step_id=sid, tier_name=step_tier,
                        prompt_text=assembled, ws=ws, timeout_seconds=step_to, forbid_agents=forbid, forbid_families=forbid_fams,
                        required_mcps=step_req_mcps, output_contract=step.get("output_contract"), adapters=adapter_map,
                        concurrency_wait_seconds=concurrency_wait_seconds, kind=kind, allow_timeout_recovery=step_recover,
                        idle_timeout_seconds=step_idle_s, liveness=step_liveness, watch_paths=[ws.output_path, *step_watch_paths],
                        max_cost_usd=step_max_cost_usd, renew_lock_leases=acquired_locks, extra_renew_fn=extra_renew_fn,
                        heartbeat_tick_interval=heartbeat_tick_interval, allow_elite=step_allow_elite,
                        budget_scope_id=bscope, priority=eff_priority, parent_deadline_utc=eff_deadline,
                        input_fingerprint=cur_fp, now_utc=now_utc,
                    )
                    if not a_res["ok"]:
                        return _finalize_failure(store, r_cfg, root, ws, run_id, repo_id, task_id, str(a_res.get("error") or "agent step failed"), step_summaries, t0, now_utc, final_status=str(a_res.get("status") or "failed"), budget_scope_id=bscope)
                    last_agent_step = step
                    win = a_res.get("winner") or {}
                    last_agent_winner = str(win.get("agent") or "")
                    win_fam = str(win.get("family") or normalize_model_family(str(win.get("model") or ""), last_agent_winner))
                    if win_fam:
                        last_agent_families = {win_fam}
                    _snapshot_step(ws, sid, step_outputs, src_path=ws.output_path)
                    out_sha = str(a_res.get("output_sha256") or sha256_file(ws.output_path))
                    step_hashes[sid] = out_sha
                    plan["steps"][sid] = {"input_fingerprint": cur_fp, "output_sha256": out_sha, "adopted_families": [win_fam] if win_fam else []}
                    save_workflow_plan(ws.run_dir, plan)
                    last_step_id = sid
                    step_summaries.append({"step_id": sid, "kind": kind, "status": a_res["status"], "winner": win})
                    if a_res.get("status") == "needs_human":
                        store.finish_run(run_id, status="needs_human", summary="Paused for human verification", elapsed_seconds=time.monotonic() - t0, now_utc=now_utc)
                        return {"ok": True, "run_id": run_id, "run_dir": str(ws.run_dir), "budget_scope_id": bscope, "status": "needs_human", "output_path": str(ws.output_path), "steps": step_summaries}

                elif kind == "parallel":
                    par_res = run_parallel_step(
                        step=step, sid=sid, step_prompt_raw=step_prompt_raw, shards=shards, store=store, m_cfg=m_cfg,
                        r_cfg=r_cfg, ws=ws, run_id=run_id, lineage_root=lineage_root, default_tier=default_tier,
                        preload_skills=preload_skills, step_ctx_files=step_ctx_files, step_req_mcps=step_req_mcps,
                        step_in_map=step_in_map, ctx_vars=ctx_vars, ctx_md=ctx_md, timeout_s=timeout_s,
                        step_idle_s=step_idle_s, step_recover=step_recover, step_liveness=step_liveness,
                        step_watch_paths=step_watch_paths, step_max_cost_usd=step_max_cost_usd,
                        step_allow_elite=step_allow_elite, bscope=bscope, eff_priority=eff_priority,
                        eff_deadline=eff_deadline, tz_name=tz_name, up_hashes=up_hashes, cur_fp=cur_fp,
                        prior_steps=prior_steps, prior_plan_steps=prior_plan_steps, plan=plan,
                        acquired_locks=acquired_locks, adapter_map=adapter_map,
                        concurrency_wait_seconds=concurrency_wait_seconds, now_utc=now_utc,
                        extra_renew_fn=extra_renew_fn, heartbeat_tick_interval=heartbeat_tick_interval,
                        adopted_from_prior=_adopted_from_prior, step_liveness_opts=_step_liveness_opts,
                        snapshot_step=_snapshot_step, step_outputs=step_outputs, t0=t0,
                    )
                    if not par_res["ok"]:
                        return _finalize_failure(store, r_cfg, root, ws, run_id, repo_id, task_id, str(par_res["error"]), step_summaries, t0, now_utc, budget_scope_id=bscope)
                    if par_res.get("last_agent_winner"):
                        last_agent_winner = str(par_res["last_agent_winner"])
                    if par_res.get("adopted_families"):
                        last_agent_families = set(par_res["adopted_families"])
                    step_hashes[sid] = str(par_res.get("output_sha256") or "")
                    last_step_id = sid
                    step_summaries.append(par_res["summary"])

                elif kind == "relay":
                    rel_res = run_relay_step(
                        step=step, sid=sid, base_prompt=step_prompt_raw, store=store, m_cfg=m_cfg, r_cfg=r_cfg,
                        ws=ws, run_id=run_id, default_tier=default_tier, escalate_tier=escalate_tier, preload_skills=preload_skills,
                        step_ctx_files=step_ctx_files, step_req_mcps=step_req_mcps, step_in_map=step_in_map, ctx_vars=ctx_vars,
                        ctx_md=ctx_md, timeout_s=timeout_s, step_idle_s=step_idle_s, step_recover=step_recover, tz_name=tz_name,
                        base_env=base_env, prior_steps=prior_steps, adapter_map=adapter_map,
                        concurrency_wait_seconds=concurrency_wait_seconds, now_utc=now_utc, try_parse_json=_try_parse_json,
                        step_liveness=step_liveness, step_watch_paths=step_watch_paths, step_max_cost_usd=step_max_cost_usd,
                        renew_lock_leases=acquired_locks, extra_renew_fn=extra_renew_fn,
                        heartbeat_tick_interval=heartbeat_tick_interval, allow_elite=step_allow_elite, budget_scope_id=bscope,
                        priority=eff_priority, parent_deadline_utc=eff_deadline,
                    )
                    if not rel_res["ok"]:
                        return _finalize_failure(store, r_cfg, root, ws, run_id, repo_id, task_id, str(rel_res["error"]), step_summaries, t0, now_utc, budget_scope_id=bscope)
                    last_agent_winner = str(rel_res.get("last_winner") or last_agent_winner)
                    if rel_res.get("adopted_families"):
                        last_agent_families = set(rel_res["adopted_families"])
                    ws.output_path.write_text(json.dumps(rel_res["payload"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    snap = _snapshot_step(ws, sid, step_outputs, src_path=ws.output_path)
                    if rel_res["status"] == "needs_human":
                        store.finish_run(run_id, status="needs_human", summary=f"Relay '{sid}' paused at baton '{rel_res.get('baton_id')}' for human action", elapsed_seconds=time.monotonic() - t0, now_utc=now_utc)
                        return {"ok": True, "run_id": run_id, "run_dir": str(ws.run_dir), "budget_scope_id": bscope, "status": "needs_human", "output_path": str(ws.output_path), "steps": step_summaries}
                    out_sha = sha256_file(snap or ws.output_path)
                    srid_rel = store.create_step_run(run_id=run_id, step_id=sid, kind="relay", tier_used=str(rel_res.get("step_tier") or default_tier), input_fingerprint=cur_fp, now_utc=now_utc)
                    store.finish_step_run(srid_rel, status="succeeded", output_path=str(snap or ws.output_path), output_sha256=out_sha, elapsed_seconds=time.monotonic() - t0, now_utc=now_utc)
                    step_hashes[sid] = out_sha
                    plan["steps"][sid] = {"input_fingerprint": cur_fp, "output_sha256": out_sha, "adopted_families": sorted(last_agent_families)}
                    save_workflow_plan(ws.run_dir, plan)
                    last_step_id = sid
                    step_summaries.append({"step_id": sid, "kind": "relay", "status": "succeeded", "completed_batons": rel_res["completed_batons"], "stopped_early": rel_res["stopped_early"]})

        elapsed = time.monotonic() - t0
        ws_meta = finalize_workspace(ws)
        summary = f"completed {len(step_summaries)} step(s)"
        store.finish_run(run_id, status="succeeded", summary=summary, elapsed_seconds=elapsed, now_utc=now_utc)
        out = {
            "ok": True, "run_id": run_id, "repo_id": repo_id, "task_id": task_id, "budget_scope_id": bscope,
            "lineage_root_run_id": lineage_root, "status": "succeeded", "elapsed_seconds": round(elapsed, 3),
            "run_dir": str(ws.run_dir), "output_path": str(ws.output_path), "artifacts_dir": str(ws.artifacts_dir),
            "workspace": ws_meta, "steps": step_summaries, "summary": summary,
        }
        write_trace(ws, out)
        return out
    finally:
        for lname, lep in acquired_locks:
            store.release_lock(lname, run_id, lease_epoch=lep)


def _finalize_failure(
    store: SchedulerStore, r_cfg: dict[str, Any], root: Path, ws: RunWorkspace, run_id: str, repo_id: str,
    task_id: str, error: str, step_summaries: list[dict[str, Any]], t0: float, now_utc: dt.datetime | None, *, final_status: str = "failed", budget_scope_id: str = "",
) -> dict[str, Any]:
    elapsed = time.monotonic() - t0
    store.finish_run(run_id, status=final_status, summary=error, elapsed_seconds=elapsed, now_utc=now_utc)
    defaults = r_cfg.get("defaults") or {}
    streak = store.recent_consecutive_failures(repo_id, task_id, include_deferred_quota=(final_status == "deferred_quota"))
    hook_cmd = str(defaults.get("on_failure_cmd") or "").strip()
    if hook_cmd and streak >= int(defaults.get("consecutive_failures_alert") or 3):
        _run_shell_cmd(hook_cmd, cwd=root, env_extra={"SCHED_RUN_ID": run_id, "SCHED_TASK_ID": task_id, "SCHED_ERROR": error[:500], "SCHED_STREAK": str(streak), "SCHED_STATUS": final_status}, timeout_seconds=60)
    out = {"ok": False, "run_id": run_id, "repo_id": repo_id, "task_id": task_id, "budget_scope_id": budget_scope_id, "status": final_status, "elapsed_seconds": round(elapsed, 3), "run_dir": str(ws.run_dir), "summary": error, "consecutive_failures": streak, "steps": step_summaries}
    write_trace(ws, out)
    return out

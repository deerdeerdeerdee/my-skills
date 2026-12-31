"""Workflow scaffolding, 0-Token pre-flight validation, handoff gate, and >32 KB pass-by-reference merge."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from .adapters import AgentAdapter, build_adapters
from .executor import execute_tier_step
from .process import run_process_tree
from .prompt_builder import build_prompt
from .store import SchedulerStore
from .workspace import RunWorkspace, prepare_shard_workspace

INLINE_MERGE_MAX_BYTES = 32_768
SHARD_INPUT_WARN_BYTES = 32_768
MAX_RELAY_ROUNDS = 20
VALID_STEP_KINDS = ("shell", "agent", "parallel", "relay", "review")
HANDOFF_CONTROLS = ("CONTINUE", "DONE_ALL", "NEEDS_HUMAN")
HANDOFF_REQUIRED_KEYS = ("completed", "artifacts", "decisions", "next_focus", "control")


def validate_handoff(payload: dict[str, Any] | None) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate the 5-field relay handoff contract on a baton output JSON."""
    if not isinstance(payload, dict):
        return None, ["output is not a valid JSON object"]
    ho = payload.get("handoff")
    if not isinstance(ho, dict):
        return None, ["missing 'handoff' object in OUTPUT_PATH JSON"]
    errs: list[str] = []
    for k in HANDOFF_REQUIRED_KEYS:
        if k not in ho:
            errs.append(f"handoff missing required key '{k}'")
    ctrl = str(ho.get("control") or "").strip().upper()
    if ctrl not in HANDOFF_CONTROLS:
        errs.append(f"handoff.control must be one of {list(HANDOFF_CONTROLS)}, got '{ho.get('control')}'")
    if errs:
        return None, errs
    normalized = {
        "completed": ho.get("completed") if isinstance(ho.get("completed"), list) else [str(ho.get("completed") or "")],
        "artifacts": ho.get("artifacts") if isinstance(ho.get("artifacts"), list) else [str(ho.get("artifacts") or "")],
        "decisions": ho.get("decisions") if isinstance(ho.get("decisions"), list) else [str(ho.get("decisions") or "")],
        "next_focus": str(ho.get("next_focus") or "").strip(),
        "control": ctrl,
    }
    return normalized, []


def _compact_summary(output: Any) -> str:
    if isinstance(output, dict):
        for k in ("summary", "notes", "verdict", "answer", "reason", "status"):
            val = output.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()[:400]
        raw = json.dumps(output, ensure_ascii=False)
        return raw[:400] + ("..." if len(raw) > 400 else "")
    txt = str(output or "").strip()
    return txt[:400] + ("..." if len(txt) > 400 else "")


def build_parallel_merge(shard_results: list[dict[str, Any]], *, min_ok: int) -> dict[str, Any]:
    """Merge parallel shard outputs; auto-switch to pass-by-reference pointers when total exceeds 32 KB."""
    ok_count = sum(1 for r in shard_results if r.get("ok"))
    status = "OK" if ok_count >= min_ok else "FAILED"
    raw_bytes = sum(len(json.dumps(r.get("output"), ensure_ascii=False).encode("utf-8")) for r in shard_results if r.get("output") is not None)
    by_ref = raw_bytes > INLINE_MERGE_MAX_BYTES
    merged_shards: list[dict[str, Any]] = []
    for r in shard_results:
        entry: dict[str, Any] = {
            "shard_id": r["shard_id"],
            "ok": bool(r.get("ok")),
            "output_path": r.get("output_path", ""),
            "error": r.get("error", ""),
        }
        if r.get("resumed"):
            entry["resumed"] = True
        if by_ref:
            entry["summary"] = _compact_summary(r.get("output"))
            if isinstance(r.get("output"), dict) and isinstance(r["output"].get("handoff"), dict):
                entry["handoff"] = r["output"]["handoff"]
        else:
            entry["output"] = r.get("output")
        merged_shards.append(entry)
    return {
        "status": status,
        "merge_mode": "reference" if by_ref else "inline",
        "total_payload_bytes": raw_bytes,
        "ok_shards": ok_count,
        "total_shards": len(shard_results),
        "shards": merged_shards,
    }


def scaffold_workflow(pattern: str, *, workflow_id: str = "") -> dict[str, Any]:
    """Generate a best-practice starter workflow spec for one of the 4 standard patterns."""
    pat = pattern.strip().lower()
    wid = (workflow_id or f"wf-{pat}").strip()
    if pat == "map-reduce":
        return {
            "id": wid, "name": "Parallel Fan-out -> Synthesize -> Cross-Agent Blind Review",
            "tier": "bulk", "timeout_seconds": 900, "idle_timeout_seconds": 240, "context_files": [],
            "steps": [
                {
                    "id": "gather", "kind": "parallel", "tier": "bulk", "max_workers": 3, "min_ok_shards": 2, "workspace": "repo",
                    "output_contract": {"required_keys": ["status", "findings", "sources"]},
                    "shards": [
                        {"id": "angle-1", "role_hint": "Focus on angle 1 only.", "input": {"angle": "angle-1"}},
                        {"id": "angle-2", "role_hint": "Focus on angle 2 only.", "input": {"angle": "angle-2"}},
                        {"id": "angle-3", "role_hint": "Focus on angle 3 only.", "input": {"angle": "angle-3"}},
                    ],
                    "prompt": "Read INPUT_PATH. Investigate only your assigned angle, store raw notes in ARTIFACTS_DIR, and write concise JSON to OUTPUT_PATH.",
                },
                {
                    "id": "synth", "kind": "agent", "tier": "pro", "inputs": ["gather"], "idle_timeout_seconds": 480,
                    "output_contract": {"required_keys": ["status", "summary", "recommendations"]},
                    "prompt": "Read the gather output. Synthesize all shards, resolve contradictions, and write structured JSON to OUTPUT_PATH.",
                },
                {
                    "id": "review", "kind": "review", "tier": "pro", "forbid_agent": "$prev.agent", "inputs": ["gather", "synth"],
                    "output_contract": {"required_keys": ["status", "verdict", "score", "issues"]},
                    "prompt": "Blind-audit synth against raw gather evidence. Flag unsupported claims or missing citations in OUTPUT_PATH JSON.",
                },
            ],
        }
    if pat == "draft-gate-review":
        return {
            "id": wid, "name": "Draft -> 0-Token Gate -> Cross-Agent Review",
            "tier": "bulk", "escalate_tier": "pro", "timeout_seconds": 900,
            "steps": [
                {"id": "draft", "kind": "agent", "tier": "bulk", "output_contract": {"required_keys": ["status", "items"]}, "prompt": "Read INPUT_PATH and produce structured drafts in OUTPUT_PATH JSON."},
                {"id": "gate", "kind": "shell", "cmd": "python -c \"import json, os; d=json.load(open(os.environ['SCHED_OUTPUT_PATH'], encoding='utf-8')); print(json.dumps({'ok': bool(d.get('items')), 'errors': [] if d.get('items') else ['empty items']}))\"", "retry_on_fail": 1},
                {"id": "review", "kind": "review", "tier": "pro", "forbid_agent": "$prev.agent", "inputs": ["initial", "draft"], "output_contract": {"required_keys": ["status", "verdict", "score", "rewrites"]}, "prompt": "Audit draft items against initial context independently. Write verdict JSON to OUTPUT_PATH."},
            ],
        }
    if pat == "chunked-batch":
        return {
            "id": wid, "name": "0-Token Split -> Parallel Shards -> Single-Writer Commit",
            "tier": "bulk", "timeout_seconds": 1200,
            "steps": [
                {"id": "split", "kind": "shell", "cmd": "python -c \"import json; print(json.dumps({'shards': [{'id': 'c1', 'input': {'chunk': 1}}, {'id': 'c2', 'input': {'chunk': 2}}]}))\""},
                {"id": "process", "kind": "parallel", "tier": "bulk", "max_workers": 3, "min_ok_shards": 1, "output_contract": {"required_keys": ["status", "results"]}, "prompt": "Read INPUT_PATH. Process ONLY items in this chunk (read-only on shared DB/CSV) and write results JSON to OUTPUT_PATH."},
                {"id": "commit", "kind": "shell", "cmd": "python -c \"import json, os; d=json.load(open(os.environ['SCHED_OUTPUT_PATH'], encoding='utf-8')); print(json.dumps({'ok': d.get('ok_shards', 0) > 0}))\""},
            ],
        }
    if pat == "relay":
        return {
            "id": wid, "name": "Serial Relay with 5-Field Handoff & Early Exit",
            "tier": "bulk", "escalate_tier": "pro", "workspace": "worktree", "timeout_seconds": 1200,
            "steps": [
                {
                    "id": "execute_relay", "kind": "relay", "tier": "bulk", "escalate_tier": "pro", "retry_on_fail": 1,
                    "output_contract": {"required_keys": ["status", "handoff"]},
                    "shards": [
                        {"id": "r1", "role_hint": "Part 1: establish structure and core artifact.", "input": {"stage": 1}},
                        {"id": "r2", "role_hint": "Part 2: continue from previous handoff without rewriting completed parts.", "input": {"stage": 2}},
                        {"id": "r3", "role_hint": "Part 3: finalize, verify, and set handoff.control=DONE_ALL.", "input": {"stage": 3}},
                    ],
                    "prompt": "Continue the shared workspace task strictly following the previous handoff (if any). Update deliverables and emit the 5-field handoff JSON to OUTPUT_PATH.",
                },
            ],
        }
    raise ValueError(f"Unknown workflow pattern '{pattern}'. Choose from: map-reduce, draft-gate-review, chunked-batch, relay")


def validate_workflow_spec(
    spec: dict[str, Any], *, repo_root: Path, machine_cfg: dict[str, Any], repo_cfg: dict[str, Any], adapters: dict[str, AgentAdapter] | None = None,
) -> dict[str, Any]:
    """0-Token pre-flight static validator for workflow specs (--dry-run and pre-run gate)."""
    errors: list[str] = []
    warnings: list[str] = []
    tiers = repo_cfg.get("tiers") or {}
    agents_cfg = machine_cfg.get("agents") or {}
    adapter_map = adapters or build_adapters(machine_cfg)
    mcp_cache: dict[str, set[str]] = {}

    def _agent_mcps(ag: str) -> set[str]:
        if ag not in mcp_cache:
            ad = adapter_map.get(ag)
            bov = str((agents_cfg.get(ag) or {}).get("binary") or "").strip()
            mcp_cache[ag] = set(ad.list_mcps(bov)) if ad else set()
        return mcp_cache[ag]

    def _check_tier_and_mcps(where: str, tier_name: str, req_mcps: list[str]) -> None:
        if not tier_name:
            errors.append(f"{where}: missing tier")
            return
        tobj = tiers.get(tier_name)
        if not isinstance(tobj, dict):
            errors.append(f"{where}: unknown tier '{tier_name}'")
            return
        enabled_agents = [
            str(s.get("agent") or "").strip().lower()
            for s in (tobj.get("steps") or [])
            if isinstance(s, dict) and s.get("enabled", True) is not False
            and ((agents_cfg.get(str(s.get("agent") or "").strip().lower()) or {}).get("enabled", True) is not False)
        ]
        if not enabled_agents:
            errors.append(f"{where}: tier '{tier_name}' has no enabled agents")
            return
        if req_mcps:
            req_set = {str(m).strip() for m in req_mcps if str(m).strip()}
            if req_set and not any(req_set.issubset(_agent_mcps(ag)) for ag in enabled_agents):
                errors.append(f"{where}: no enabled agent in tier '{tier_name}' provides required_mcps {sorted(req_set)}")

    for cf in spec.get("context_files") or []:
        p = Path(str(cf))
        full = p if p.is_absolute() else (repo_root / p)
        if not full.is_file():
            errors.append(f"context_file not found: {cf}")

    steps = spec.get("steps")
    if not isinstance(steps, list) or not steps:
        errors.append("workflow spec must contain a non-empty 'steps' list")
        return {"ok": False, "errors": errors, "warnings": warnings, "steps": [], "shards": 0}

    default_tier = str(spec.get("tier") or "")
    seen_ids: set[str] = {"initial"}
    total_shards = len(spec.get("shards") or [])

    for idx, st in enumerate(steps, 1):
        if not isinstance(st, dict):
            errors.append(f"step #{idx} must be an object")
            continue
        sid = str(st.get("id") or f"step-{idx}").strip()
        kind = str(st.get("kind") or "shell").strip()
        if sid in seen_ids:
            errors.append(f"duplicate step id '{sid}'")
        if kind not in VALID_STEP_KINDS:
            errors.append(f"step '{sid}': unsupported kind '{kind}'")
            seen_ids.add(sid)
            continue

        for dep in st.get("inputs") or []:
            if str(dep) not in seen_ids:
                errors.append(f"step '{sid}': inputs references unknown or later step '{dep}'")

        for cf in st.get("context_files") or []:
            p = Path(str(cf))
            full = p if p.is_absolute() else (repo_root / p)
            if not full.is_file():
                errors.append(f"step '{sid}': context_file not found: {cf}")

        if kind == "shell":
            if not str(st.get("cmd") or "").strip():
                errors.append(f"step '{sid}': shell step requires 'cmd'")
        else:
            if not str(st.get("prompt") or "").strip() and not str(st.get("prompt_file") or "").strip():
                errors.append(f"step '{sid}': requires 'prompt' or 'prompt_file'")
            elif str(st.get("prompt_file") or "").strip():
                pf = Path(str(st["prompt_file"]))
                if not (pf if pf.is_absolute() else (repo_root / pf)).is_file():
                    errors.append(f"step '{sid}': prompt_file not found: {st['prompt_file']}")

            step_tier = str(st.get("tier") or default_tier)
            step_mcps = list(st.get("required_mcps") or spec.get("required_mcps") or [])
            _check_tier_and_mcps(f"step '{sid}'", step_tier, step_mcps)

            if kind in ("agent", "parallel") and not st.get("output_contract"):
                warnings.append(f"step '{sid}': missing output_contract (recommended so models follow an exact JSON schema)")

            if kind == "review" and not st.get("forbid_agent") and not st.get("forbid_agents"):
                warnings.append(f"step '{sid}': review step has no forbid_agent (recommend forbid_agent: '$prev.agent' for cross-model blind review)")

            if kind == "parallel":
                if str(st.get("workspace") or "repo") == "worktree":
                    errors.append(f"step '{sid}': parallel step forbids workspace='worktree' (use 'relay' for shared-worktree edits)")
                sh_list = st.get("shards") or spec.get("shards") or []
                total_shards = max(total_shards, len(sh_list))
                sh_ids: set[str] = set()
                for sidx, sh in enumerate(sh_list, 1):
                    if not isinstance(sh, dict):
                        errors.append(f"step '{sid}': shard #{sidx} must be an object")
                        continue
                    shid = str(sh.get("id") or f"w{sidx}")
                    if shid in sh_ids:
                        errors.append(f"step '{sid}': duplicate shard id '{shid}'")
                    sh_ids.add(shid)
                    if str(sh.get("workspace") or "") == "worktree":
                        errors.append(f"step '{sid}:{shid}': parallel shard forbids workspace='worktree'")
                    sh_tier = str(sh.get("tier") or step_tier)
                    sh_mcps = list(sh.get("required_mcps") if sh.get("required_mcps") is not None else step_mcps)
                    _check_tier_and_mcps(f"step '{sid}:{shid}'", sh_tier, sh_mcps)
                    sz = len(json.dumps(sh.get("input", sh), ensure_ascii=False).encode("utf-8"))
                    if sz > SHARD_INPUT_WARN_BYTES:
                        warnings.append(f"step '{sid}:{shid}': shard input is {sz} bytes (> 32 KB); pass file pointers instead")

            if kind == "relay":
                sh_list = st.get("shards") or []
                max_r = st.get("max_rounds")
                if not sh_list and not max_r:
                    errors.append(f"step '{sid}': relay step requires 'shards' or 'max_rounds'")
                if max_r is not None and (not isinstance(max_r, int) or max_r < 1 or max_r > MAX_RELAY_ROUNDS):
                    errors.append(f"step '{sid}': relay max_rounds must be an integer between 1 and {MAX_RELAY_ROUNDS}")
                for sidx, sh in enumerate(sh_list, 1):
                    if isinstance(sh, dict):
                        sh_tier = str(sh.get("tier") or step_tier)
                        sh_mcps = list(sh.get("required_mcps") if sh.get("required_mcps") is not None else step_mcps)
                        _check_tier_and_mcps(f"step '{sid}:{sh.get('id', f'r{sidx}')}'", sh_tier, sh_mcps)

        seen_ids.add(sid)

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "steps": [str(s.get("id") or "") for s in steps if isinstance(s, dict)],
        "shards": total_shards,
    }


def run_relay_step(
    *, step: dict[str, Any], sid: str, base_prompt: str, store: SchedulerStore, m_cfg: dict[str, Any], r_cfg: dict[str, Any],
    ws: RunWorkspace, run_id: str, default_tier: str, escalate_tier: str, preload_skills: list[str],
    step_ctx_files: list[str], step_req_mcps: list[str], step_in_map: dict[str, str], ctx_vars: dict[str, Any],
    ctx_md: str, timeout_s: int, step_idle_s: int | None, step_recover: bool, tz_name: str,
    base_env: dict[str, str], prior_steps: dict[str, dict[str, Any]], adapter_map: dict[str, AgentAdapter],
    concurrency_wait_seconds: float | None, now_utc: Any, try_parse_json: Any,
    step_liveness: dict[str, Any] | None = None, step_watch_paths: list[Path] | None = None,
    step_max_cost_usd: float = 0.0, renew_locks: list[str] | None = None,
    renew_lock_leases: list[tuple[str, int]] | None = None, extra_renew_fn: Callable[[], Any] | None = None,
    heartbeat_tick_interval: float = 60.0, allow_elite: bool | None = None,
    budget_scope_id: str = "", priority: str = "normal", parent_deadline_utc: Any = None,
) -> dict[str, Any]:
    """Execute a serial relay step with 5-field handoff gate, retry/escalation, and early DONE_ALL exit."""
    step_tier = str(step.get("tier") or default_tier)
    rel_esc = str(step.get("escalate_tier") or escalate_tier)
    rel_retries = int(step.get("retry_on_fail") if step.get("retry_on_fail") is not None else 1)
    verify_cmd = str(step.get("verify_cmd") or "").strip()
    raw_batons = step.get("shards") or [{"id": f"r{i}", "input": {"round": i}} for i in range(1, min(MAX_RELAY_ROUNDS, int(step.get("max_rounds") or 3)) + 1)]
    prev_handoff: dict[str, Any] | None = None
    baton_records: list[dict[str, Any]] = []
    stopped_early = False
    last_winner = ""
    adopted_families: set[str] = set()

    for b_idx, baton in enumerate(raw_batons, 1):
        b_id = str(baton.get("id") or f"r{b_idx}")
        b_key = f"{sid}:{b_id}"
        b_ws = prepare_shard_workspace(parent_ws=ws, step_id=sid, shard_id=b_id, mode="repo", input_data=baton.get("input", baton))
        if b_key in prior_steps:
            p_out = Path(str(prior_steps[b_key].get("output_path") or ""))
            if p_out.is_file():
                try:
                    prev_obj = json.loads(p_out.read_text(encoding="utf-8-sig"))
                    ho, ho_errs = validate_handoff(prev_obj)
                    if ho and not ho_errs:
                        b_ws.output_path.write_bytes(p_out.read_bytes())
                        srid_r = store.create_step_run(run_id=run_id, step_id=b_key, kind="relay", tier_used=str(prior_steps[b_key].get("tier_used") or step_tier), now_utc=now_utc)
                        store.finish_step_run(srid_r, status="succeeded", output_path=str(b_ws.output_path), elapsed_seconds=0.0, now_utc=now_utc)
                        prev_handoff = ho
                        baton_records.append({"baton_id": b_id, "status": "resumed", "handoff": ho, "output_path": str(b_ws.output_path)})
                        if ho["control"] == "DONE_ALL":
                            stopped_early = True
                            break
                        continue
                except Exception:
                    pass

        b_tier = str(baton.get("tier") or step_tier)
        b_to = int(baton.get("timeout_seconds") or step.get("timeout_seconds") or timeout_s)
        b_idle = int(baton["idle_timeout_seconds"]) if isinstance(baton.get("idle_timeout_seconds"), int) else step_idle_s
        b_skills = list(baton.get("preload_skills") if baton.get("preload_skills") is not None else (step.get("preload_skills") or preload_skills))
        b_mcps = list(baton.get("required_mcps") if baton.get("required_mcps") is not None else step_req_mcps)
        plans = [(b_tier, i) for i in range(0, rel_retries + 1)]
        if rel_esc and rel_esc != b_tier:
            plans.append((rel_esc, rel_retries + 1))

        gate_errs: list[str] = []
        baton_ho: dict[str, Any] | None = None
        baton_res: dict[str, Any] | None = None
        for try_tier, r_idx in plans:
            tier_hint = str(((r_cfg.get("tiers") or {}).get(try_tier) or {}).get("prompt_hint") or "")
            b_prompt = build_prompt(
                base_prompt=base_prompt, ws=b_ws, tier_prompt_hint=tier_hint, preload_skills=b_skills,
                context_files=step_ctx_files, output_contract=step.get("output_contract"), execution_mode="relay",
                step_inputs=step_in_map, role_hint=str(baton.get("role_hint") or ""), prev_handoff=prev_handoff,
                dynamic_vars={**ctx_vars, "baton_id": b_id, "baton_index": b_idx, "baton_total": len(raw_batons)},
                dynamic_context_md=ctx_md, retry_errors=gate_errs, timeout_seconds=b_to, now_utc=now_utc, timezone_name=tz_name,
            )
            b_liveness = baton.get("liveness") if isinstance(baton.get("liveness"), dict) else step_liveness
            b_watch = [b_ws.output_path, *[Path(p) for p in (baton.get("watch_paths") if baton.get("watch_paths") is not None else (step_watch_paths or [])) if str(p).strip()]]
            b_max_cost = float(baton.get("max_cost_usd") if baton.get("max_cost_usd") is not None else step_max_cost_usd)
            baton_res = execute_tier_step(
                store=store, machine_cfg=m_cfg, repo_cfg=r_cfg, run_id=run_id, step_id=b_key,
                tier_name=try_tier, prompt_text=b_prompt, ws=b_ws, timeout_seconds=b_to, retry_index=r_idx,
                required_mcps=b_mcps, output_contract=step.get("output_contract"), adapters=adapter_map,
                concurrency_wait_seconds=concurrency_wait_seconds, kind="relay", allow_timeout_recovery=step_recover,
                idle_timeout_seconds=b_idle,
                liveness=b_liveness, watch_paths=b_watch, max_cost_usd=b_max_cost, renew_locks=renew_locks,
                renew_lock_leases=renew_lock_leases, extra_renew_fn=extra_renew_fn,
                heartbeat_tick_interval=heartbeat_tick_interval, allow_elite=allow_elite, budget_scope_id=budget_scope_id,
                priority=priority, parent_deadline_utc=parent_deadline_utc,
                progress_callback=lambda lbl, bi=b_idx, bt=len(raw_batons): store.update_run_progress(run_id, f"接力 {sid}：第 {bi}/{bt} 棒 · {lbl}"),
                now_utc=now_utc,
            )
            if not baton_res["ok"]:
                gate_errs = [str(baton_res.get("error") or "baton execution failed")]
                continue
            ho, ho_errs = validate_handoff(baton_res.get("output_json"))
            if ho_errs:
                gate_errs = ho_errs
                continue
            if verify_cmd:
                v_env = {**base_env, "SCHED_OUTPUT_PATH": str(b_ws.output_path), "SCHED_INPUT_PATH": str(b_ws.input_path)}
                vrc, vout, verr, _, _ = run_process_tree(verify_cmd, cwd=ws.cwd, timeout_seconds=min(300, b_to), shell=True, env_extra=v_env)
                vp = try_parse_json(vout)
                if vrc != 0 or (isinstance(vp, dict) and vp.get("ok") is False):
                    gate_errs = list(vp.get("errors") or []) if isinstance(vp, dict) else [verr.strip() or vout.strip() or f"verify_cmd exit={vrc}"]
                    continue
            baton_ho = ho
            break

        if not baton_ho or not baton_res:
            return {"ok": False, "error": f"relay '{sid}:{b_id}' handoff gate failed: {'; '.join(gate_errs)}"}

        last_winner = str((baton_res.get("winner") or {}).get("agent") or last_winner)
        if (baton_res.get("winner") or {}).get("family"):
            adopted_families.add(str(baton_res["winner"]["family"]))
        prev_handoff = baton_ho
        baton_records.append({"baton_id": b_id, "status": "succeeded", "winner": baton_res.get("winner"), "handoff": baton_ho, "output_path": str(b_ws.output_path)})
        if baton_ho["control"] == "NEEDS_HUMAN" or baton_res.get("status") == "needs_human":
            return {"ok": True, "status": "needs_human", "baton_id": b_id, "last_winner": last_winner, "adopted_families": sorted(adopted_families), "payload": {"status": "NEEDS_HUMAN", "batons": baton_records, "last_handoff": baton_ho}}
        if baton_ho["control"] == "DONE_ALL":
            stopped_early = True
            break

    return {
        "ok": True, "status": "succeeded", "last_winner": last_winner, "adopted_families": sorted(adopted_families), "step_tier": step_tier,
        "completed_batons": len(baton_records), "stopped_early": stopped_early,
        "payload": {"status": "OK", "stopped_early": stopped_early, "completed_batons": len(baton_records), "planned_batons": len(raw_batons), "last_handoff": prev_handoff, "batons": baton_records},
    }

"""Core tier execution engine: ordered failover, bounded concurrency wait, locks, and JSON contract checks."""
from __future__ import annotations

import datetime as dt
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from .adapters import AgentAdapter, RunRequest, RunResult, build_adapters
from .prompt_builder import build_prompt
from .schema import (
    load_machine_config,
    load_repo_config,
    resolve_model_alias,
)
from .store import SchedulerStore
from .workspace import RunWorkspace, finalize_workspace, prepare_workspace, write_trace

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)


def extract_json_output(output_path: Path, response_text: str) -> dict[str, Any] | None:
    if output_path.is_file():
        try:
            parsed = json.loads(output_path.read_text(encoding="utf-8-sig"))
            if isinstance(parsed, dict):
                return parsed
        except (OSError, json.JSONDecodeError):
            pass

    text = (response_text or "").strip()
    if not text:
        return None
    candidates = _FENCED_JSON_RE.findall(text) + [text]
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text(json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def check_output_contract(payload: dict[str, Any] | None, contract: dict[str, Any] | None) -> list[str]:
    if not contract:
        return []
    if not isinstance(payload, dict):
        return ["Missing or invalid JSON object at OUTPUT_PATH"]
    errors: list[str] = []
    for key in contract.get("required_keys") or []:
        if key not in payload:
            errors.append(f"Missing required key '{key}' in output JSON")
    return errors


def _acquire_agent_slot(
    store: SchedulerStore,
    agent_name: str,
    max_concurrency: int,
    owner_run_id: str,
    wait_seconds: float,
    ttl_seconds: int,
) -> str:
    deadline = time.monotonic() + max(0.0, wait_seconds)
    prefix = f"agent:{agent_name}:"
    while True:
        for idx in range(max(1, max_concurrency)):
            lock_name = f"{prefix}{idx}"
            if store.acquire_lock(lock_name, owner_run_id, ttl_seconds=ttl_seconds):
                return lock_name
        if time.monotonic() >= deadline:
            return ""
        time.sleep(min(2.0, max(0.05, deadline - time.monotonic())))


def execute_tier_step(
    *,
    store: SchedulerStore,
    machine_cfg: dict[str, Any],
    repo_cfg: dict[str, Any],
    run_id: str,
    step_id: str,
    tier_name: str,
    prompt_text: str,
    ws: RunWorkspace,
    timeout_seconds: int,
    retry_index: int = 0,
    forbid_agents: set[str] | None = None,
    output_contract: dict[str, Any] | None = None,
    adapters: dict[str, AgentAdapter] | None = None,
    concurrency_wait_seconds: float | None = None,
    kind: str = "agent",
    allow_timeout_recovery: bool = False,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    tiers = repo_cfg.get("tiers") or {}
    tier_obj = tiers.get(tier_name)
    if not isinstance(tier_obj, dict):
        raise ValueError(f"Tier '{tier_name}' not found in repo scheduler.yaml")

    forbid = {a.strip().lower() for a in (forbid_agents or set()) if a.strip()}
    candidates = [
        st for st in (tier_obj.get("steps") or [])
        if isinstance(st, dict)
        and st.get("enabled", True) is not False
        and str(st.get("agent") or "").strip().lower() not in forbid
    ]

    step_run_id = store.create_step_run(
        run_id=run_id,
        step_id=step_id,
        kind=kind,
        tier_used=tier_name,
        retry_index=retry_index,
        now_utc=now_utc,
    )
    t_step = time.monotonic()
    if not candidates:
        err = f"No enabled candidates in tier '{tier_name}' (forbid={sorted(forbid)})"
        store.finish_step_run(step_run_id, status="failed", error_summary=err, elapsed_seconds=0.0, now_utc=now_utc)
        return {"ok": False, "step_run_id": step_run_id, "error": err, "attempts": []}

    adapter_map = adapters or build_adapters(machine_cfg)
    agents_cfg = machine_cfg.get("agents") or {}
    wait_s = (
        float(concurrency_wait_seconds)
        if concurrency_wait_seconds is not None
        else float((machine_cfg.get("runtime") or {}).get("concurrency_wait_seconds", 120))
    )

    attempts_log: list[dict[str, Any]] = []
    error_parts: list[str] = []
    deadline_mono = time.monotonic() + max(5.0, float(timeout_seconds))
    raw_ratio = (repo_cfg.get("defaults") or {}).get("first_attempt_budget_ratio", 0.65)
    budget_ratio = min(0.85, max(0.35, float(raw_ratio)))

    for seq, target in enumerate(candidates, 1):
        remaining_s = deadline_mono - time.monotonic()
        if remaining_s < 2.0:
            raw_err = f"overall deadline ({timeout_seconds}s) exhausted before attempt {seq}"
            error_parts.append(f"{target['agent']}/{target['model']}: {raw_err}")
            break
        agent_name = str(target["agent"]).strip().lower()
        acfg = agents_cfg.get(agent_name) or {}
        if acfg.get("enabled", True) is False:
            raw_err = f"agent '{agent_name}' disabled in machine config.yaml"
            store.record_attempt(
                step_run_id=step_run_id, seq=seq, agent=agent_name, model=str(target["model"]),
                effort=str(target.get("effort") or ""), exit_code=-2, error_kind="disabled",
                raw_error=raw_err, session_id="", elapsed_seconds=0.0, now_utc=now_utc,
            )
            attempts_log.append({"seq": seq, "agent": agent_name, "model": target["model"], "error": raw_err})
            error_parts.append(f"{agent_name}/{target['model']}: {raw_err}")
            continue

        adapter = adapter_map.get(agent_name)
        if adapter is None:
            raw_err = f"no adapter registered for '{agent_name}'"
            error_parts.append(f"{agent_name}: {raw_err}")
            continue

        resolved_model = resolve_model_alias(machine_cfg, str(target["model"]).strip())
        effort = str(target.get("effort") or "").strip()
        binary_override = str(acfg.get("binary") or "").strip()
        max_conc = int(acfg.get("max_concurrency") or 4)
        slot_owner = f"{run_id}:{step_run_id}:{seq}"
        slot_lock = _acquire_agent_slot(
            store, agent_name, max_conc, slot_owner, wait_s, ttl_seconds=timeout_seconds + 120
        )
        if not slot_lock:
            raw_err = f"concurrency limit ({max_conc}) busy after waiting {int(wait_s)}s"
            store.record_attempt(
                step_run_id=step_run_id, seq=seq, agent=agent_name, model=resolved_model,
                effort=effort, exit_code=-3, error_kind="concurrency_busy",
                raw_error=raw_err, session_id="", elapsed_seconds=wait_s, now_utc=now_utc,
            )
            attempts_log.append({"seq": seq, "agent": agent_name, "model": resolved_model, "effort": effort, "error": raw_err})
            error_parts.append(f"{agent_name}/{resolved_model}: {raw_err}")
            continue

        try:
            if ws.output_path.is_file():
                ws.output_path.unlink()
            att_dir = ws.run_dir / f"attempt-{step_id}-{retry_index}-{seq}"
            rem_now = max(5.0, deadline_mono - time.monotonic())
            has_backup = any(
                (agents_cfg.get(str(c.get("agent") or "").strip().lower()) or {}).get("enabled", True) is not False
                for c in candidates[seq:]
            )
            explicit_cap = target.get("timeout_seconds")
            if isinstance(explicit_cap, (int, float)) and explicit_cap > 0:
                attempt_budget = max(5, int(min(rem_now, float(explicit_cap))))
            elif has_backup and rem_now >= 120.0:
                attempt_budget = max(60, int(rem_now * budget_ratio))
            else:
                attempt_budget = max(5, int(min(timeout_seconds, rem_now)))
            req = RunRequest(
                model=resolved_model,
                effort=effort,
                prompt=prompt_text,
                cwd=ws.cwd,
                timeout_seconds=attempt_budget,
                output_dir=att_dir,
            )
            res: RunResult = adapter.run(req, binary_override=binary_override)
        finally:
            store.release_lock(slot_lock, slot_owner)

        recovered_after_timeout = False
        if res.ok:
            payload = extract_json_output(ws.output_path, res.output_text)
        elif allow_timeout_recovery and res.error_kind == "timeout" and ws.output_path.is_file():
            salvaged = extract_json_output(ws.output_path, "")
            recovered_after_timeout = isinstance(salvaged, dict) and not check_output_contract(salvaged, output_contract)
            payload = salvaged if recovered_after_timeout else None
        else:
            payload = None

        contract_errs = check_output_contract(payload, output_contract) if (res.ok or recovered_after_timeout) else []
        att_ok = (res.ok or recovered_after_timeout) and not contract_errs
        rec_msg = f"recovered valid OUTPUT_PATH JSON after {res.elapsed_seconds:.0f}s timeout"
        raw_err = rec_msg if recovered_after_timeout else ("" if att_ok else ("; ".join(contract_errs) if contract_errs else res.raw_error))
        err_kind = "recovered_timeout" if recovered_after_timeout else ("" if att_ok else ("contract_error" if contract_errs else res.error_kind))
        rc_eff = 0 if recovered_after_timeout else res.exit_code
        store.record_attempt(
            step_run_id=step_run_id, seq=seq, agent=agent_name, model=resolved_model, effort=effort,
            exit_code=rc_eff, error_kind=err_kind, raw_error=raw_err, session_id=res.session_id,
            elapsed_seconds=res.elapsed_seconds, now_utc=now_utc,
        )
        attempts_log.append({
            "seq": seq, "agent": agent_name, "model": resolved_model, "effort": effort, "ok": att_ok,
            "recovered_after_timeout": recovered_after_timeout, "exit_code": rc_eff, "error_kind": err_kind,
            "raw_error": raw_err, "session_id": res.session_id, "elapsed_seconds": round(res.elapsed_seconds, 3),
        })
        if att_ok:
            st_status = "needs_human" if (isinstance(payload, dict) and str(payload.get("status") or "").upper() == "NEEDS_HUMAN") else "succeeded"
            store.finish_step_run(step_run_id, status=st_status, output_path=str(ws.output_path) if ws.output_path.is_file() else "", elapsed_seconds=time.monotonic() - t_step, now_utc=now_utc)
            return {"ok": True, "status": st_status, "recovered_after_timeout": recovered_after_timeout, "step_run_id": step_run_id, "winner": {"agent": agent_name, "model": resolved_model, "effort": effort, "session_id": res.session_id}, "output_text": res.output_text, "output_json": payload, "attempts": attempts_log}
        error_parts.append(f"{agent_name}/{resolved_model}: {raw_err or f'exit={res.exit_code}'}")

    joined_err = " | ".join(error_parts)
    exec_attempts = [a for a in attempts_log if a.get("error_kind")]
    all_quota = bool(exec_attempts) and all(a.get("error_kind") == "auth_or_quota" for a in exec_attempts)
    final_fail_status = "deferred_quota" if all_quota else "failed"
    store.finish_step_run(
        step_run_id,
        status=final_fail_status,
        error_summary=joined_err,
        elapsed_seconds=time.monotonic() - t_step,
        now_utc=now_utc,
    )
    return {
        "ok": False,
        "status": final_fail_status,
        "step_run_id": step_run_id,
        "error": joined_err,
        "attempts": attempts_log,
    }


def exec_tier(
    *,
    repo_root: str | Path,
    tier_name: str,
    prompt_text: str,
    home_dir: str | Path | None = None,
    task_id: str = "adhoc-exec",
    workspace_mode: str | None = None,
    input_data: Any = None,
    explicit_output_path: str | Path | None = None,
    forbid_agents: list[str] | None = None,
    preload_skills: list[str] | None = None,
    output_contract: dict[str, Any] | None = None,
    locks: list[str] | None = None,
    timeout_seconds: int | None = None,
    adapters: dict[str, AgentAdapter] | None = None,
    concurrency_wait_seconds: float | None = None,
    allow_timeout_recovery: bool = False,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Unified single-step Agent execution primitive (`agent-scheduler exec`)."""
    m_cfg = load_machine_config(home_dir).data
    r_cfg = load_repo_config(repo_root).data
    store = SchedulerStore(home_dir)
    repo_id = str((r_cfg.get("project") or {}).get("id") or Path(repo_root).name)
    tz_name = str((r_cfg.get("project") or {}).get("timezone") or "UTC")
    ws_mode = workspace_mode or str((r_cfg.get("defaults") or {}).get("workspace") or "repo")
    timeout_s = int(timeout_seconds or (m_cfg.get("runtime") or {}).get("default_timeout_seconds", 900))

    run_id = f"run-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
    ws = prepare_workspace(
        repo_root=repo_root,
        run_id=run_id,
        mode=ws_mode,
        input_data=input_data,
        explicit_output_path=explicit_output_path,
    )
    store.create_run(
        run_id=run_id,
        repo_id=repo_id,
        task_id=task_id,
        trigger_kind="exec",
        run_dir=str(ws.run_dir),
        output_path=str(ws.output_path),
        artifacts_dir=str(ws.artifacts_dir),
        now_utc=now_utc,
    )

    acquired_locks: list[str] = []
    t0 = time.monotonic()
    try:
        for lname in locks or []:
            if not store.acquire_lock(f"res:{lname}", run_id, ttl_seconds=timeout_s + 120, now_utc=now_utc):
                err = f"resource lock '{lname}' is currently busy"
                store.finish_run(run_id, status="skipped", summary=err, elapsed_seconds=time.monotonic() - t0, now_utc=now_utc)
                return {"ok": False, "run_id": run_id, "status": "skipped", "error": err, "next_action": "Retry after lock holder completes."}
            acquired_locks.append(f"res:{lname}")

        tier_hint = str(((r_cfg.get("tiers") or {}).get(tier_name) or {}).get("prompt_hint") or "")
        assembled = build_prompt(
            base_prompt=prompt_text,
            ws=ws,
            tier_prompt_hint=tier_hint,
            preload_skills=preload_skills,
            now_utc=now_utc,
            timezone_name=tz_name,
        )
        step_res = execute_tier_step(
            store=store,
            machine_cfg=m_cfg,
            repo_cfg=r_cfg,
            run_id=run_id,
            step_id="exec",
            tier_name=tier_name,
            prompt_text=assembled,
            ws=ws,
            timeout_seconds=timeout_s,
            forbid_agents=set(forbid_agents or []),
            output_contract=output_contract,
            adapters=adapters,
            concurrency_wait_seconds=concurrency_wait_seconds,
            allow_timeout_recovery=allow_timeout_recovery,
            now_utc=now_utc,
        )
        elapsed = time.monotonic() - t0
        ws_meta = finalize_workspace(ws)
        final_status = str(step_res.get("status") or ("succeeded" if step_res["ok"] else "failed"))
        summary = (
            f"winner={step_res['winner']['agent']}/{step_res['winner']['model']}"
            if step_res["ok"]
            else str(step_res.get("error") or "failed")
        )
        store.finish_run(run_id, status=final_status, summary=summary, elapsed_seconds=elapsed, now_utc=now_utc)
        result = {
            "ok": bool(step_res["ok"]),
            "run_id": run_id,
            "repo_id": repo_id,
            "status": final_status,
            "elapsed_seconds": round(elapsed, 3),
            "run_dir": str(ws.run_dir),
            "output_path": str(ws.output_path),
            "artifacts_dir": str(ws.artifacts_dir),
            "workspace": ws_meta,
            "winner": step_res.get("winner"),
            "summary": summary,
            "attempts": step_res.get("attempts") or [],
            "next_action": (
                "Read output_path to review structured results."
                if step_res["ok"]
                else "Inspect attempts[].raw_error or rerun with a stronger tier."
            ),
        }
        write_trace(ws, result)
        return result
    finally:
        for lname in acquired_locks:
            store.release_lock(lname, run_id)

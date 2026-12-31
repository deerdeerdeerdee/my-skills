"""Core tier execution engine: dual-pool admission reservation, epoch-fenced locks, deadline narrowing, and adoption lineage."""
from __future__ import annotations

import datetime as dt
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .adapters import AgentAdapter, RunRequest, RunResult, build_adapters
from .budget import budget_scope_context, merge_cost_policy, normalize_model_family, resolve_budget_scope_id, resolve_cost_pool
from .plan import remaining_budget_seconds, resolve_parent_deadline, sha256_file, sha256_text
from .prompt_builder import build_prompt
from .schema import load_machine_config, load_repo_config, resolve_model_alias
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
    return [f"Missing required key '{k}' in output JSON" for k in (contract.get("required_keys") or []) if k not in payload]


def _extract_valid_contract_bytes(output_path: Path, output_contract: dict[str, Any] | None) -> tuple[bytes, dict[str, Any] | None]:
    try:
        raw = output_path.read_bytes()
    except OSError:
        return b"", None
    if not raw:
        return b"", None
    parsed = extract_json_output(output_path, "")
    if isinstance(parsed, dict) and not check_output_contract(parsed, output_contract):
        return raw, parsed
    return raw, None


def _acquire_agent_slot(
    store: SchedulerStore, agent_name: str, max_concurrency: int, owner_run_id: str, wait_seconds: float,
    ttl_seconds: int, *, priority: str = "normal", reserved_realtime_slots: int = 1, now_utc: dt.datetime | None = None,
) -> tuple[str, int]:
    total, res_rt, prio = max(1, int(max_concurrency)), max(0, int(reserved_realtime_slots)), str(priority or "normal").strip().lower()
    slot_indices = list(range(max(1, total - res_rt))) if (prio == "background_batch" and total > 1 and res_rt > 0) else (list(reversed(range(total))) if prio == "realtime" else list(range(total)))
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    while True:
        for idx in slot_indices:
            lock_name = f"agent:{agent_name}:{idx}"
            ep = store.acquire_lock_lease(lock_name, owner_run_id, ttl_seconds=ttl_seconds, now_utc=now_utc)
            if ep > 0:
                return lock_name, ep
        if time.monotonic() >= deadline:
            return "", 0
        time.sleep(min(2.0, max(0.05, deadline - time.monotonic())))


def execute_tier_step(
    *, store: SchedulerStore, machine_cfg: dict[str, Any], repo_cfg: dict[str, Any], run_id: str, step_id: str,
    tier_name: str, prompt_text: str, ws: RunWorkspace, timeout_seconds: int, retry_index: int = 0,
    forbid_agents: set[str] | None = None, forbid_families: set[str] | None = None,
    required_mcps: list[str] | None = None, output_contract: dict[str, Any] | None = None,
    adapters: dict[str, AgentAdapter] | None = None, concurrency_wait_seconds: float | None = None,
    kind: str = "agent", allow_timeout_recovery: bool = False, idle_timeout_seconds: int | None = None,
    liveness: dict[str, Any] | None = None, watch_paths: list[str | Path] | tuple[Path, ...] | None = None,
    max_cost_usd: float = 0.0, renew_locks: list[str] | None = None,
    renew_lock_leases: list[tuple[str, int]] | None = None, extra_renew_fn: Callable[[], Any] | None = None,
    abort_failover_check: Callable[[], str] | None = None, progress_callback: Callable[[str], None] | None = None,
    allow_elite: bool | None = None, budget_scope_id: str = "", priority: str = "normal",
    parent_deadline_utc: dt.datetime | None = None, input_fingerprint: str = "",
    heartbeat_tick_interval: float = 60.0, now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    tiers = repo_cfg.get("tiers") or {}
    tier_obj = tiers.get(tier_name)
    if not isinstance(tier_obj, dict):
        raise ValueError(f"Tier '{tier_name}' not found in repo scheduler.yaml")
    forbid = {a.strip().lower() for a in (forbid_agents or set()) if a.strip()}
    forbid_fams = {normalize_model_family(f) or f.strip().lower() for f in (forbid_families or set()) if str(f).strip()}
    cpol = merge_cost_policy(repo_cfg)
    eff_allow_elite = bool(allow_elite) if allow_elite is not None else (bool(cpol["default_allow_elite"]) if cpol["configured"] else True)
    el_cfg, sub_cfg = cpol["elite"], cpol["subscription"]
    bscope = str(budget_scope_id or "").strip()

    candidates = [
        st for st in (tier_obj.get("steps") or [])
        if isinstance(st, dict) and st.get("enabled", True) is not False
        and str(st.get("agent") or "").strip().lower() not in forbid
    ]
    step_run_id = store.create_step_run(
        run_id=run_id, step_id=step_id, kind=kind, tier_used=tier_name,
        retry_index=retry_index, input_fingerprint=input_fingerprint, now_utc=now_utc,
    )
    t_step = time.monotonic()
    if not candidates:
        err = f"No enabled candidates in tier '{tier_name}' (forbid={sorted(forbid)})"
        store.finish_step_run(step_run_id, status="failed", error_summary=err, elapsed_seconds=0.0, now_utc=now_utc)
        return {"ok": False, "step_run_id": step_run_id, "error": err, "attempts": []}

    adapter_map = adapters or build_adapters(machine_cfg)
    agents_cfg, rt_cfg = (machine_cfg.get("agents") or {}), (machine_cfg.get("runtime") or {})
    wait_s = float(concurrency_wait_seconds) if concurrency_wait_seconds is not None else float(rt_cfg.get("concurrency_wait_seconds", 120))
    res_rt_slots = int(rt_cfg.get("reserved_realtime_slots", 1))
    idle_s = int(idle_timeout_seconds) if idle_timeout_seconds is not None else int(rt_cfg.get("idle_timeout_seconds", 240))
    loop_rep, loop_err = int(rt_cfg.get("loop_repeat_threshold", 4)), int(rt_cfg.get("loop_error_threshold", 6))
    attempts_log: list[dict[str, Any]] = []
    error_parts: list[str] = []
    prev_att_dir, prev_was_lease_lost = None, False
    last_valid_snap: tuple[bytes, dict[str, Any]] | None = None
    all_breaker_open = bool(candidates) and all(
        store.is_breaker_open(str(c["agent"]).strip().lower(), resolve_model_alias(machine_cfg, str(c["model"]).strip()), now_utc=now_utc) is not None
        for c in candidates
    )

    for seq, target in enumerate(candidates, 1):
        agent_name = str(target["agent"]).strip().lower()
        resolved_model = resolve_model_alias(machine_cfg, str(target["model"]).strip())
        cand_family = normalize_model_family(resolved_model, agent_name)
        if cand_family and cand_family in forbid_fams:
            continue
        cost_pool = resolve_cost_pool(agent_name, resolved_model, cpol)
        effort = str(target.get("effort") or "").strip()

        acfg = agents_cfg.get(agent_name) or {}
        if acfg.get("enabled", True) is False:
            raw_err = f"agent '{agent_name}' disabled in machine config.yaml"
            store.record_attempt(step_run_id=step_run_id, seq=seq, agent=agent_name, model=resolved_model, effort=effort, exit_code=-2, error_kind="disabled", raw_error=raw_err, session_id="", elapsed_seconds=0.0, cost_pool=cost_pool, budget_scope_id=bscope, now_utc=now_utc)
            attempts_log.append({"seq": seq, "agent": agent_name, "model": resolved_model, "error_kind": "disabled", "error": raw_err})
            error_parts.append(f"{agent_name}/{resolved_model}: {raw_err}")
            continue

        adapter = adapter_map.get(agent_name)
        if adapter is None:
            error_parts.append(f"{agent_name}: no adapter registered for '{agent_name}'")
            continue

        if not all_breaker_open:
            brk = store.is_breaker_open(agent_name, resolved_model, now_utc=now_utc)
            if brk is not None:
                raw_err = f"circuit breaker open until {brk['open_until_utc']} ({brk['error_kind']})"
                store.record_attempt(step_run_id=step_run_id, seq=seq, agent=agent_name, model=resolved_model, effort=effort, exit_code=-4, error_kind="breaker_open", raw_error=raw_err, session_id="", elapsed_seconds=0.0, cost_pool=cost_pool, budget_scope_id=bscope, now_utc=now_utc)
                attempts_log.append({"seq": seq, "agent": agent_name, "model": resolved_model, "error_kind": "breaker_open", "raw_error": raw_err})
                error_parts.append(f"{agent_name}/{resolved_model}: {raw_err}")
                continue

        binary_override = str(acfg.get("binary") or "").strip()
        req_mcp_set = {str(m).strip() for m in (required_mcps or []) if str(m).strip()}
        if req_mcp_set:
            avail_mcps = set(adapter.list_mcps(binary_override)) if hasattr(adapter, "list_mcps") else set()
            missing_mcps = sorted(req_mcp_set - avail_mcps)
            if missing_mcps:
                raw_err = f"missing required MCP(s): {', '.join(missing_mcps)}"
                store.record_attempt(step_run_id=step_run_id, seq=seq, agent=agent_name, model=resolved_model, effort=effort, exit_code=-5, error_kind="missing_mcp", raw_error=raw_err, session_id="", elapsed_seconds=0.0, cost_pool=cost_pool, budget_scope_id=bscope, now_utc=now_utc)
                attempts_log.append({"seq": seq, "agent": agent_name, "model": resolved_model, "effort": effort, "error_kind": "missing_mcp", "raw_error": raw_err})
                error_parts.append(f"{agent_name}/{resolved_model}: {raw_err}")
                continue

        # FC-7: Monotonic parent deadline narrowing before starting each candidate
        cur_now = (now_utc + dt.timedelta(seconds=time.monotonic() - t_step)) if now_utc is not None else None
        raw_rem_s = remaining_budget_seconds(parent_deadline_utc, now_utc=cur_now, reserve_margin_seconds=0.0)
        if raw_rem_s is not None and raw_rem_s < 45.0:
            raw_err = f"parent_deadline_exhausted: only {max(0.0, raw_rem_s):.1f}s remaining (<45s threshold)"
            error_parts.append(raw_err)
            break
        rem_s = max(5.0, raw_rem_s - 30.0) if raw_rem_s is not None else None

        max_conc, lv = int(acfg.get("max_concurrency") or 4), (liveness if isinstance(liveness, dict) else {})
        explicit_cap = target.get("timeout_seconds")
        attempt_budget = max(5, int(explicit_cap)) if isinstance(explicit_cap, (int, float)) and explicit_cap > 0 else max(5, int(timeout_seconds))
        hard_cap = max(attempt_budget, int(lv.get("hard_ceiling_sec") or 0))
        eff_wait_s = wait_s
        if rem_s is not None:
            cap_i = max(5, int(round(rem_s)))
            attempt_budget = min(attempt_budget, cap_i)
            hard_cap = min(hard_cap, cap_i)
            eff_wait_s = min(eff_wait_s, max(0.0, rem_s - 5.0))

        # Tx1: Acquire epoch-fenced slot lock (fast lane preserved for realtime)
        slot_owner = f"{run_id}:{step_run_id}:{seq}"
        slot_lock, slot_epoch = _acquire_agent_slot(
            store, agent_name, max_conc, slot_owner, eff_wait_s, ttl_seconds=300,
            priority=priority, reserved_realtime_slots=res_rt_slots, now_utc=now_utc,
        )
        if not slot_lock:
            raw_err = f"concurrency limit ({max_conc}) busy after waiting {int(eff_wait_s)}s"
            store.record_attempt(step_run_id=step_run_id, seq=seq, agent=agent_name, model=resolved_model, effort=effort, exit_code=-3, error_kind="concurrency_busy", raw_error=raw_err, session_id="", elapsed_seconds=eff_wait_s, cost_pool=cost_pool, budget_scope_id=bscope, now_utc=now_utc)
            attempts_log.append({"seq": seq, "agent": agent_name, "model": resolved_model, "effort": effort, "error_kind": "concurrency_busy", "error": raw_err})
            error_parts.append(f"{agent_name}/{resolved_model}: {raw_err}")
            continue

        # Tx2: Single-connection pre-dispatch budget admission & reservation (FC-2)
        reserve_usd = float(el_cfg.get("per_attempt_max_usd", 1.50))
        if float(max_cost_usd or 0.0) >= float(el_cfg.get("strategic_per_attempt_max_usd", 3.00)):
            reserve_usd = float(el_cfg.get("strategic_per_attempt_max_usd", 3.00))
        enforce_caps = bool(cpol["configured"])
        resv = store.reserve_attempt(
            step_run_id=step_run_id, seq=seq, agent=agent_name, model=resolved_model, effort=effort,
            cost_pool=cost_pool, budget_scope_id=bscope, allow_elite=eff_allow_elite, reserve_usd=reserve_usd,
            per_scope_max_usd=float(el_cfg.get("per_scope_max_usd", 3.50)) if enforce_caps else 0.0,
            daily_max_usd=float(el_cfg.get("daily_max_usd", 12.00)) if enforce_caps else 0.0,
            daily_max_unobserved=int(el_cfg.get("daily_max_unobserved_attempts", el_cfg.get("daily_max_unobserved", 3))) if enforce_caps else 0,
            subscription_daily_max_calls=int(sub_cfg.get("daily_max_calls", 120)) if enforce_caps else 0,
            timezone_name=str(cpol.get("timezone") or "Asia/Shanghai"), now_utc=now_utc,
        )
        if not resv["ok"]:
            store.release_lock(slot_lock, slot_owner, lease_epoch=slot_epoch)
            attempts_log.append({
                "seq": seq, "agent": agent_name, "model": resolved_model, "effort": effort,
                "exit_code": resv["exit_code"], "error_kind": resv["error_kind"], "raw_error": resv["raw_error"],
                "cost_pool": cost_pool, "is_adopted": 0,
            })
            error_parts.append(f"{agent_name}/{resolved_model}: {resv['raw_error']}")
            continue

        attempt_id = str(resv["attempt_id"])
        last_prog_t = [0.0]
        active_mon: list[Any] = [None]
        lease_lost = [False]

        def _on_prog(step_n: int, tool_n: str) -> None:
            now_m = time.monotonic()
            if now_m - last_prog_t[0] < 2.0:
                return
            last_prog_t[0] = now_m
            lbl = f"{agent_name} · Step {step_n}" + (f" · {tool_n}" if tool_n else "")
            try:
                if progress_callback is not None:
                    progress_callback(lbl)
                else:
                    store.update_run_progress(run_id, lbl)
            except Exception:
                pass

        def _on_hb(_elapsed: float) -> None:
            ok_all = True
            try:
                if not store.renew_lock(slot_lock, slot_owner, ttl_seconds=300, lease_epoch=slot_epoch):
                    ok_all = False
                for rl_name, rl_ep in renew_lock_leases or []:
                    if not store.renew_lock(rl_name, run_id, ttl_seconds=300, lease_epoch=rl_ep):
                        ok_all = False
                for rl in renew_locks or []:
                    if not store.renew_lock(rl, run_id, ttl_seconds=300):
                        ok_all = False
                if callable(extra_renew_fn):
                    rv = extra_renew_fn()
                    if (isinstance(rv, dict) and not bool(rv.get("ok", True))) or (not isinstance(rv, dict) and rv is False):
                        ok_all = False
            except Exception:
                ok_all = False
            if not ok_all:
                lease_lost[0] = True
                if active_mon[0] is not None:
                    active_mon[0].abort("lease_lost", "lost slot or business claim lease during heartbeat")

        try:
            if ws.output_path.is_file():
                if prev_att_dir is not None and not prev_was_lease_lost:
                    raw_prev, prev_parsed = _extract_valid_contract_bytes(ws.output_path, output_contract)
                    if raw_prev:
                        prev_att_dir.mkdir(parents=True, exist_ok=True)
                        (prev_att_dir / "partial-output.json").write_bytes(raw_prev)
                        if prev_parsed is not None:
                            last_valid_snap = (raw_prev, prev_parsed)
                ws.output_path.unlink()
            safe_step = re.sub(r"[^A-Za-z0-9._-]+", "_", step_id).strip("_") or "step"
            att_dir = ws.run_dir / f"attempt-{safe_step}-{retry_index}-{seq}"
            supports_stream = adapter.capabilities().supports_stream_events if hasattr(adapter, "capabilities") else True
            eff_idle = int(lv.get("heartbeat_timeout_sec") or lv.get("idle_timeout_seconds") or idle_s)
            w_paths = tuple(Path(p) for p in (watch_paths if watch_paths is not None else (ws.output_path,)))
            eff_max_cost = 0.0 if (enforce_caps and cost_pool == "abundant") else float(max_cost_usd or lv.get("max_cost_usd") or 0.0)
            req = RunRequest(
                model=resolved_model, effort=effort, prompt=prompt_text, cwd=ws.cwd, timeout_seconds=attempt_budget,
                output_dir=att_dir, idle_timeout_seconds=eff_idle if supports_stream else 0,
                loop_repeat_threshold=int(lv.get("window_repeat_limit") or loop_rep) if supports_stream else 0,
                loop_error_threshold=loop_err if supports_stream else 0,
                allowed_mcps=tuple(sorted(req_mcp_set)), on_progress=_on_prog,
                first_event_grace_seconds=int(lv.get("first_event_grace_sec") or 0) if supports_stream else 0,
                soft_lease_seconds=min(int(lv.get("soft_lease_sec") or 0), hard_cap) if int(lv.get("soft_lease_sec") or 0) > 0 else 0,
                lease_extend_seconds=int(lv.get("lease_extend_sec") or 0), hard_ceiling_seconds=hard_cap,
                window_size=int(lv.get("window_size") or 10),
                consecutive_error_limit=int(lv.get("consecutive_error_limit") or 0) if supports_stream else 0,
                max_steps_without_output=int(lv.get("max_steps_without_output") or 0) if supports_stream else 0,
                max_cost_usd=eff_max_cost, watch_paths=w_paths, on_heartbeat_tick=_on_hb,
                on_monitor_ready=lambda m: active_mon.__setitem__(0, m), heartbeat_tick_interval=heartbeat_tick_interval,
            )
            res: RunResult = adapter.run(req, binary_override=binary_override)
        finally:
            store.release_lock(slot_lock, slot_owner, lease_epoch=slot_epoch)

        prev_att_dir = att_dir
        prev_was_lease_lost = bool(lease_lost[0] or res.error_kind == "lease_lost")
        recovered_after_timeout = False
        if lease_lost[0] or res.error_kind == "lease_lost":
            payload = None
        elif res.ok:
            payload = extract_json_output(ws.output_path, res.output_text)
        elif allow_timeout_recovery and res.error_kind in ("timeout", "lease_expired") and ws.output_path.is_file():
            salvaged = extract_json_output(ws.output_path, "")
            recovered_after_timeout = isinstance(salvaged, dict) and not check_output_contract(salvaged, output_contract)
            payload = salvaged if recovered_after_timeout else None
        else:
            payload = None

        contract_errs = check_output_contract(payload, output_contract) if ((res.ok or recovered_after_timeout) and not lease_lost[0]) else []
        att_ok = (res.ok or recovered_after_timeout) and (not contract_errs) and (not lease_lost[0])
        rec_msg = f"recovered valid OUTPUT_PATH JSON after {res.elapsed_seconds:.0f}s {res.error_kind}"
        if lease_lost[0] or res.error_kind == "lease_lost":
            err_kind, raw_err, rc_eff = "lease_lost", (res.raw_error or "lost slot or business claim lease"), -10
        elif recovered_after_timeout:
            err_kind, raw_err, rc_eff = "recovered_timeout", rec_msg, 0
        elif att_ok:
            err_kind, raw_err, rc_eff = "", "", 0
        elif contract_errs:
            # F10: Never record exit_code=0 on contract_error!
            err_kind, raw_err, rc_eff = "contract_error", "; ".join(contract_errs), -8
        else:
            err_kind, raw_err, rc_eff = res.error_kind, res.raw_error, (res.exit_code if res.exit_code != 0 else -1)

        out_sha = (sha256_file(ws.output_path) or sha256_text(res.output_text)) if att_ok else ""
        if att_ok:
            store.record_breaker_success(agent_name, resolved_model, now_utc=now_utc)
        elif err_kind in ("auth_or_quota", "protocol_broken", "model_invalid"):
            store.record_breaker_failure(agent_name, resolved_model, err_kind, raw_err, now_utc=now_utc)

        settled = store.settle_attempt(
            attempt_id, exit_code=rc_eff, error_kind=err_kind, raw_error=raw_err, session_id=res.session_id,
            elapsed_seconds=res.elapsed_seconds, input_tokens=res.input_tokens, output_tokens=res.output_tokens,
            cache_read_tokens=res.cache_read_tokens, est_cost_usd=res.est_cost_usd, is_adopted=att_ok,
            output_sha256=out_sha, prompt_chars=len(prompt_text), output_chars=len(res.output_text or ""),
            unobserved_floor_usd=float(el_cfg.get("unobserved_min_floor_usd", 0.25)),
        )
        eff_cost = float(settled.get("est_cost_usd", res.est_cost_usd))
        attempts_log.append({
            "attempt_id": attempt_id, "seq": seq, "agent": agent_name, "model": resolved_model, "family": cand_family,
            "effort": effort, "ok": att_ok, "is_adopted": 1 if att_ok else 0, "cost_pool": cost_pool,
            "recovered_after_timeout": recovered_after_timeout, "exit_code": rc_eff, "error_kind": err_kind,
            "raw_error": raw_err, "session_id": res.session_id, "elapsed_seconds": round(res.elapsed_seconds, 3),
            "input_tokens": res.input_tokens, "output_tokens": res.output_tokens, "cache_read_tokens": res.cache_read_tokens,
            "est_cost_usd": eff_cost, "is_cost_observed": settled.get("is_cost_observed", 1), "output_sha256": out_sha,
        })
        if att_ok:
            st_status = "needs_human" if (isinstance(payload, dict) and str(payload.get("status") or "").upper() == "NEEDS_HUMAN") else "succeeded"
            store.finish_step_run(step_run_id, status=st_status, output_path=str(ws.output_path) if ws.output_path.is_file() else "", elapsed_seconds=time.monotonic() - t_step, adopted_attempt_id=attempt_id, adopted_family=cand_family, output_sha256=out_sha, now_utc=now_utc)
            return {
                "ok": True, "status": st_status, "recovered_after_timeout": recovered_after_timeout,
                "step_run_id": step_run_id, "output_sha256": out_sha,
                "winner": {"attempt_id": attempt_id, "agent": agent_name, "model": resolved_model, "family": cand_family, "effort": effort, "session_id": res.session_id, "cost_pool": cost_pool, "output_sha256": out_sha},
                "output_text": res.output_text, "output_json": payload, "attempts": attempts_log, "usage": _sum_usage(attempts_log),
            }
        error_parts.append(f"{agent_name}/{resolved_model}: {raw_err or f'exit={rc_eff}'}")
        if err_kind == "lease_lost":
            break
        if abort_failover_check is not None and seq < len(candidates):
            try:
                abort_msg = str(abort_failover_check() or "").strip()
            except Exception:
                abort_msg = ""
            if abort_msg:
                error_parts.append(f"failover_aborted: {abort_msg}")
                break

    joined_err = " | ".join(error_parts)
    exec_attempts = [a for a in attempts_log if a.get("error_kind")]
    if any(a.get("error_kind") == "lease_lost" for a in exec_attempts):
        final_fail_status = "aborted_lease_lost"
    elif exec_attempts and any(a.get("error_kind") in ("budget_fuse", "elite_cost_unobservable_fuse") for a in exec_attempts) and all(a.get("error_kind") in ("budget_fuse", "elite_cost_unobservable_fuse", "auth_or_quota", "breaker_open", "elite_not_authorized") for a in exec_attempts):
        final_fail_status = "deferred_budget_fuse"
    elif exec_attempts and all(a.get("error_kind") in ("auth_or_quota", "breaker_open") for a in exec_attempts) and any(a.get("error_kind") == "auth_or_quota" for a in exec_attempts):
        final_fail_status = "deferred_quota"
    else:
        final_fail_status = "failed"
    partial_restored = False
    if final_fail_status != "aborted_lease_lost" and last_valid_snap is not None:
        _, cur_parsed = _extract_valid_contract_bytes(ws.output_path, output_contract) if ws.output_path.is_file() else (b"", None)
        if cur_parsed is None:
            ws.output_path.parent.mkdir(parents=True, exist_ok=True)
            ws.output_path.write_bytes(last_valid_snap[0])
            partial_restored = True
    store.finish_step_run(step_run_id, status=final_fail_status, output_path=str(ws.output_path) if partial_restored else "", error_summary=joined_err, elapsed_seconds=time.monotonic() - t_step, now_utc=now_utc)
    return {"ok": False, "status": final_fail_status, "step_run_id": step_run_id, "error": joined_err, "attempts": attempts_log, "usage": _sum_usage(attempts_log), "partial_output_restored": partial_restored, "output_json": last_valid_snap[1] if partial_restored else None}


def _sum_usage(attempts_log: list[dict[str, Any]]) -> dict[str, Any]:
    return {k: (round(sum(float(a.get(k) or 0) for a in attempts_log), 6) if k == "est_cost_usd" else sum(int(a.get(k) or 0) for a in attempts_log)) for k in ("input_tokens", "output_tokens", "cache_read_tokens", "est_cost_usd")}


def exec_tier(
    *, repo_root: str | Path, tier_name: str, prompt_text: str, home_dir: str | Path | None = None,
    task_id: str = "adhoc-exec", workspace_mode: str | None = None, input_data: Any = None,
    explicit_output_path: str | Path | None = None, explicit_cwd: str | Path | None = None,
    forbid_agents: list[str] | None = None, forbid_families: list[str] | None = None,
    preload_skills: list[str] | None = None, required_mcps: list[str] | None = None,
    output_contract: dict[str, Any] | None = None, locks: list[str] | None = None,
    timeout_seconds: int | None = None, idle_timeout_seconds: int | None = None,
    liveness: dict[str, Any] | None = None, watch_paths: list[str | Path] | tuple[Path, ...] | None = None,
    max_cost_usd: float = 0.0, assemble_prompt: bool = True, adapters: dict[str, AgentAdapter] | None = None,
    concurrency_wait_seconds: float | None = None, allow_timeout_recovery: bool = False,
    abort_failover_check: Callable[[], str] | None = None, allow_elite: bool | None = None,
    budget_scope_id: str = "", priority: str = "normal", parent_deadline_utc: dt.datetime | None = None,
    extra_renew_fn: Callable[[], Any] | None = None, heartbeat_tick_interval: float = 60.0,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Unified single-step Agent execution primitive (`agent-scheduler exec`)."""
    m_cfg, r_cfg, store = load_machine_config(home_dir).data, load_repo_config(repo_root).data, SchedulerStore(home_dir)
    repo_id, tz_name = str((r_cfg.get("project") or {}).get("id") or Path(repo_root).name), str((r_cfg.get("project") or {}).get("timezone") or "UTC")
    ws_mode = workspace_mode or str((r_cfg.get("defaults") or {}).get("workspace") or "repo")
    timeout_s = int(timeout_seconds or (m_cfg.get("runtime") or {}).get("default_timeout_seconds", 900))
    bscope, eff_deadline = resolve_budget_scope_id(budget_scope_id, repo_id=repo_id, task_id=task_id), (parent_deadline_utc or resolve_parent_deadline(None, timeout_seconds=0, now_utc=now_utc))
    run_id = f"run-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
    ws = prepare_workspace(repo_root=repo_root, run_id=run_id, mode=ws_mode, input_data=input_data, explicit_output_path=explicit_output_path, explicit_cwd=explicit_cwd)
    store.create_run(run_id=run_id, repo_id=repo_id, task_id=task_id, trigger_kind="exec", run_dir=str(ws.run_dir), output_path=str(ws.output_path), artifacts_dir=str(ws.artifacts_dir), budget_scope_id=bscope, now_utc=now_utc)
    acquired_locks, t0 = [], time.monotonic()
    try:
        for lname in locks or []:
            if str(priority or "").strip().lower() == "background_batch" and "account-im" in str(lname).lower():
                err = "background_batch task is forbidden from acquiring resource:account-im"
                store.finish_run(run_id, status="failed", summary=err, elapsed_seconds=time.monotonic() - t0, now_utc=now_utc)
                return {"ok": False, "run_id": run_id, "status": "failed", "error": err}
            ep = store.acquire_lock_lease(f"res:{lname}", run_id, ttl_seconds=max(300, timeout_s + 120), now_utc=now_utc)
            if ep <= 0:
                err = f"resource lock '{lname}' is currently busy"
                store.finish_run(run_id, status="skipped", summary=err, elapsed_seconds=time.monotonic() - t0, now_utc=now_utc)
                return {"ok": False, "run_id": run_id, "status": "skipped", "error": err, "next_action": "Retry after lock holder completes."}
            acquired_locks.append((f"res:{lname}", ep))
        tier_hint = str(((r_cfg.get("tiers") or {}).get(tier_name) or {}).get("prompt_hint") or "")
        assembled = build_prompt(base_prompt=prompt_text, ws=ws, tier_prompt_hint=tier_hint, preload_skills=preload_skills, output_contract=output_contract, timeout_seconds=timeout_s, now_utc=now_utc, timezone_name=tz_name) if assemble_prompt else prompt_text
        with budget_scope_context(bscope):
            step_res = execute_tier_step(store=store, machine_cfg=m_cfg, repo_cfg=r_cfg, run_id=run_id, step_id="exec", tier_name=tier_name, prompt_text=assembled, ws=ws, timeout_seconds=timeout_s, forbid_agents=set(forbid_agents or []), forbid_families=set(forbid_families or []), required_mcps=required_mcps, output_contract=output_contract, adapters=adapters, concurrency_wait_seconds=concurrency_wait_seconds, allow_timeout_recovery=allow_timeout_recovery, idle_timeout_seconds=idle_timeout_seconds, liveness=liveness, watch_paths=watch_paths, max_cost_usd=max_cost_usd, renew_lock_leases=acquired_locks, extra_renew_fn=extra_renew_fn, abort_failover_check=abort_failover_check, allow_elite=allow_elite, budget_scope_id=bscope, priority=priority, parent_deadline_utc=eff_deadline, heartbeat_tick_interval=heartbeat_tick_interval, now_utc=now_utc)
        elapsed, ws_meta = time.monotonic() - t0, finalize_workspace(ws)
        final_status = str(step_res.get("status") or ("succeeded" if step_res["ok"] else "failed"))
        summary = f"winner={step_res['winner']['agent']}/{step_res['winner']['model']}" if step_res["ok"] else str(step_res.get("error") or "failed")
        store.finish_run(run_id, status=final_status, summary=summary, elapsed_seconds=elapsed, now_utc=now_utc)
        result = {"ok": bool(step_res["ok"]), "run_id": run_id, "repo_id": repo_id, "budget_scope_id": bscope, "status": final_status, "elapsed_seconds": round(elapsed, 3), "run_dir": str(ws.run_dir), "output_path": str(ws.output_path), "artifacts_dir": str(ws.artifacts_dir), "workspace": ws_meta, "winner": step_res.get("winner"), "output_text": step_res.get("output_text", ""), "output_json": step_res.get("output_json"), "usage": step_res.get("usage") or {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "est_cost_usd": 0.0}, "summary": summary, "attempts": step_res.get("attempts") or [], "next_action": "Read output_path to review structured results." if step_res["ok"] else "Inspect attempts[].raw_error or rerun with a stronger tier."}
        write_trace(ws, result)
        return result
    finally:
        for lname, lep in acquired_locks:
            store.release_lock(lname, run_id, lease_epoch=lep)


def exec_single_prompt(
    *, repo_root: str | Path, tier_name: str, prompt_text: str, task_id: str = "inline-role-step",
    workspace: str = "isolated", forbid_agents: list[str] | None = None, forbid_families: list[str] | None = None,
    required_mcps: list[str] | None = None, output_contract: dict[str, Any] | None = None,
    liveness: dict[str, Any] | None = None, watch_paths: list[str | Path] | tuple[Path, ...] | None = None,
    max_cost_usd: float = 0.0, assemble_prompt: bool = False, home_dir: str | Path | None = None,
    adapters: dict[str, AgentAdapter] | None = None, allow_elite: bool | None = None,
    budget_scope_id: str = "", priority: str = "normal", parent_deadline_utc: dt.datetime | None = None,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    lv = liveness if isinstance(liveness, dict) else {}
    return exec_tier(repo_root=repo_root, tier_name=tier_name, prompt_text=prompt_text, home_dir=home_dir, task_id=task_id, workspace_mode=workspace, forbid_agents=forbid_agents, forbid_families=forbid_families, required_mcps=required_mcps, output_contract=output_contract, timeout_seconds=int(lv.get("hard_ceiling_sec") or lv.get("soft_lease_sec") or 900), liveness=lv, watch_paths=watch_paths, max_cost_usd=max_cost_usd, assemble_prompt=assemble_prompt, adapters=adapters, allow_elite=allow_elite, budget_scope_id=budget_scope_id, priority=priority, parent_deadline_utc=parent_deadline_utc, now_utc=now_utc)


invoke_role_step = exec_single_prompt

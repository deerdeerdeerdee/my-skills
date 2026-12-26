"""Unified Job -> Steps pipeline engine (shell / agent / parallel / review + verify retry & escalation)."""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from .adapters import AgentAdapter, build_adapters
from .executor import execute_tier_step
from .prompt_builder import build_prompt
from .schema import load_machine_config, load_repo_config
from .store import SchedulerStore
from .workspace import RunWorkspace, finalize_workspace, prepare_workspace, write_trace


def _run_shell_cmd(cmd: str, *, cwd: Path, env_extra: dict[str, str], timeout_seconds: int) -> tuple[int, str, str, float]:
    t0 = time.monotonic()
    env = os.environ.copy()
    env.update(env_extra)
    kwargs: dict[str, Any] = {
        "shell": True,
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": max(5, int(timeout_seconds)),
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(cmd, **kwargs)
        return proc.returncode, proc.stdout or "", proc.stderr or "", time.monotonic() - t0
    except subprocess.TimeoutExpired:
        return -1, "", f"shell command timed out after {timeout_seconds}s", time.monotonic() - t0


def _try_parse_json(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    for cand in (raw, raw.splitlines()[-1].strip()):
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
    full = pf if pf.is_absolute() else (repo_root / pf)
    return full.read_text(encoding="utf-8-sig")


def run_task(
    *,
    repo_root: str | Path,
    task_id: str,
    home_dir: str | Path | None = None,
    trigger_kind: str = "manual",
    slot_key: str = "",
    tier_override: str = "",
    adapters: dict[str, AgentAdapter] | None = None,
    concurrency_wait_seconds: float | None = None,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Execute a declared task from `<repo>/.agent-scheduler/scheduler.yaml`."""
    m_cfg = load_machine_config(home_dir).data
    r_cfg = load_repo_config(repo_root).data
    store = SchedulerStore(home_dir)
    root = Path(repo_root).expanduser().resolve()

    task_obj = next((t for t in (r_cfg.get("tasks") or []) if t.get("id") == task_id), None)
    if not isinstance(task_obj, dict):
        raise ValueError(f"Task '{task_id}' not found in {root}/.agent-scheduler/scheduler.yaml")

    repo_id = str((r_cfg.get("project") or {}).get("id") or root.name)
    tz_name = str(task_obj.get("timezone") or (r_cfg.get("project") or {}).get("timezone") or "UTC")
    ws_mode = str(task_obj.get("workspace") or (r_cfg.get("defaults") or {}).get("workspace") or "repo")
    timeout_s = int(task_obj.get("timeout_seconds") or (m_cfg.get("runtime") or {}).get("default_timeout_seconds", 900))
    default_tier = tier_override or str(task_obj.get("tier") or "")
    escalate_tier = str(task_obj.get("escalate_tier") or "")
    preload_skills = list(task_obj.get("preload_skills") or [])

    run_id = f"run-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
    ws = prepare_workspace(repo_root=root, run_id=run_id, mode=ws_mode)
    store.create_run(
        run_id=run_id,
        repo_id=repo_id,
        task_id=task_id,
        trigger_kind=trigger_kind,
        slot_key=slot_key,
        run_dir=str(ws.run_dir),
        output_path=str(ws.output_path),
        artifacts_dir=str(ws.artifacts_dir),
        now_utc=now_utc,
    )

    acquired_locks: list[str] = []
    t0 = time.monotonic()
    adapter_map = adapters or build_adapters(m_cfg)

    try:
        for lname in task_obj.get("locks") or []:
            if not store.acquire_lock(f"res:{lname}", run_id, ttl_seconds=timeout_s + 120, now_utc=now_utc):
                err = f"resource lock '{lname}' busy; skipped"
                store.finish_run(run_id, status="skipped", summary=err, elapsed_seconds=time.monotonic() - t0, now_utc=now_utc)
                return {"ok": True, "run_id": run_id, "status": "skipped", "summary": err}
            acquired_locks.append(f"res:{lname}")

        ctx_vars: dict[str, Any] = {}
        ctx_md = ""
        shards: list[dict[str, Any]] = []
        last_agent_step: dict[str, Any] | None = None
        last_agent_winner: str = ""
        step_summaries: list[dict[str, Any]] = []

        base_env = {
            "SCHED_RUN_ID": run_id,
            "SCHED_REPO_ROOT": str(root),
            "SCHED_RUN_DIR": str(ws.run_dir),
            "SCHED_INPUT_PATH": str(ws.input_path),
            "SCHED_OUTPUT_PATH": str(ws.output_path),
            "SCHED_ARTIFACTS_DIR": str(ws.artifacts_dir),
        }

        for step in task_obj.get("steps") or []:
            sid = str(step.get("id") or "step")
            kind = str(step.get("kind") or "shell")

            if kind == "shell":
                srid = store.create_step_run(run_id=run_id, step_id=sid, kind="shell", now_utc=now_utc)
                rc, out, err, el = _run_shell_cmd(str(step["cmd"]), cwd=ws.cwd, env_extra=base_env, timeout_seconds=timeout_s)
                parsed = _try_parse_json(out)

                # Zero-token precheck skip protocol
                if rc == 0 and isinstance(parsed, dict) and str(parsed.get("action") or "").lower() == "skip":
                    reason = str(parsed.get("reason") or "skipped by precheck")
                    store.finish_step_run(srid, status="skipped", elapsed_seconds=el, now_utc=now_utc)
                    store.finish_run(run_id, status="skipped", summary=reason, elapsed_seconds=time.monotonic() - t0, now_utc=now_utc)
                    return {"ok": True, "run_id": run_id, "status": "skipped", "summary": reason}

                if rc == 0 and isinstance(parsed, dict):
                    if isinstance(parsed.get("vars"), dict):
                        ctx_vars.update(parsed["vars"])
                    if isinstance(parsed.get("context_md"), str):
                        ctx_md = parsed["context_md"]
                    if "input" in parsed:
                        ws.input_path.write_text(json.dumps(parsed["input"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    if isinstance(parsed.get("shards"), list):
                        shards = [s for s in parsed["shards"] if isinstance(s, dict)]

                verify_failed = (rc != 0) or (isinstance(parsed, dict) and parsed.get("ok") is False)
                if not verify_failed:
                    store.finish_step_run(srid, status="succeeded", elapsed_seconds=el, now_utc=now_utc)
                    step_summaries.append({"step_id": sid, "kind": "shell", "status": "succeeded"})
                    continue

                # Verification failed -> retry previous agent step with appended errors, then optionally escalate
                errs = list(parsed.get("errors") or []) if isinstance(parsed, dict) else [err.strip() or out.strip() or f"exit={rc}"]
                store.finish_step_run(srid, status="failed", error_summary="; ".join(errs), elapsed_seconds=el, now_utc=now_utc)

                retries = int(step.get("retry_on_fail") or 0)
                recovered = False
                if last_agent_step is not None and (retries > 0 or escalate_tier):
                    retry_plans: list[tuple[str, int]] = []
                    active_tier = str(last_agent_step.get("tier") or default_tier)
                    for r_idx in range(1, retries + 1):
                        retry_plans.append((active_tier, r_idx))
                    if escalate_tier and escalate_tier != active_tier:
                        retry_plans.append((escalate_tier, retries + 1))

                    for retry_tier, r_idx in retry_plans:
                        tier_hint = str(((r_cfg.get("tiers") or {}).get(retry_tier) or {}).get("prompt_hint") or "")
                        retry_prompt = build_prompt(
                            base_prompt=_load_step_prompt(last_agent_step, root),
                            ws=ws,
                            tier_prompt_hint=tier_hint,
                            preload_skills=list(last_agent_step.get("preload_skills") or preload_skills),
                            dynamic_vars=ctx_vars,
                            dynamic_context_md=ctx_md,
                            retry_errors=errs,
                            now_utc=now_utc,
                            timezone_name=tz_name,
                        )
                        re_res = execute_tier_step(
                            store=store, machine_cfg=m_cfg, repo_cfg=r_cfg, run_id=run_id,
                            step_id=str(last_agent_step.get("id") or "agent"), tier_name=retry_tier,
                            prompt_text=retry_prompt, ws=ws, timeout_seconds=timeout_s,
                            retry_index=r_idx, output_contract=last_agent_step.get("output_contract"),
                            adapters=adapter_map, concurrency_wait_seconds=concurrency_wait_seconds, now_utc=now_utc,
                        )
                        if not re_res["ok"]:
                            continue
                        last_agent_winner = str((re_res.get("winner") or {}).get("agent") or last_agent_winner)
                        srid2 = store.create_step_run(run_id=run_id, step_id=sid, kind="shell", retry_index=r_idx, now_utc=now_utc)
                        rc2, out2, err2, el2 = _run_shell_cmd(str(step["cmd"]), cwd=ws.cwd, env_extra=base_env, timeout_seconds=timeout_s)
                        p2 = _try_parse_json(out2)
                        if rc2 == 0 and not (isinstance(p2, dict) and p2.get("ok") is False):
                            store.finish_step_run(srid2, status="succeeded", elapsed_seconds=el2, now_utc=now_utc)
                            step_summaries.append({"step_id": sid, "kind": "shell", "status": "succeeded", "recovered_on_tier": retry_tier})
                            recovered = True
                            break
                        errs = list(p2.get("errors") or []) if isinstance(p2, dict) else [err2.strip() or out2.strip() or f"exit={rc2}"]
                        store.finish_step_run(srid2, status="failed", error_summary="; ".join(errs), elapsed_seconds=el2, now_utc=now_utc)

                if not recovered:
                    fail_msg = f"step '{sid}' failed: {'; '.join(errs)}"
                    return _finalize_failure(store, r_cfg, root, ws, run_id, repo_id, task_id, fail_msg, step_summaries, t0, now_utc)

            elif kind in ("agent", "review"):
                step_tier = str(step.get("tier") or default_tier)
                forbid: set[str] = set()
                for fa in step.get("forbid_agents") or ([step["forbid_agent"]] if step.get("forbid_agent") else []):
                    val = last_agent_winner if str(fa).strip() == "$prev.agent" else str(fa).strip()
                    if val:
                        forbid.add(val)

                tier_hint = str(((r_cfg.get("tiers") or {}).get(step_tier) or {}).get("prompt_hint") or "")
                assembled = build_prompt(
                    base_prompt=_load_step_prompt(step, root),
                    ws=ws,
                    tier_prompt_hint=tier_hint,
                    preload_skills=list(step.get("preload_skills") or preload_skills),
                    dynamic_vars=ctx_vars,
                    dynamic_context_md=ctx_md,
                    now_utc=now_utc,
                    timezone_name=tz_name,
                )
                a_res = execute_tier_step(
                    store=store, machine_cfg=m_cfg, repo_cfg=r_cfg, run_id=run_id,
                    step_id=sid, tier_name=step_tier, prompt_text=assembled, ws=ws,
                    timeout_seconds=int(step.get("timeout_seconds") or timeout_s),
                    forbid_agents=forbid, output_contract=step.get("output_contract"),
                    adapters=adapter_map, concurrency_wait_seconds=concurrency_wait_seconds,
                    kind=kind, now_utc=now_utc,
                )
                if not a_res["ok"]:
                    return _finalize_failure(store, r_cfg, root, ws, run_id, repo_id, task_id, str(a_res.get("error") or "agent step failed"), step_summaries, t0, now_utc)
                last_agent_step = step
                last_agent_winner = str((a_res.get("winner") or {}).get("agent") or "")
                step_summaries.append({"step_id": sid, "kind": kind, "status": a_res["status"], "winner": a_res.get("winner")})
                if a_res.get("status") == "needs_human":
                    store.finish_run(run_id, status="needs_human", summary="Paused for human verification", elapsed_seconds=time.monotonic() - t0, now_utc=now_utc)
                    return {"ok": True, "run_id": run_id, "status": "needs_human", "output_path": str(ws.output_path), "steps": step_summaries}

            elif kind == "parallel":
                step_tier = str(step.get("tier") or default_tier)
                max_workers = max(1, int(step.get("max_workers") or 3))
                items = shards or [{"id": "w1", "input": {}}]
                base_p = _load_step_prompt(step, root)
                tier_hint = str(((r_cfg.get("tiers") or {}).get(step_tier) or {}).get("prompt_hint") or "")

                def _run_shard(idx_item: tuple[int, dict[str, Any]]) -> dict[str, Any]:
                    idx, sh = idx_item
                    sh_id = str(sh.get("id") or f"w{idx}")
                    sh_ws = prepare_workspace(repo_root=root, run_id=f"{run_id}-{sh_id}", mode="repo", input_data=sh.get("input"))
                    p_txt = build_prompt(
                        base_prompt=base_p, ws=sh_ws, tier_prompt_hint=tier_hint,
                        preload_skills=list(step.get("preload_skills") or preload_skills),
                        dynamic_vars={**ctx_vars, "shard_id": sh_id}, dynamic_context_md=ctx_md,
                        now_utc=now_utc, timezone_name=tz_name,
                    )
                    res = execute_tier_step(
                        store=store, machine_cfg=m_cfg, repo_cfg=r_cfg, run_id=run_id,
                        step_id=f"{sid}:{sh_id}", tier_name=step_tier, prompt_text=p_txt, ws=sh_ws,
                        timeout_seconds=int(step.get("timeout_seconds") or timeout_s),
                        output_contract=step.get("output_contract"), adapters=adapter_map,
                        concurrency_wait_seconds=concurrency_wait_seconds, kind="parallel", now_utc=now_utc,
                    )
                    return {"shard_id": sh_id, "ok": res["ok"], "output_path": str(sh_ws.output_path), "error": res.get("error", "")}

                with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(items))) as pool:
                    shard_results = list(pool.map(_run_shard, enumerate(items, 1)))
                ok_count = sum(1 for r in shard_results if r["ok"])
                ws.output_path.write_text(json.dumps({"status": "OK" if ok_count else "FAILED", "shards": shard_results}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                if ok_count == 0:
                    err = " | ".join(f"{r['shard_id']}: {r['error']}" for r in shard_results)
                    return _finalize_failure(store, r_cfg, root, ws, run_id, repo_id, task_id, err, step_summaries, t0, now_utc)
                step_summaries.append({"step_id": sid, "kind": "parallel", "status": "succeeded", "ok_shards": ok_count, "total_shards": len(items)})

        elapsed = time.monotonic() - t0
        ws_meta = finalize_workspace(ws)
        summary = f"completed {len(step_summaries)} step(s)"
        store.finish_run(run_id, status="succeeded", summary=summary, elapsed_seconds=elapsed, now_utc=now_utc)
        out = {
            "ok": True, "run_id": run_id, "repo_id": repo_id, "task_id": task_id, "status": "succeeded",
            "elapsed_seconds": round(elapsed, 3), "run_dir": str(ws.run_dir), "output_path": str(ws.output_path),
            "artifacts_dir": str(ws.artifacts_dir), "workspace": ws_meta, "steps": step_summaries, "summary": summary,
        }
        write_trace(ws, out)
        return out
    finally:
        for lname in acquired_locks:
            store.release_lock(lname, run_id)


def _finalize_failure(
    store: SchedulerStore,
    r_cfg: dict[str, Any],
    root: Path,
    ws: RunWorkspace,
    run_id: str,
    repo_id: str,
    task_id: str,
    error: str,
    step_summaries: list[dict[str, Any]],
    t0: float,
    now_utc: dt.datetime | None,
) -> dict[str, Any]:
    elapsed = time.monotonic() - t0
    store.finish_run(run_id, status="failed", summary=error, elapsed_seconds=elapsed, now_utc=now_utc)
    defaults = r_cfg.get("defaults") or {}
    streak = store.recent_consecutive_failures(repo_id, task_id)
    alert_threshold = int(defaults.get("consecutive_failures_alert") or 3)
    hook_cmd = str(defaults.get("on_failure_cmd") or "").strip()
    if hook_cmd and streak >= alert_threshold:
        _run_shell_cmd(
            hook_cmd,
            cwd=root,
            env_extra={"SCHED_RUN_ID": run_id, "SCHED_TASK_ID": task_id, "SCHED_ERROR": error[:500], "SCHED_STREAK": str(streak)},
            timeout_seconds=60,
        )
    out = {
        "ok": False, "run_id": run_id, "repo_id": repo_id, "task_id": task_id, "status": "failed",
        "elapsed_seconds": round(elapsed, 3), "run_dir": str(ws.run_dir), "summary": error,
        "consecutive_failures": streak, "steps": step_summaries,
    }
    write_trace(ws, out)
    return out

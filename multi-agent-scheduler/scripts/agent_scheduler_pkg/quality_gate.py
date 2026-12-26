"""Three-tier quality gate (L1 deterministic verify -> L2 anomaly audit -> circuit breaker & L3 scorecard)."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable
import uuid

from .config_store import file_lock, load_global_config, open_health_db, resolve_global_dir, to_utc_iso, utc_now
from .runner_engine import execute_profile_targets, record_task_quality_outcome

VALID_L2_VERDICTS = ("PASS", "ESCALATE_RERUN", "BLOCK_NOTIFY")


def _render_verify_command(
    verify_cmd: str,
    *,
    task_id: str,
    input_path: str = "",
    output_path: str = "",
) -> str:
    rendered = str(verify_cmd or "")
    rendered = rendered.replace("{task_id}", task_id)
    rendered = rendered.replace("{input}", str(input_path or ""))
    rendered = rendered.replace("{output}", str(output_path or ""))
    return rendered


def run_l1_verify(
    verify_cmd: str,
    *,
    task_id: str,
    input_path: str = "",
    output_path: str = "",
    cwd: Path | None = None,
    timeout_s: int = 60,
    run_fn: Callable[[str, Path, int], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    cmd_str = _render_verify_command(verify_cmd, task_id=task_id, input_path=input_path, output_path=output_path).strip()
    if not cmd_str:
        return {"ok": True, "score": 100, "hard_fails": [], "anomaly_flags": [], "metrics": {"skipped": "no_verify_cmd"}}

    if cmd_str.startswith("@json"):
        out_file = Path(output_path) if output_path else None
        if not out_file or not out_file.is_file():
            return {
                "ok": False,
                "score": 0,
                "hard_fails": [f"Output JSON file missing: {output_path}"],
                "anomaly_flags": ["missing_output_json"],
                "metrics": {},
            }
        try:
            parsed = json.loads(out_file.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            return {
                "ok": False,
                "score": 0,
                "hard_fails": [f"Invalid output JSON: {exc}"],
                "anomaly_flags": ["invalid_output_json"],
                "metrics": {},
            }
        if not isinstance(parsed, dict):
            return {
                "ok": False,
                "score": 0,
                "hard_fails": ["Output JSON must be an object"],
                "anomaly_flags": ["invalid_output_json"],
                "metrics": {},
            }
        return {"ok": True, "score": 100, "hard_fails": [], "anomaly_flags": [], "metrics": {"keys": sorted(parsed.keys())}}

    work_dir = cwd or Path.cwd()
    if run_fn is not None:
        proc = run_fn(cmd_str, work_dir, timeout_s)
    else:
        kwargs: dict[str, Any] = {
            "shell": True,
            "cwd": str(work_dir),
            "stdin": subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": max(5, int(timeout_s)),
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(cmd_str, **kwargs)

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return {
            "ok": False,
            "score": 0,
            "hard_fails": [f"L1 verifier produced empty stdout (exit={proc.returncode}): {(proc.stderr or '')[:240]}"],
            "anomaly_flags": ["l1_verifier_error"],
            "metrics": {},
        }
    try:
        data = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "score": 0,
            "hard_fails": [f"L1 verifier emitted invalid JSON ({exc}): {raw_out[:200]}"],
            "anomaly_flags": ["l1_verifier_bad_json"],
            "metrics": {},
        }
    if not isinstance(data, dict):
        return {
            "ok": False,
            "score": 0,
            "hard_fails": ["L1 verifier JSON output must be an object"],
            "anomaly_flags": ["l1_verifier_bad_json"],
            "metrics": {},
        }

    hard_fails = [str(x) for x in (data.get("hard_fails") or [])]
    anomalies = [str(x) for x in (data.get("anomaly_flags") or [])]
    ok_flag = bool(data.get("ok")) and proc.returncode == 0 and not hard_fails
    return {
        "ok": ok_flag,
        "score": int(data.get("score", 100 if ok_flag else 0)),
        "hard_fails": hard_fails,
        "anomaly_flags": anomalies,
        "metrics": data.get("metrics") if isinstance(data.get("metrics"), dict) else {},
    }


def build_l2_review_prompt(
    task_id: str,
    *,
    input_summary: str,
    output_summary: str,
    anomaly_flags: list[str],
    l1_result: dict[str, Any],
) -> str:
    # Static instructions first, dynamic audit payload last for cross-audit prefix caching.
    return (
        "[L2 READ-ONLY QUALITY AUDIT]\n"
        "Strict rule: Do NOT modify files, databases, or send external messages.\n"
        "Decide exactly one verdict and reply ONLY with strict JSON:\n"
        '- "PASS": output is valid and grounded despite anomaly warning.\n'
        '- "ESCALATE_RERUN": output quality/evidence is weak or suspicious; re-run using escalation profile.\n'
        '- "BLOCK_NOTIFY": dangerous error or irreconcilable hallucination; block ingestion and alert operator.\n'
        'Format: {"verdict": "PASS|ESCALATE_RERUN|BLOCK_NOTIFY", "reason": "<one crisp sentence>"}\n\n'
        f"Task: {task_id}\n"
        f"L1 Anomaly Flags: {json.dumps(anomaly_flags, ensure_ascii=False)}\n"
        f"L1 Result: {json.dumps(l1_result, ensure_ascii=False)}\n"
        f"Input Summary: {input_summary[:2000]}\n"
        f"Output Summary: {output_summary[:3500]}"
    )


def parse_l2_verdict(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    candidates = [raw]
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL | re.IGNORECASE)
    if m:
        candidates.insert(0, m.group(1))
    m_brace = re.search(r"(\{.*\})", raw, re.DOTALL)
    if m_brace:
        candidates.append(m_brace.group(1))

    for cand in candidates:
        if not cand:
            continue
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            v = str(obj.get("verdict") or "").strip().upper()
            if v in VALID_L2_VERDICTS:
                return {"verdict": v, "reason": str(obj.get("reason") or "")[:300]}
    return {"verdict": "BLOCK_NOTIFY", "reason": f"Unparseable L2 review output: {raw[:160]}"}


def record_audit_run(
    global_dir: str | Path | None,
    *,
    repo_slug: str,
    task_id: str,
    slot_key: str,
    routing_reason: str,
    profile_used: str,
    agent_used: str,
    provider_used: str,
    model_used: str,
    effort_used: str,
    elapsed_sec: float,
    l1_passed: bool,
    l1_score: int,
    l1_hard_fails: list[str],
    l1_anomaly_flags: list[str],
    retried_same_profile: bool,
    escalated: bool,
    escalation_profile: str,
    l2_invoked: bool,
    l2_verdict: str,
    l2_reason: str,
    final_status: str,
    summary: str,
    now_utc: dt.datetime | None = None,
) -> str:
    audit_run_id = f"aud-{uuid.uuid4().hex[:12]}"
    ref_iso = to_utc_iso(now_utc or utc_now())
    with open_health_db(global_dir) as conn:
        conn.execute(
            """
            INSERT INTO audit_runs (
                audit_run_id, repo_slug, task_id, slot_key, routing_reason,
                profile_used, agent_used, provider_used, model_used, effort_used,
                elapsed_sec, l1_passed, l1_score, l1_hard_fails_json, l1_anomaly_flags_json,
                retried_same_profile, escalated, escalation_profile, l2_invoked, l2_verdict,
                l2_reason, final_status, summary, created_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                audit_run_id,
                repo_slug,
                task_id,
                slot_key,
                routing_reason,
                profile_used,
                agent_used,
                provider_used,
                model_used,
                effort_used,
                float(elapsed_sec),
                1 if l1_passed else 0,
                int(l1_score),
                json.dumps(l1_hard_fails, ensure_ascii=False),
                json.dumps(l1_anomaly_flags, ensure_ascii=False),
                1 if retried_same_profile else 0,
                1 if escalated else 0,
                escalation_profile,
                1 if l2_invoked else 0,
                l2_verdict,
                l2_reason,
                final_status,
                summary[:300],
                ref_iso,
            ),
        )
        conn.commit()
    return audit_run_id


def run_with_quality_gate(
    *,
    global_dir: str | Path | None,
    global_cfg: dict[str, Any],
    repo_slug: str,
    task_id: str,
    slot_key: str = "",
    routing_info: dict[str, Any],
    prompt: str,
    repo_root: Path,
    state_dir: Path,
    timeout_s: int = 300,
    verify_cmd: str = "",
    input_path: str = "",
    output_path: str = "",
    l2_trigger_flags: list[str] | None = None,
    l2_trigger_on_all_anomalies: bool = True,
    verify_fn: Callable[[], dict[str, Any]] | None = None,
    verify_subprocess_fn: Callable[[str, Path, int], subprocess.CompletedProcess[str]] | None = None,
    invoke_target_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    discover_providers_fn: Callable[[], dict[str, Any]] | None = None,
    input_summary: str = "",
    output_summary_fn: Callable[[], str] | None = None,
    concurrency_wait_seconds: float | None = None,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    ref = now_utc or utc_now()
    slot_wait_s = (
        float(concurrency_wait_seconds)
        if concurrency_wait_seconds is not None
        else (float(global_cfg.get("concurrency_wait_seconds", 120.0)) if now_utc is None else 0.0)
    )
    prof_name = str(routing_info["profile_name"])
    esc_profile = str(routing_info.get("escalation_profile") or global_cfg.get("default_escalation_profile") or "escalation-pro")
    primary_name = str(global_cfg.get("single_primary_profile") or "all-agy")
    routing_reason = str(routing_info.get("routing_reason") or "")
    break_after = int(global_cfg.get("auto_circuit_break_after", 2))
    count_for_breaker = prof_name != primary_name and routing_reason != "forced_profile"

    def _run_verify() -> dict[str, Any]:
        if verify_fn is not None:
            return verify_fn()
        return run_l1_verify(
            verify_cmd,
            task_id=task_id,
            input_path=input_path,
            output_path=output_path,
            cwd=repo_root,
            run_fn=verify_subprocess_fn,
        )

    exec_res = execute_profile_targets(
        global_dir=gdir,
        global_cfg=global_cfg,
        profile_name=prof_name,
        prompt=prompt,
        repo_root=repo_root,
        state_dir=state_dir,
        timeout_s=timeout_s,
        owner=f"{repo_slug}:{task_id}",
        invoke_target_fn=invoke_target_fn,
        discover_providers_fn=discover_providers_fn,
        concurrency_wait_seconds=slot_wait_s,
        now_utc=ref,
    )

    if not exec_res.get("ok"):
        breaker = record_task_quality_outcome(
            gdir,
            repo_slug,
            task_id,
            profile_name=prof_name,
            passed=False,
            reason=str(exec_res.get("error") or "runner_exhausted"),
            break_after=break_after,
            count_for_breaker=count_for_breaker,
            now_utc=ref,
        )
        aid = record_audit_run(
            gdir,
            repo_slug=repo_slug,
            task_id=task_id,
            slot_key=slot_key,
            routing_reason=routing_reason,
            profile_used=prof_name,
            agent_used="",
            provider_used="",
            model_used="",
            effort_used="",
            elapsed_sec=0.0,
            l1_passed=False,
            l1_score=0,
            l1_hard_fails=[str(exec_res.get("error") or "runner_exhausted")],
            l1_anomaly_flags=[],
            retried_same_profile=False,
            escalated=False,
            escalation_profile=esc_profile,
            l2_invoked=False,
            l2_verdict="",
            l2_reason="",
            final_status="failed",
            summary=str(exec_res.get("error") or "failed"),
            now_utc=ref,
        )
        return {**exec_res, "audit_run_id": aid, "breaker": breaker, "final_status": "failed"}

    l1 = _run_verify()
    retried = False
    escalated = False
    l2_invoked = False
    l2_verdict = ""
    l2_reason = ""
    active_res = exec_res
    active_profile = prof_name

    # L1 retry once on same profile if failed (append correction at tail to preserve static prefix cache)
    if not l1.get("ok"):
        retried = True
        retry_prompt = (
            f"{prompt.rstrip()}\n\n"
            f"[L1 CORRECTION REQUIRED] Previous output failed deterministic verification: "
            f"{json.dumps(l1.get('hard_fails') or [], ensure_ascii=False)}. Fix all errors."
        )
        retry_res = execute_profile_targets(
            global_dir=gdir,
            global_cfg=global_cfg,
            profile_name=prof_name,
            prompt=retry_prompt,
            repo_root=repo_root,
            state_dir=state_dir,
            timeout_s=timeout_s,
            owner=f"{repo_slug}:{task_id}:retry",
            invoke_target_fn=invoke_target_fn,
            discover_providers_fn=discover_providers_fn,
            now_utc=ref,
        )
        if retry_res.get("ok"):
            active_res = retry_res
            l1 = _run_verify()

    # Escalate if L1 still fails (append notice at tail to preserve static prefix cache)
    if not l1.get("ok") and esc_profile and esc_profile != prof_name:
        escalated = True
        active_profile = esc_profile
        esc_prompt = (
            f"{prompt.rstrip()}\n\n"
            f"[ESCALATED RECOVERY] Lower tier profile {prof_name!r} failed verification: "
            f"{json.dumps(l1.get('hard_fails') or [], ensure_ascii=False)}."
        )
        esc_res = execute_profile_targets(
            global_dir=gdir,
            global_cfg=global_cfg,
            profile_name=esc_profile,
            prompt=esc_prompt,
            repo_root=repo_root,
            state_dir=state_dir,
            timeout_s=timeout_s,
            owner=f"{repo_slug}:{task_id}:escalate",
            invoke_target_fn=invoke_target_fn,
            discover_providers_fn=discover_providers_fn,
            now_utc=ref,
        )
        if esc_res.get("ok"):
            active_res = esc_res
            l1 = _run_verify()

    final_status = "succeeded" if l1.get("ok") else "blocked"

    # L2 conditional audit only when L1 passed AND anomaly flags matched
    flags = [str(x) for x in (l1.get("anomaly_flags") or [])]
    matched_flags = (
        [f for f in flags if f in set(l2_trigger_flags)]
        if l2_trigger_flags is not None
        else (flags if l2_trigger_on_all_anomalies else [])
    )
    if l1.get("ok") and matched_flags:
        l2_invoked = True
        out_sum = output_summary_fn() if output_summary_fn else str(active_res.get("response_text") or "")[:3000]
        l2_prompt = build_l2_review_prompt(
            task_id,
            input_summary=input_summary or f"slot={slot_key}",
            output_summary=out_sum,
            anomaly_flags=matched_flags,
            l1_result=l1,
        )
        l2_res = execute_profile_targets(
            global_dir=gdir,
            global_cfg=global_cfg,
            profile_name=esc_profile,
            prompt=l2_prompt,
            repo_root=repo_root,
            state_dir=state_dir,
            timeout_s=min(120, timeout_s),
            owner=f"{repo_slug}:{task_id}:l2-audit",
            invoke_target_fn=invoke_target_fn,
            discover_providers_fn=discover_providers_fn,
            now_utc=ref,
        )
        if l2_res.get("ok"):
            verdict_obj = parse_l2_verdict(str(l2_res.get("response_text") or ""))
            l2_verdict = verdict_obj["verdict"]
            l2_reason = verdict_obj["reason"]
        else:
            l2_verdict = "BLOCK_NOTIFY"
            l2_reason = f"L2 reviewer unavailable: {l2_res.get('error', '')}"

        if l2_verdict == "ESCALATE_RERUN":
            escalated = True
            active_profile = esc_profile
            esc_res2 = execute_profile_targets(
                global_dir=gdir,
                global_cfg=global_cfg,
                profile_name=esc_profile,
                prompt=f"{prompt.rstrip()}\n\n[L2 ESCALATED RERUN] Reason: {l2_reason}",
                repo_root=repo_root,
                state_dir=state_dir,
                timeout_s=timeout_s,
                owner=f"{repo_slug}:{task_id}:l2-rerun",
                invoke_target_fn=invoke_target_fn,
                discover_providers_fn=discover_providers_fn,
                concurrency_wait_seconds=slot_wait_s,
                now_utc=ref,
            )
            if esc_res2.get("ok"):
                active_res = esc_res2
                l1 = _run_verify()
                final_status = "succeeded" if l1.get("ok") else "blocked"
            else:
                final_status = "blocked"
        elif l2_verdict == "BLOCK_NOTIFY":
            final_status = "blocked"

    # Primary tier pass = originally chosen tier succeeded on L1 without needing escalation/block
    clean_primary_pass = final_status == "succeeded" and not escalated and l2_verdict != "BLOCK_NOTIFY"
    breaker = record_task_quality_outcome(
        gdir,
        repo_slug,
        task_id,
        profile_name=prof_name,
        passed=clean_primary_pass,
        reason="; ".join(l1.get("hard_fails") or []) or l2_reason,
        break_after=break_after,
        count_for_breaker=count_for_breaker,
        now_utc=ref,
    )

    aid = record_audit_run(
        gdir,
        repo_slug=repo_slug,
        task_id=task_id,
        slot_key=slot_key,
        routing_reason=routing_reason,
        profile_used=active_profile,
        agent_used=str(active_res.get("agent_used") or ""),
        provider_used=str(active_res.get("provider_used") or ""),
        model_used=str(active_res.get("model_used") or ""),
        effort_used=str(active_res.get("effort_used") or ""),
        elapsed_sec=float(active_res.get("elapsed_sec") or 0.0),
        l1_passed=bool(l1.get("ok")),
        l1_score=int(l1.get("score") or 0),
        l1_hard_fails=list(l1.get("hard_fails") or []),
        l1_anomaly_flags=flags,
        retried_same_profile=retried,
        escalated=escalated,
        escalation_profile=esc_profile,
        l2_invoked=l2_invoked,
        l2_verdict=l2_verdict,
        l2_reason=l2_reason,
        final_status=final_status,
        summary=l2_reason or str(active_res.get("response_text") or "")[:200],
        now_utc=ref,
    )
    return {
        **active_res,
        "ok": final_status == "succeeded",
        "final_status": final_status,
        "profile_used": active_profile,
        "initial_profile": prof_name,
        "l1_result": l1,
        "retried_same_profile": retried,
        "escalated": escalated,
        "l2_invoked": l2_invoked,
        "l2_verdict": l2_verdict,
        "l2_reason": l2_reason,
        "breaker": breaker,
        "audit_run_id": aid,
    }


def record_l3_spot_audit(
    global_dir: str | Path | None,
    *,
    audit_run_id: str,
    repo_slug: str,
    task_id: str,
    profile_used: str,
    reviewer_profile: str,
    score: int,
    notes: str = "",
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    spot_id = f"l3-{uuid.uuid4().hex[:10]}"
    ref_iso = to_utc_iso(now_utc or utc_now())
    bounded_score = max(1, min(5, int(score)))
    with open_health_db(global_dir) as conn:
        conn.execute(
            """
            INSERT INTO l3_spot_audits (
                spot_id, audit_run_id, repo_slug, task_id,
                profile_used, reviewer_profile, score, notes, created_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (spot_id, audit_run_id, repo_slug, task_id, profile_used, reviewer_profile, bounded_score, notes[:400], ref_iso),
        )
        conn.commit()
    return {"ok": True, "spot_id": spot_id, "score": bounded_score}


def _audit_runs_where(
    *,
    repo_slug: str = "",
    task_id: str = "",
    status: str = "",
    q: str = "",
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if repo_slug:
        clauses.append("repo_slug = ?")
        params.append(repo_slug)
    if task_id:
        clauses.append("task_id = ?")
        params.append(task_id)
    st_clean = (status or "").strip()
    if st_clean:
        clauses.append("final_status = ?")
        params.append(st_clean)
    q_clean = (q or "").strip()
    if q_clean:
        like = f"%{q_clean}%"
        clauses.append("(task_id LIKE ? OR profile_used LIKE ? OR provider_used LIKE ? OR agent_used LIKE ?)")
        params.extend([like, like, like, like])
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def count_audit_runs(
    global_dir: str | Path | None = None,
    *,
    repo_slug: str = "",
    task_id: str = "",
    status: str = "",
    q: str = "",
) -> int:
    where, params = _audit_runs_where(repo_slug=repo_slug, task_id=task_id, status=status, q=q)
    with open_health_db(global_dir) as conn:
        row = conn.execute(f"SELECT COUNT(*) AS c FROM audit_runs {where}", params).fetchone()
    return int(row["c"]) if row else 0


def list_audit_runs(
    global_dir: str | Path | None = None,
    *,
    repo_slug: str = "",
    task_id: str = "",
    status: str = "",
    q: str = "",
    limit: int = 20,
    offset: int = 0,
) -> list[dict[str, Any]]:
    where, params = _audit_runs_where(repo_slug=repo_slug, task_id=task_id, status=status, q=q)
    lim = max(1, int(limit))
    off = max(0, int(offset))
    with open_health_db(global_dir) as conn:
        rows = conn.execute(
            f"SELECT * FROM audit_runs {where} ORDER BY created_at_utc DESC LIMIT ? OFFSET ?",
            [*params, lim, off],
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        for jcol, key in (("l1_hard_fails_json", "l1_hard_fails"), ("l1_anomaly_flags_json", "l1_anomaly_flags")):
            try:
                d[key] = json.loads(d.get(jcol) or "[]")
            except json.JSONDecodeError:
                d[key] = []
        out.append(d)
    return out


def select_l3_audit_candidates(
    global_dir: str | Path | None = None,
    *,
    repo_slug: str = "",
    exclude_agent: str = "agy",
    limit: int = 5,
    days: int = 7,
    now_utc: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    cutoff = to_utc_iso((now_utc or utc_now()) - dt.timedelta(days=max(1, int(days))))
    clauses = ["final_status = 'succeeded'", "created_at_utc >= ?", "agent_used != ''", "agent_used != ?"]
    params: list[Any] = [cutoff, exclude_agent]
    if repo_slug:
        clauses.append("repo_slug = ?")
        params.append(repo_slug)
    params.append(max(1, int(limit)))
    with open_health_db(global_dir) as conn:
        rows = conn.execute(
            f"""
            SELECT a.*
            FROM audit_runs a
            WHERE {' AND '.join(clauses)}
              AND NOT EXISTS (SELECT 1 FROM l3_spot_audits s WHERE s.audit_run_id = a.audit_run_id)
            ORDER BY RANDOM()
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def build_profile_scorecard(
    global_dir: str | Path | None = None,
    *,
    repo_slug: str = "",
    days: int = 7,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    cutoff = to_utc_iso((now_utc or utc_now()) - dt.timedelta(days=max(1, int(days))))
    clauses = ["created_at_utc >= ?"]
    params: list[Any] = [cutoff]
    if repo_slug:
        clauses.append("repo_slug = ?")
        params.append(repo_slug)
    where = "WHERE " + " AND ".join(clauses)

    with open_health_db(global_dir) as conn:
        run_rows = conn.execute(
            f"""
            SELECT profile_used,
                   COUNT(*) AS total_runs,
                   SUM(CASE WHEN final_status = 'succeeded' AND escalated = 0 THEN 1 ELSE 0 END) AS first_pass_runs,
                   SUM(CASE WHEN escalated = 1 THEN 1 ELSE 0 END) AS escalated_runs,
                   SUM(CASE WHEN final_status != 'succeeded' THEN 1 ELSE 0 END) AS blocked_or_failed_runs,
                   ROUND(AVG(elapsed_sec), 2) AS avg_elapsed_sec,
                   ROUND(AVG(l1_score), 1) AS avg_l1_score
            FROM audit_runs
            {where}
            GROUP BY profile_used
            ORDER BY total_runs DESC, profile_used
            """,
            params,
        ).fetchall()

        spot_rows = conn.execute(
            f"""
            SELECT profile_used,
                   COUNT(*) AS spot_count,
                   ROUND(AVG(score), 2) AS avg_l3_score
            FROM l3_spot_audits
            {where}
            GROUP BY profile_used
            """,
            params,
        ).fetchall()
        spot_by_prof = {str(r["profile_used"]): dict(r) for r in spot_rows}

        breakers = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM task_circuit_breakers WHERE circuit_broken = 1 ORDER BY updated_at_utc DESC"
            ).fetchall()
        ]

    by_profile: list[dict[str, Any]] = []
    for r in run_rows:
        d = dict(r)
        pname = str(d["profile_used"] or "(none)")
        tot = max(1, int(d["total_runs"]))
        sp = spot_by_prof.get(pname, {})
        by_profile.append(
            {
                "profile": pname,
                "total_runs": int(d["total_runs"]),
                "first_pass_rate": round(int(d["first_pass_runs"]) / tot, 3),
                "escalation_rate": round(int(d["escalated_runs"]) / tot, 3),
                "blocked_or_failed": int(d["blocked_or_failed_runs"]),
                "avg_elapsed_sec": float(d["avg_elapsed_sec"] or 0.0),
                "avg_l1_score": float(d["avg_l1_score"] or 0.0),
                "l3_spot_count": int(sp.get("spot_count") or 0),
                "avg_l3_score": sp.get("avg_l3_score"),
            }
        )
    return {
        "ok": True,
        "window_days": int(days),
        "repo_slug": repo_slug or "all",
        "by_profile": by_profile,
        "open_circuit_breakers": breakers,
    }


def prune_storage(
    global_dir: str | Path | None = None,
    *,
    audit_days: int = 60,
    config_audit_days: int = 90,
    run_file_days: int = 30,
    keep_min_runs_per_repo: int = 50,
    dry_run: bool = False,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Prune expired SQLite audit rows and aged per-repo run JSON/log artifacts safely."""
    gdir = resolve_global_dir(global_dir)
    ref = now_utc or utc_now()
    audit_cutoff = to_utc_iso(ref - dt.timedelta(days=max(1, int(audit_days))))
    cfg_cutoff = to_utc_iso(ref - dt.timedelta(days=max(1, int(config_audit_days))))
    run_cutoff_ts = (ref - dt.timedelta(days=max(1, int(run_file_days)))).timestamp()
    keep_n = max(0, int(keep_min_runs_per_repo))

    deleted_audit_runs = 0
    deleted_l3 = 0
    deleted_config_audit = 0
    with open_health_db(gdir) as conn:
        if dry_run:
            deleted_audit_runs = int(
                (conn.execute("SELECT COUNT(*) FROM audit_runs WHERE created_at_utc < ?", (audit_cutoff,)).fetchone() or [0])[0]
            )
            deleted_l3 = int(
                (conn.execute("SELECT COUNT(*) FROM l3_spot_audits WHERE created_at_utc < ?", (audit_cutoff,)).fetchone() or [0])[0]
            )
            deleted_config_audit = int(
                (conn.execute("SELECT COUNT(*) FROM config_audit WHERE created_at_utc < ?", (cfg_cutoff,)).fetchone() or [0])[0]
            )
        else:
            deleted_audit_runs = int(
                conn.execute("DELETE FROM audit_runs WHERE created_at_utc < ?", (audit_cutoff,)).rowcount
            )
            deleted_l3 = int(
                conn.execute("DELETE FROM l3_spot_audits WHERE created_at_utc < ?", (audit_cutoff,)).rowcount
            )
            deleted_config_audit = int(
                conn.execute("DELETE FROM config_audit WHERE created_at_utc < ?", (cfg_cutoff,)).rowcount
            )
            conn.commit()
            if (deleted_audit_runs + deleted_l3 + deleted_config_audit) > 0:
                try:
                    conn.execute("VACUUM")
                except Exception:
                    pass

    deleted_run_files = 0
    freed_bytes = 0
    repo_details: dict[str, int] = {}
    cfg = load_global_config(gdir, create_if_missing=False)
    for slug, rmeta in (cfg.get("repos") or {}).items():
        if not isinstance(rmeta, dict) or not str(rmeta.get("path") or "").strip():
            continue
        rroot = Path(str(rmeta["path"]))
        if not rroot.is_dir():
            continue
        adapter = str(rmeta.get("adapter") or "standard")
        state_rel = str(rmeta.get("state_rel") or (".soho-state" if adapter == "pengbridge" else ".agent-scheduler"))
        runs_dir = (rroot / state_rel / "runs") if adapter == "pengbridge" else (rroot / state_rel / "logs" / "runs")
        if not runs_dir.is_dir():
            continue
        files: list[tuple[float, int, Path]] = []
        for fpath in runs_dir.rglob("*"):
            if not fpath.is_file() or fpath.suffix.lower() not in {".json", ".log"}:
                continue
            try:
                st = fpath.stat()
                files.append((float(st.st_mtime), int(st.st_size), fpath))
            except OSError:
                continue
        files.sort(key=lambda x: x[0], reverse=True)
        removable = files[keep_n:] if keep_n > 0 else files
        repo_removed = 0
        for mtime, sz, fpath in removable:
            if mtime < run_cutoff_ts:
                if not dry_run:
                    try:
                        fpath.unlink()
                    except OSError:
                        continue
                repo_removed += 1
                deleted_run_files += 1
                freed_bytes += sz
        if repo_removed:
            repo_details[str(slug)] = repo_removed

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "audit_cutoff_utc": audit_cutoff,
        "run_cutoff_utc": to_utc_iso(ref - dt.timedelta(days=max(1, int(run_file_days)))),
        "deleted_audit_runs": deleted_audit_runs,
        "deleted_l3_spot_audits": deleted_l3,
        "deleted_config_audit": deleted_config_audit,
        "deleted_run_files": deleted_run_files,
        "freed_bytes": freed_bytes,
        "repos": repo_details,
    }


def maybe_auto_prune_daily(
    global_dir: str | Path | None = None,
    *,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any] | None:
    """Run storage pruning at most once per UTC day via a lightweight marker file."""
    gdir = resolve_global_dir(global_dir)
    if not (gdir / "global.json").is_file():
        return None
    ref = now_utc or utc_now()
    today_str = ref.strftime("%Y-%m-%d")
    marker = gdir / "locks" / "last-prune-date.txt"
    try:
        if marker.is_file() and marker.read_text(encoding="utf-8").strip() == today_str:
            return None
    except OSError:
        pass
    with file_lock(gdir / "locks" / "auto-prune.lock"):
        try:
            if marker.is_file() and marker.read_text(encoding="utf-8").strip() == today_str:
                return None
        except OSError:
            pass
        res = prune_storage(gdir, now_utc=ref)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(today_str, encoding="utf-8")
        return res

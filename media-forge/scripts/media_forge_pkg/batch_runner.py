"""Declarative shots.yaml DAG batch runner with @ref resolution, concurrency, T0 handoff, and idempotent resume."""

from __future__ import annotations

import datetime as dt
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

import yaml

from media_forge_pkg.config import ForgeConfig, is_headless_runtime
from media_forge_pkg.db import GlobalLedger, ProjectLedger
from media_forge_pkg.pipeline import prep_t0_handoff, run_single_shot
from media_forge_pkg.providers.base import ChannelSpec, GenerationRequest, GuardrailError
from media_forge_pkg.providers.router import poll_channel_video, select_candidates
from media_forge_pkg.qa.sheets import make_batch_review_sheet
from media_forge_pkg.traits import resolve_traits


def _topo_waves(shots: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    by_id = {str(s["id"]): s for s in shots}
    done: set[str] = set()
    waves: list[list[dict[str, Any]]] = []
    remaining = list(shots)
    while remaining:
        ready = [s for s in remaining if all(str(d) in done for d in (s.get("depends_on") or []))]
        if not ready:
            missing = {str(s["id"]): [d for d in (s.get("depends_on") or []) if str(d) not in by_id] for s in remaining}
            raise ValueError(f"Cyclic or unresolved depends_on in shots.yaml: {missing}")
        waves.append(ready)
        for s in ready:
            done.add(str(s["id"]))
        remaining = [s for s in remaining if str(s["id"]) not in done]
    return waves


def _resolve_ref_token(token: str, outputs_by_shot: dict[str, Path], base_dir: Path) -> Path:
    if token.startswith("@"):
        sid = token[1:]
        if sid not in outputs_by_shot:
            raise KeyError(f"Reference '@{sid}' has no produced output yet.")
        return outputs_by_shot[sid]
    p = Path(token)
    return p if p.is_absolute() else (base_dir / p).resolve()


def _estimate_batch_cost(cfg: ForgeConfig, gledger: GlobalLedger, spec: dict[str, Any]) -> float:
    total = 0.0
    def_recipe = spec.get("recipe")
    for sh in spec.get("shots") or []:
        kind = str(sh.get("kind") or "image")
        tr = resolve_traits(kind=kind, recipe=sh.get("recipe") or def_recipe, project_recipes=cfg.project_raw.get("recipes"), tier=sh.get("tier"))
        slot = str(sh.get("slot") or tr.default_slot(kind))
        elig, _ = select_candidates(cfg, gledger, slot_or_channel=slot, kind=kind, dry_run=True)
        unit = elig[0].estimated_cost_cny(seconds=int(sh.get("seconds") or 5)) if elig else 0.0
        mult = int(sh.get("explore") or (2 if (kind == "image" and tr.tier == "flagship") else 1))
        total += unit * mult
    return round(total, 4)


def run_batch_spec(
    cfg: ForgeConfig,
    gledger: GlobalLedger,
    pledger: ProjectLedger,
    spec_path: Path,
    *,
    concurrency: int | None = None,
    auto_fix: int | None = None,
    t0_handoff: bool = False,
    force_approve_budget: bool = False,
    dry_run: bool = False,
    runner_fn: Callable[[ChannelSpec, GenerationRequest], dict[str, Any]] | None = None,
    critic_fn: Callable[[str, str, list[Path]], str] | None = None,
) -> dict[str, Any]:
    spec_file = spec_path.resolve()
    spec = yaml.safe_load(spec_file.read_text(encoding="utf-8")) or {}
    batch_id = str(spec.get("batch") or spec_file.stem)
    track_id = str(spec.get("track_id") or "")
    budget_cap = float(spec.get("budget_cny") or cfg.budgets_cny["per_batch"])
    max_workers = max(1, int(concurrency or spec.get("concurrency") or 3))
    eff_auto_fix = int(auto_fix if auto_fix is not None else (spec.get("auto_fix") or 0))
    headless = is_headless_runtime()
    shots = list(spec.get("shots") or [])
    if not shots:
        raise ValueError("shots.yaml contains no 'shots' entries.")

    waves = _topo_waves(shots)
    est_total = _estimate_batch_cost(cfg, gledger, spec)
    autonomous_cap = cfg.budgets_cny["per_batch"]
    if not dry_run and not force_approve_budget and est_total > autonomous_cap:
        raise GuardrailError(
            f"Batch '{batch_id}' estimated cost ¥{est_total:.2f} exceeds autonomous cap ¥{autonomous_cap:.2f}. "
            "Confirm with owner and re-run with --approve-budget."
        )
    if dry_run:
        return {
            "dry_run": True, "batch_id": batch_id, "waves": [[s["id"] for s in w] for w in waves],
            "estimated_total_cny": est_total, "budget_cap_cny": budget_cap,
            "requires_owner_budget_approval": est_total > autonomous_cap,
        }

    pledger.upsert_batch(batch_id, spec_path=str(spec_file), track_id=track_id, budget_cny=budget_cap, status="running")
    run_dir = cfg.state_dir / "runs" / dt.date.today().isoformat() / batch_id
    base_dir = cfg.project_root or spec_file.parent

    # Seed already-completed shot outputs so resumed batches skip finished shots cleanly
    outputs_by_shot: dict[str, Path] = {}
    for prev_job in pledger.list_jobs(batch_id=batch_id, statuses=["approved", "completed"]):
        if prev_job.get("shot_id") and prev_job.get("output_rel_path"):
            p = (base_dir / prev_job["output_rel_path"]).resolve()
            if p.exists():
                outputs_by_shot[str(prev_job["shot_id"])] = p

    results: dict[str, Any] = {}
    t0_pending: list[dict[str, Any]] = []

    for wave in waves:
        to_run: list[dict[str, Any]] = []
        for sh in wave:
            sid = str(sh["id"])
            if sid in outputs_by_shot:
                results[sid] = {"shot_id": sid, "status": "reused_from_ledger", "output_path": str(outputs_by_shot[sid])}
                continue
            # Interactive T0 handoff for shots marked prefer_t0=True
            if t0_handoff and not headless and bool(sh.get("prefer_t0")):
                refs = [_resolve_ref_token(str(r), outputs_by_shot, base_dir) for r in (sh.get("refs") or [])]
                h = prep_t0_handoff(
                    cfg, prompt=str(sh.get("prompt") or ""), kind=str(sh.get("kind") or "image"),
                    recipe=sh.get("recipe") or spec.get("recipe"), style=sh.get("style"), fidelity=sh.get("fidelity"),
                    refs=refs, slug=f"{batch_id}_{sid}",
                )
                pledger.upsert_job({"batch_id": batch_id, "shot_id": sid, "kind": str(sh.get("kind") or "image"), "provider": "host-native", "status": "t0_waiting", "prompt": h["compiled_prompt"]})
                t0_pending.append({"shot_id": sid, **h})
                continue
            to_run.append(sh)

        if t0_pending:
            pledger.upsert_batch(batch_id, budget_cny=budget_cap, spent_cny=pledger.batch_spent_cny(batch_id), status="t0_waiting")
            return {"batch_id": batch_id, "status": "t0_waiting", "t0_handoffs": t0_pending, "completed_so_far": results}

        def _exec_shot(sh: dict[str, Any]) -> tuple[str, dict[str, Any]]:
            sid = str(sh["id"])
            kind = str(sh.get("kind") or "image")
            refs = [_resolve_ref_token(str(r), outputs_by_shot, base_dir) for r in (sh.get("refs") or [])]
            ff = _resolve_ref_token(str(sh["first_frame"]), outputs_by_shot, base_dir) if sh.get("first_frame") else None
            out_rel = sh.get("out")
            out_p = (run_dir / out_rel) if out_rel else None
            res = run_single_shot(
                cfg, gledger, pledger, kind=kind, prompt=str(sh.get("prompt") or ""), out_path=out_p,
                slot=sh.get("slot"), recipe=sh.get("recipe") or spec.get("recipe"),
                fidelity=sh.get("fidelity"), style=sh.get("style"), motion_audio=sh.get("motion_audio"),
                tier=sh.get("tier"), explore=sh.get("explore"), refs=refs, first_frame=ff,
                seconds=int(sh.get("seconds") or 5), size=sh.get("size"), min_res=sh.get("min_res"),
                no_badge=bool(sh.get("no_badge", False)), transparent=bool(sh.get("transparent", False)),
                white_bg=bool(sh.get("white_bg", False)), pack_preset=sh.get("pack_preset"),
                poster=sh.get("poster"), run_critic=bool(sh.get("critic", eff_auto_fix > 0)), auto_fix=eff_auto_fix,
                track_id=str(sh.get("track_id") or track_id), batch_id=batch_id, shot_id=sid,
                risk_notes=str(sh.get("risk_notes") or ""), batch_budget_cny=budget_cap,
                runner_fn=runner_fn, critic_fn=critic_fn,
            )
            return sid, res

        with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(to_run)))) as ex:
            futs = [ex.submit(_exec_shot, sh) for sh in to_run]
            for fut in as_completed(futs):
                sid, res = fut.result()
                results[sid] = res
                if res.get("output_path") and Path(str(res["output_path"])).exists():
                    outputs_by_shot[sid] = Path(str(res["output_path"]))

    # Assemble single Batch Contact Sheet for Boss & Agent sign-off
    board_items = []
    for sid, r in results.items():
        preview = (r.get("poster") or {}).get("output_path") or r.get("l2_sheet") or r.get("output_path")
        board_items.append({
            "shot_id": sid, "preview_path": preview,
            "origin_type": ((r.get("asset") or {}).get("origin_type") or "ai"),
            "l1_passed": (r.get("l1_qa") or {}).get("passed", True),
            "l3_score": (r.get("l3_verdict") or {}).get("total_score"),
            "status": r.get("status", "completed"),
        })
    board = make_batch_review_sheet(board_items, run_dir / "qa" / f"batch_review_{batch_id}.png")
    spent = pledger.batch_spent_cny(batch_id)
    pledger.upsert_batch(batch_id, budget_cny=budget_cap, spent_cny=spent, status="completed", review_sheet_path=board.get("sheet_path", ""))
    return {
        "batch_id": batch_id, "status": "completed", "spent_cny": spent,
        "review_sheet_path": board.get("sheet_path", ""), "results": results,
    }


def resume_batch(
    cfg: ForgeConfig,
    gledger: GlobalLedger,
    pledger: ProjectLedger,
    *,
    batch_id: str | None = None,
    poll_fn_override: Callable[[ChannelSpec, str, Path], dict[str, Any]] | None = None,
    runner_fn: Callable[[ChannelSpec, GenerationRequest], dict[str, Any]] | None = None,
    critic_fn: Callable[[str, str, list[Path]], str] | None = None,
) -> dict[str, Any]:
    """Pull any submitted remote async video jobs first (preventing duplicate billing), then resume spec if present."""
    pending_async = pledger.list_jobs(batch_id=batch_id, statuses=["submitted"])
    pulled: list[dict[str, Any]] = []
    base_dir = cfg.project_root or cfg.state_dir
    for job in pending_async:
        if not job.get("remote_task_id") or not job.get("provider"):
            continue
        spec = cfg.get_channel(str(job["provider"]))
        out_p = (base_dir / str(job["output_rel_path"])).resolve()
        poller = poll_fn_override or (lambda sp, tid, op: poll_channel_video(cfg, sp, tid, op))
        res = poller(spec, str(job["remote_task_id"]), out_p)
        if res.get("status") == "completed":
            pledger.upsert_job({**job, "status": "completed"})
        pulled.append({"job_id": job["job_id"], "shot_id": job["shot_id"], **res})

    resumed_batch = None
    if batch_id:
        b = pledger.get_batch(batch_id)
        if b and b.get("spec_path") and Path(b["spec_path"]).is_file():
            resumed_batch = run_batch_spec(cfg, gledger, pledger, Path(b["spec_path"]), runner_fn=runner_fn, critic_fn=critic_fn)
    return {"pulled_async_jobs": pulled, "resumed_batch": resumed_batch}

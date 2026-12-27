"""Zero-ceremony single-shot pipeline (image / video / real-prep), Flagship tournament PK, and T0 prep/ingest."""

from __future__ import annotations

import datetime as dt
import hashlib
import shutil
from pathlib import Path
from typing import Any, Callable

from media_forge_pkg.config import ForgeConfig
from media_forge_pkg.db import GlobalLedger, ProjectLedger, file_sha256, new_id, utc_now_iso
from media_forge_pkg.ops.pack import extract_poster, pack_image, pack_web_mp4
from media_forge_pkg.ops.real_prep import prep_real_media
from media_forge_pkg.providers.base import ChannelSpec, GenerationRequest
from media_forge_pkg.providers.governance import check_post_run_drift
from media_forge_pkg.providers.router import execute_generation
from media_forge_pkg.qa.critic import run_blind_critic, run_tournament_pick
from media_forge_pkg.qa.l1_image import IMAGE_EXTS, qa_image_l1
from media_forge_pkg.qa.l1_video import qa_video_l1
from media_forge_pkg.qa.recovery import plan_recovery
from media_forge_pkg.qa.sheets import make_diff_sheet, make_tournament_sheet, make_video_contact_sheet
from media_forge_pkg.sinks.foreign_trade import sync_asset_to_foreign_trade_manifest
from media_forge_pkg.styles import StyleKit, compile_prompt, load_style_kit
from media_forge_pkg.traits import ResolvedTraits, resolve_traits


def _default_run_dir(cfg: ForgeConfig, slug: str) -> Path:
    day = dt.date.today().isoformat()
    return cfg.state_dir / "runs" / day / slug


def _sync_project_sink(cfg: ForgeConfig, asset_row: dict[str, Any]) -> dict[str, Any] | None:
    sink = cfg.project_raw.get("sink") or {}
    if sink.get("type") == "foreign_trade_manifest" and cfg.project_root is not None:
        mpath = (cfg.project_root / str(sink.get("manifest_path") or ".soho-state/media/media-manifest.json")).resolve()
        return sync_asset_to_foreign_trade_manifest(manifest_path=mpath, asset=asset_row, repo_root=cfg.project_root)
    return None


def _finalize_and_record_asset(
    cfg: ForgeConfig,
    pledger: ProjectLedger,
    *,
    raw_file: Path,
    final_out: Path,
    kind: str,
    traits: ResolvedTraits,
    track_id: str = "",
    source_url: str = "",
    raw_source: Path | None = None,
    style_id: str = "",
    l1_passed: bool = True,
    l3_verdict: dict[str, Any] | None = None,
    risk_notes: str = "",
    pack_preset: str | None = None,
    poster: bool = False,
    silent: bool = True,
) -> dict[str, Any]:
    final_out.parent.mkdir(parents=True, exist_ok=True)
    poster_res = None
    pack_res = None
    if kind == "image":
        if pack_preset and pack_preset != "raw":
            pack_res = pack_image(raw_file, final_out, preset=pack_preset)
        elif raw_file.resolve() != final_out.resolve():
            shutil.copy2(raw_file, final_out)
    else:
        if pack_preset in ("web-mp4-silent", "web-mp4-social"):
            p_path = final_out.with_name(f"{final_out.stem}-poster.webp") if poster else None
            pack_res = pack_web_mp4(raw_file, final_out, silent=(silent or pack_preset == "web-mp4-silent"), poster_path=p_path)
            poster_res = pack_res.get("poster")
        else:
            if raw_file.resolve() != final_out.resolve():
                shutil.copy2(raw_file, final_out)
            if poster:
                poster_res = extract_poster(final_out, final_out.with_name(f"{final_out.stem}-poster.webp"))

    l3_score = l3_verdict.get("total_score") if l3_verdict else None
    approved = "approved" if (l1_passed and (l3_verdict is None or l3_verdict.get("verdict") == "APPROVE")) else "pending"
    asset = pledger.upsert_asset({
        "sha256": file_sha256(final_out) if final_out.exists() else "",
        "rel_path": cfg.to_rel_path(final_out),
        "media_type": kind,
        "origin_type": traits.default_origin_type(),
        "track_id": track_id,
        "source_url": source_url,
        "raw_source_rel": cfg.to_rel_path(raw_source) if raw_source else "",
        "style_id": style_id,
        "l1_passed": l1_passed,
        "l3_score": l3_score,
        "l3_reviewer": str((l3_verdict or {}).get("reviewer_model") or ""),
        "risk_notes": risk_notes,
        "approved_state": approved,
        "sink_synced_at": utc_now_iso(),
    })
    sink_res = _sync_project_sink(cfg, asset)
    return {"output_path": str(final_out), "pack": pack_res, "poster": poster_res, "asset": asset, "sink": sink_res}


def run_single_shot(
    cfg: ForgeConfig,
    gledger: GlobalLedger,
    pledger: ProjectLedger,
    *,
    kind: str,
    prompt: str,
    out_path: Path | None = None,
    slot: str | None = None,
    recipe: str | None = None,
    fidelity: str | None = None,
    style: str | None = None,
    motion_audio: str | None = None,
    tier: str | None = None,
    explore: int | None = None,
    refs: list[Path] | None = None,
    first_frame: Path | None = None,
    seconds: int = 5,
    size: str | None = None,
    min_res: int | None = None,
    no_badge: bool = False,
    transparent: bool = False,
    white_bg: bool = False,
    with_audio: bool = False,
    wait: bool = True,
    pack_preset: str | None = None,
    poster: bool | None = None,
    run_critic: bool = False,
    auto_fix: int = 0,
    track_id: str = "",
    batch_id: str = "",
    shot_id: str = "",
    source_url: str = "",
    risk_notes: str = "",
    allow_outside: bool = False,
    allow_unverified: bool = False,
    dry_run: bool = False,
    batch_budget_cny: float | None = None,
    runner_fn: Callable[[ChannelSpec, GenerationRequest], dict[str, Any]] | None = None,
    critic_fn: Callable[[str, str, list[Path]], str] | None = None,
) -> dict[str, Any]:
    traits = resolve_traits(
        kind=kind, recipe=recipe, project_recipes=cfg.project_raw.get("recipes"),
        default_style=str(cfg.project_raw.get("default_style") or ""),
        fidelity=fidelity, style=style, motion_audio=motion_audio, tier=tier,
        pack_preset=pack_preset, poster=poster,
    )
    style_kit: StyleKit | None = load_style_kit(cfg, traits.style)
    eff_slot = slot or traits.default_slot(kind)
    eff_explore = explore if explore is not None else (2 if (kind == "image" and traits.tier == "flagship") else 1)
    slug = shot_id or new_id("img" if kind == "image" else "vid")
    run_dir = _default_run_dir(cfg, batch_id or slug)
    default_ext = ".mp4" if kind == "video" else (".webp" if str(traits.delivery.get("pack_preset", "")).startswith("webp") else ".png")
    target_out = cfg.enforce_write_fence(out_path or (run_dir / "deliverables" / f"{slug}{default_ext}"), allow_outside=allow_outside)

    compiled = compile_prompt(prompt, traits=traits, style_kit=style_kit, lessons=gledger.list_lessons(limit=2))
    ref_list = [Path(r).resolve() for r in (refs or []) if Path(r).exists()]
    ff_path = Path(first_frame).resolve() if (first_frame and Path(first_frame).exists()) else None
    eff_size = size or (traits.delivery.get("ratio") if traits.delivery.get("ratio") != "original" else None)

    if dry_run:
        req = GenerationRequest(
            kind=kind, prompt=compiled, out_path=target_out, ref_images=ref_list, first_frame=ff_path,
            seconds=seconds, size=eff_size, transparent=transparent, with_audio=with_audio, wait=wait, dry_run=True,
        )
        res = execute_generation(cfg, gledger, slot_or_channel=eff_slot, req=req, min_res=min_res, no_badge=no_badge, allow_unverified=allow_unverified, runner_fn=runner_fn)
        return {"dry_run": True, "traits": traits.to_dict(), "compiled_prompt": compiled, "explore": eff_explore, "route": res, "target_out": str(target_out)}

    excluded_families: set[str] = set()
    cur_prompt = compiled
    last_verdict: dict[str, Any] | None = None
    last_l1: dict[str, Any] = {"passed": True}
    last_sheet: str = ""
    escalation: dict[str, Any] | None = None
    gen_res: dict[str, Any] = {}
    cand_file = run_dir / "candidates" / f"{slug}_r1{'.mp4' if kind == 'video' else '.png'}"

    for loop_idx in range(1, max(1, auto_fix + 1) + 1):
        shot_spent = pledger.shot_spent_cny(batch_id, shot_id) if (batch_id and shot_id) else 0.0
        batch_spent = pledger.batch_spent_cny(batch_id) if batch_id else 0.0
        cand_file = run_dir / "candidates" / f"{slug}_r{loop_idx}{'.mp4' if kind == 'video' else '.png'}"

        # Flagship multi-candidate tournament on loop 1 for images
        if kind == "image" and eff_explore >= 2 and loop_idx == 1:
            cands: list[tuple[str, Path, dict[str, Any]]] = []
            used_ch: set[str] = set()
            for ci in range(eff_explore):
                cpath = run_dir / "candidates" / f"{slug}_c{ci + 1}.png"
                req_c = GenerationRequest(kind="image", prompt=cur_prompt, out_path=cpath, ref_images=ref_list, size=eff_size, transparent=transparent)
                try:
                    rc = execute_generation(
                        cfg, gledger, slot_or_channel=eff_slot, req=req_c, min_res=min_res, no_badge=no_badge,
                        allow_unverified=allow_unverified, exclude_channels=used_ch, exclude_families=excluded_families,
                        shot_spent_cny=shot_spent, batch_spent_cny=batch_spent, batch_budget_cny=batch_budget_cny, runner_fn=runner_fn,
                    )
                    used_ch.add(str(rc.get("provider") or ""))
                    cands.append((f"CAND_{chr(65 + ci)}({rc.get('provider')})", Path(str(rc["output_path"])), rc))
                except Exception:
                    if not cands:
                        raise
            if len(cands) >= 2:
                pk_sheet = Path(make_tournament_sheet([(lbl, p) for lbl, p, _ in cands], run_dir / "qa" / f"pk_{slug}.png", ref_path=ref_list[0] if ref_list else None)["sheet_path"])
                pick = run_tournament_pick(cfg, tournament_sheet=pk_sheet, candidate_labels=[lbl for lbl, _, _ in cands], goal=prompt, style_emphasis=(style_kit.critic_emphasis if style_kit else ""), critic_fn=critic_fn)
                chosen = next((c for c in cands if c[0] == pick["winner"]), cands[0])
                cand_file, gen_res = chosen[1], {**chosen[2], "tournament": pick}
            else:
                cand_file, gen_res = cands[0][1], cands[0][2]
        else:
            req = GenerationRequest(
                kind=kind, prompt=cur_prompt, out_path=cand_file, ref_images=ref_list, first_frame=ff_path,
                seconds=seconds, size=eff_size, transparent=transparent, with_audio=with_audio, wait=wait,
            )
            gen_res = execute_generation(
                cfg, gledger, slot_or_channel=eff_slot, req=req, min_res=min_res, no_badge=no_badge,
                allow_unverified=allow_unverified, exclude_families=excluded_families,
                shot_spent_cny=shot_spent, batch_spent_cny=batch_spent, batch_budget_cny=batch_budget_cny, runner_fn=runner_fn,
            )
            cand_file = Path(str(gen_res.get("output_path") or cand_file))

        idem = hashlib.sha1(f"{batch_id}|{shot_id}|{loop_idx}|{cur_prompt[:120]}".encode("utf-8")).hexdigest()[:16]
        job_row = pledger.upsert_job({
            "batch_id": batch_id, "shot_id": shot_id or slug, "idempotency_key": idem, "kind": kind,
            "provider": gen_res.get("provider"), "relay_id": gen_res.get("relay_id"),
            "remote_task_id": gen_res.get("remote_task_id") or "",
            "status": gen_res.get("status") or "completed", "loop_idx": loop_idx,
            "est_cost_cny": gen_res.get("real_cost_cny") or 0.0, "prompt": cur_prompt,
            "output_rel_path": cfg.to_rel_path(cand_file),
        })

        # Async video still pending (wait=False or timed out)
        if kind == "video" and gen_res.get("status") == "submitted":
            return {"status": "submitted", "job": job_row, "result": gen_res, "alerts": gen_res.get("alerts") or []}

        # L1 QA + L2 sheet + runtime quality drift check
        if kind == "image":
            last_l1 = qa_image_l1(cand_file, white_bg=white_bg, transparent=transparent, check_no_cjk=(traits.fidelity == "real_clean"), ref_path=(ref_list[0] if ref_list else None))
            if ref_list:
                last_sheet = make_diff_sheet(ref_list[0], cand_file, run_dir / "qa" / f"qa_{slug}_r{loop_idx}.png")["sheet_path"]
            else:
                last_sheet = str(cand_file)
            measured_res = max(int((last_l1.get("metrics") or {}).get("width") or 0), int((last_l1.get("metrics") or {}).get("height") or 0))
            det_badge = False
        else:
            last_l1 = qa_video_l1(cand_file, motion_audio=traits.motion_audio, check_corner_badge=bool(gen_res.get("has_corner_badge")))
            last_sheet = make_video_contact_sheet(cand_file, run_dir / "qa" / f"qa_{slug}_r{loop_idx}.png", ref_frame_path=ff_path, peak_motion_sec=(last_l1.get("dynamics") or {}).get("peak_motion_sec"))["sheet_path"]
            meta_v = last_l1.get("meta") or {}
            measured_res = min(int(meta_v.get("width") or 0), int(meta_v.get("height") or 0))
            det_badge = bool((last_l1.get("dynamics") or {}).get("corner_badge_flags"))
        if gen_res.get("provider") and gen_res["provider"] in cfg.channels_map:
            drift_alerts = check_post_run_drift(cfg, gledger, spec=cfg.get_channel(str(gen_res["provider"])), measured_res=measured_res or None, detected_badge=det_badge)
            gen_res.setdefault("alerts", []).extend(drift_alerts)

        if not run_critic and auto_fix <= 0:
            break
        if not last_l1["passed"] and loop_idx <= auto_fix:
            cur_prompt = f"{cur_prompt} Fix technical issues: {', '.join(last_l1['issues'])}."
            continue

        last_verdict = run_blind_critic(
            cfg, gledger, visual_sheet=Path(last_sheet), rubric_id=traits.default_rubric(kind),
            author_model=str(gen_res.get("model") or ""), context_summary=prompt,
            style_emphasis=(style_kit.critic_emphasis if style_kit else ""),
            golden_refs=(style_kit.golden_refs if style_kit else None), l1_report=last_l1, critic_fn=critic_fn,
        )
        pledger.upsert_job({**job_row, "status": "approved" if last_verdict["verdict"] == "APPROVE" else "l3_rejected", "l1": last_l1, "l3": last_verdict})
        plan = plan_recovery(
            prompt=cur_prompt, verdict=last_verdict, author_family=str(gen_res.get("model_family") or ""),
            loop_idx=loop_idx, max_auto_fix=auto_fix, prior_excluded_families=excluded_families,
        )
        if plan.lesson_to_record:
            gledger.add_lesson(**plan.lesson_to_record)
        if not plan.should_retry:
            escalation = plan.escalation_card
            break
        cur_prompt = plan.next_prompt
        excluded_families = plan.exclude_families

    delivery = _finalize_and_record_asset(
        cfg, pledger, raw_file=cand_file, final_out=target_out, kind=kind, traits=traits,
        track_id=track_id, source_url=source_url, raw_source=(ref_list[0] if ref_list else ff_path),
        style_id=(style_kit.id if style_kit else ""), l1_passed=bool(last_l1.get("passed", True)),
        l3_verdict=last_verdict, risk_notes=risk_notes,
        pack_preset=str(traits.delivery.get("pack_preset") or ""), poster=bool(traits.delivery.get("poster")),
        silent=(traits.motion_audio == "silent_bench"),
    )
    return {
        "status": "escalated" if escalation else ("approved" if (last_verdict is None or last_verdict["verdict"] == "APPROVE") else "needs_review"),
        "traits": traits.to_dict(),
        "provider": gen_res.get("provider"),
        "real_cost_cny": gen_res.get("real_cost_cny", 0.0),
        "l1_qa": last_l1,
        "l2_sheet": last_sheet,
        "l3_verdict": last_verdict,
        "escalation": escalation,
        "alerts": gen_res.get("alerts") or [],
        **delivery,
    }


def prep_t0_handoff(
    cfg: ForgeConfig,
    *,
    prompt: str,
    kind: str = "image",
    recipe: str | None = None,
    style: str | None = None,
    fidelity: str | None = None,
    refs: list[Path] | None = None,
    slug: str | None = None,
) -> dict[str, Any]:
    """Compile a Style-Kit-grounded prompt + target path for host-native T0 tools (e.g. Antigravity image-generator)."""
    traits = resolve_traits(kind=kind, recipe=recipe, project_recipes=cfg.project_raw.get("recipes"), default_style=str(cfg.project_raw.get("default_style") or ""), fidelity=fidelity, style=style)
    sk = load_style_kit(cfg, traits.style)
    compiled = compile_prompt(prompt, traits=traits, style_kit=sk)
    sid = slug or new_id("t0")
    out_dir = _default_run_dir(cfg, sid) / "candidates"
    return {
        "mode": "t0_handoff",
        "compiled_prompt": compiled,
        "suggested_output_dir": str(out_dir),
        "style_kit": sk.to_dict() if sk else None,
        "refs": [str(Path(r).resolve()) for r in (refs or [])],
        "next_command": f"mf ingest <generated_file> --source host-native --track <TRACK_ID> --style {traits.style or 'default'} --critic",
    }


def ingest_external_asset(
    cfg: ForgeConfig,
    gledger: GlobalLedger,
    pledger: ProjectLedger,
    *,
    src_file: Path,
    out_path: Path | None = None,
    source_label: str = "host-native",
    ref_path: Path | None = None,
    recipe: str | None = None,
    style: str | None = None,
    origin_type: str | None = None,
    track_id: str = "",
    batch_id: str = "",
    shot_id: str = "",
    pack_preset: str | None = "webp-1500kb",
    white_bg: bool = False,
    run_critic: bool = False,
    risk_notes: str = "",
    allow_outside: bool = False,
    critic_fn: Callable[[str, str, list[Path]], str] | None = None,
) -> dict[str, Any]:
    """Ingest a T0 host-native or external asset through the exact same L1/L2/L3 QA, packing, ledger & sink pipeline."""
    if not src_file.exists():
        raise FileNotFoundError(f"Asset file not found: {src_file}")
    kind = "image" if src_file.suffix.lower() in IMAGE_EXTS else "video"
    traits = resolve_traits(kind=kind, recipe=recipe, project_recipes=cfg.project_raw.get("recipes"), style=style, pack_preset=pack_preset, origin_type=origin_type or "ai_derived")
    sk = load_style_kit(cfg, traits.style)
    slug = shot_id or src_file.stem
    run_dir = _default_run_dir(cfg, batch_id or slug)
    ext = ".webp" if (kind == "image" and str(pack_preset or "").startswith("webp")) else src_file.suffix
    target_out = cfg.enforce_write_fence(out_path or (run_dir / "deliverables" / f"{slug}{ext}"), allow_outside=allow_outside)

    l1 = qa_image_l1(src_file, white_bg=white_bg, ref_path=ref_path) if kind == "image" else qa_video_l1(src_file)
    sheet = (
        make_diff_sheet(ref_path, src_file, run_dir / "qa" / f"qa_{slug}.png")["sheet_path"]
        if (kind == "image" and ref_path and ref_path.exists())
        else (str(src_file) if kind == "image" else make_video_contact_sheet(src_file, run_dir / "qa" / f"qa_{slug}.png", ref_frame_path=ref_path)["sheet_path"])
    )
    verdict = None
    if run_critic and l1["passed"]:
        verdict = run_blind_critic(
            cfg, gledger, visual_sheet=Path(sheet), rubric_id=traits.default_rubric(kind),
            author_model=source_label, style_emphasis=(sk.critic_emphasis if sk else ""),
            golden_refs=(sk.golden_refs if sk else None), l1_report=l1, critic_fn=critic_fn,
        )
    gledger.record_usage(channel_id=source_label, relay_id="host-native", kind=kind, status="ok", est_cost_cny=0.0, project=cfg.project_name, l1_passed=l1["passed"], l3_score=(verdict["total_score"] if verdict else None))
    pledger.upsert_job({
        "batch_id": batch_id, "shot_id": shot_id or slug, "kind": kind, "provider": source_label,
        "relay_id": "host-native", "status": "approved" if (l1["passed"] and (verdict is None or verdict["verdict"] == "APPROVE")) else "l3_rejected",
        "est_cost_cny": 0.0, "output_rel_path": cfg.to_rel_path(target_out), "l1": l1, "l3": verdict or {},
    })
    delivery = _finalize_and_record_asset(
        cfg, pledger, raw_file=src_file, final_out=target_out, kind=kind, traits=traits,
        track_id=track_id, raw_source=ref_path, style_id=(sk.id if sk else ""),
        l1_passed=l1["passed"], l3_verdict=verdict, risk_notes=risk_notes, pack_preset=pack_preset,
        poster=(kind == "video"),
    )
    return {"ingested_from": source_label, "l1_qa": l1, "l2_sheet": sheet, "l3_verdict": verdict, **delivery}

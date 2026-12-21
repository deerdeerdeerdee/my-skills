#!/usr/bin/env python3
"""media-forge (`mf`) CLI: cross-agent AI image & video production with quota waterfall and two-layer QA."""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from media_forge_pkg import __version__
from media_forge_pkg.adapters import (
    execute_image_waterfall,
    execute_video_waterfall,
    probe_provider,
    pull_video_result,
    select_candidates,
)
from media_forge_pkg.cards import CARD_SIZES, find_headless_browser, render_card
from media_forge_pkg.composer import (
    AUDIO_BED_MOODS,
    OVERLAY_STYLES,
    VIDEO_RATIOS,
    compose_video,
    generate_ambient_bed,
    render_editorial_overlay,
)
from media_forge_pkg.config import (
    CooldownStore,
    detect_magpie_bin,
    init_home_config,
    load_config,
    update_provider_state,
)
from media_forge_pkg.director import (
    BLUEPRINTS,
    CHANNEL_DEFAULTS,
    PlaybookStore,
    create_creative_brief,
    prepare_critic_packet,
    record_critic_verdict,
)
from media_forge_pkg.manifest import GuardrailError, WorkspaceManifest, new_job_id
from media_forge_pkg.post_ops import PRESETS, clean_white_bg, extract_last_frame, pack_image
from media_forge_pkg.qa import make_diff_sheet, qa_image_l1, qa_video, scan_raw_media
from media_forge_pkg.tts import VOICE_PRESETS, synthesize_tts


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def cmd_init(args: argparse.Namespace) -> int:
    res = init_home_config(home_dir=Path(args.home_dir) if args.home_dir else None, overwrite=args.overwrite)
    _emit(res)
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config(home_dir=Path(args.home_dir) if args.home_dir else None)
    cd = CooldownStore(cfg.home_dir)
    providers_summary = {}
    for pname in (cfg.raw.get("providers") or {}):
        sp = cfg.get_provider(pname)
        providers_summary[pname] = {
            "protocol": sp.protocol,
            "model": sp.model,
            "tier": sp.tier,
            "enabled": sp.enabled,
            "secret_ready": True if not sp.api_key_env else bool(sp.api_key),
            "est_cost_usd": sp.estimated_cost(),
        }
    _emit(
        {
            "version": __version__,
            "home_dir": str(cfg.home_dir),
            "config_exists": (cfg.home_dir / "config.yaml").exists(),
            "binaries": {
                "magpie": detect_magpie_bin(),
                "ffmpeg": shutil.which("ffmpeg"),
                "ffprobe": shutil.which("ffprobe"),
                "headless_browser": find_headless_browser(),
                "tesseract": shutil.which("tesseract"),
            },
            "optional_packages": {
                "edge_tts": importlib.util.find_spec("edge_tts") is not None,
                "rembg": importlib.util.find_spec("rembg") is not None,
                "rapidocr_onnxruntime": importlib.util.find_spec("rapidocr_onnxruntime") is not None,
            },
            "slots": cfg.raw.get("slots") or {},
            "providers": providers_summary,
            "active_cooldowns": cd.active_entries(),
        }
    )
    return 0


def cmd_workspace_init(args: argparse.Namespace) -> int:
    mf = WorkspaceManifest(args.workspace, profile=args.profile)
    res = mf.init_dirs()
    _emit(res)
    return 0


def cmd_intake(args: argparse.Namespace) -> int:
    _emit(scan_raw_media(Path(args.workspace).resolve()))
    return 0


def cmd_register(args: argparse.Namespace) -> int:
    ws = WorkspaceManifest(args.workspace)
    src = Path(args.file).resolve()
    if not src.exists():
        raise FileNotFoundError(f"File not found: {src}")
    dest = ws.root / "candidates" / src.name
    if src != dest:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    l1 = qa_image_l1(dest, white_bg=args.white_bg, max_mb=args.max_mb) if dest.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"} else {"passed": True}
    jid = new_job_id("reg")
    entry = ws.record_job(
        {
            "job_id": jid,
            "kind": "register",
            "slot": args.slot,
            "shot_id": args.shot,
            "provider": args.source,
            "tier": "T0_host_native_sub",
            "output_path": str(dest),
            "source_refs": [args.ref] if args.ref else [],
            "est_cost_usd": 0.0,
            "status": "l1_passed" if l1.get("passed") else "l1_flagged",
            "l1_qa": l1,
            "risk_notes": args.risk_notes or "",
        }
    )
    diff_info = None
    if args.ref and Path(args.ref).exists() and dest.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
        diff_info = make_diff_sheet(Path(args.ref), dest, ws.root / "candidates" / f"qa_{jid}.png")
    _emit({"job": entry, "l1_qa": l1, "diff_sheet": diff_info})
    return 0


def cmd_img_gen(args: argparse.Namespace) -> int:
    cfg = load_config(home_dir=Path(args.home_dir) if args.home_dir else None)
    ws = WorkspaceManifest(args.workspace)
    ws.init_dirs()
    chain = cfg.slot_chain(args.slot)
    first_est = min((p.estimated_cost() for p in chain if p.enabled), default=0.0)
    ws.check_guardrails(est_cost_usd=first_est, max_budget_usd=args.max_budget, shot_id=args.shot, max_retries=args.max_retries)

    jid = new_job_id("img")
    out_path = Path(args.out).resolve() if args.out else (ws.root / "candidates" / f"{jid}.png")
    refs = [Path(r).resolve() for r in (args.ref or [])]

    res = execute_image_waterfall(
        cfg,
        slot_or_provider=args.slot,
        prompt=args.prompt,
        out_path=out_path,
        ref_images=refs,
        resolution=args.resolution,
        size=args.size,
        min_res=args.min_res,
        no_badge=args.no_badge,
        transparent=args.transparent,
        allow_unverified=args.allow_unverified,
        dry_run=args.dry_run,
    )
    if args.dry_run:
        _emit(res)
        return 0

    actual_path = Path(res["output_path"])
    l1 = qa_image_l1(actual_path, white_bg=args.white_bg, max_mb=args.max_mb)
    entry = ws.record_job(
        {
            "job_id": jid,
            "kind": "image",
            "slot": args.slot,
            "shot_id": args.shot,
            "provider": res.get("provider"),
            "tier": res.get("tier"),
            "relay_id": res.get("relay_id"),
            "model": res.get("model"),
            "prompt": args.prompt,
            "source_refs": [str(r) for r in refs],
            "output_path": str(actual_path),
            "est_cost_usd": res.get("est_cost_usd", 0.0),
            "real_cost_cny": res.get("real_cost_cny", 0.0),
            "has_corner_badge": bool(res.get("has_corner_badge", False)),
            "status": "l1_passed" if l1["passed"] else "l1_flagged",
            "l1_qa": l1,
            "risk_notes": args.risk_notes or "",
        }
    )
    diff_info = None
    if refs and refs[0].exists():
        diff_info = make_diff_sheet(refs[0], actual_path, ws.root / "candidates" / f"qa_{jid}.png")
    _emit({"job": entry, "result": res, "l1_qa": l1, "diff_sheet": diff_info})
    return 0


def cmd_vid_submit(args: argparse.Namespace) -> int:
    cfg = load_config(home_dir=Path(args.home_dir) if args.home_dir else None)
    ws = WorkspaceManifest(args.workspace)
    ws.init_dirs()
    chain = cfg.slot_chain(args.slot)
    first_est = min((p.estimated_cost(seconds=args.seconds) for p in chain if p.enabled), default=0.0)
    ws.check_guardrails(est_cost_usd=first_est, max_budget_usd=args.max_budget, shot_id=args.shot, max_retries=args.max_retries)

    jid = new_job_id("vid")
    out_path = Path(args.out).resolve() if args.out else (ws.root / "candidates" / f"{jid}.mp4")
    first_frame = Path(args.image).resolve() if args.image else None

    res = execute_video_waterfall(
        cfg,
        slot_or_provider=args.slot,
        prompt=args.prompt,
        out_path=out_path,
        first_frame=first_frame,
        seconds=args.seconds,
        size=args.size,
        min_res=args.min_res,
        no_badge=args.no_badge,
        with_audio=args.with_audio,
        require_i2v=(False if args.no_i2v else None),
        require_t2v=(args.slot == "vid.t2v"),
        allow_unverified=args.allow_unverified,
        dry_run=args.dry_run,
    )
    if args.dry_run:
        _emit(res)
        return 0

    qa_res = None
    if res.get("status") == "completed" and Path(res["output_path"]).exists():
        qa_res = qa_video(
            Path(res["output_path"]),
            out_sheet_path=ws.root / "candidates" / f"qa_{jid}.png",
            ref_frame_path=first_frame,
        )
    entry = ws.record_job(
        {
            "job_id": jid,
            "kind": "video",
            "slot": args.slot,
            "shot_id": args.shot,
            "provider": res.get("provider"),
            "tier": res.get("tier"),
            "relay_id": res.get("relay_id"),
            "model": res.get("model"),
            "prompt": args.prompt,
            "source_refs": [str(first_frame)] if first_frame else [],
            "remote_task_id": res.get("remote_task_id"),
            "output_path": res.get("output_path"),
            "est_cost_usd": res.get("est_cost_usd", 0.0),
            "real_cost_cny": res.get("real_cost_cny", 0.0),
            "has_corner_badge": bool(res.get("has_corner_badge", False)),
            "status": res.get("status", "submitted"),
            "l1_qa": qa_res,
            "risk_notes": args.risk_notes or "",
        }
    )
    _emit({"job": entry, "result": res, "qa": qa_res})
    return 0


def cmd_vid_pull(args: argparse.Namespace) -> int:
    cfg = load_config(home_dir=Path(args.home_dir) if args.home_dir else None)
    ws = WorkspaceManifest(args.workspace)
    job = next((j for j in reversed(ws.data.get("jobs", [])) if j.get("job_id") == args.job_id or j.get("remote_task_id") == args.job_id), None)
    if not job:
        raise KeyError(f"Job not found: {args.job_id}")
    spec = cfg.get_provider(job["provider"])
    out_path = Path(job["output_path"])
    res = pull_video_result(cfg, spec, remote_task_id=str(job.get("remote_task_id") or args.job_id), out_path=out_path)
    qa_res = None
    if res.get("status") == "completed":
        refs = job.get("source_refs") or []
        qa_res = qa_video(
            Path(res["output_path"]),
            out_sheet_path=ws.root / "candidates" / f"qa_{job['job_id']}.png",
            ref_frame_path=Path(refs[0]) if refs else None,
        )
        ws.update_job(job["job_id"], status="completed", output_path=res["output_path"], l1_qa=qa_res)
    _emit({"job_id": job["job_id"], "result": res, "qa": qa_res})
    return 0


def cmd_qa_img(args: argparse.Namespace) -> int:
    cand = Path(args.candidate).resolve()
    l1 = qa_image_l1(cand, min_dim=args.min_dim, max_mb=args.max_mb, white_bg=args.white_bg, check_no_cjk=args.check_no_cjk)
    diff = None
    if args.ref:
        out_diff = Path(args.diff_out).resolve() if args.diff_out else cand.with_name(f"qa_{cand.stem}.png")
        diff = make_diff_sheet(Path(args.ref).resolve(), cand, out_diff)
    _emit({"l1_qa": l1, "diff_sheet": diff})
    return 0 if l1["passed"] else 1


def cmd_qa_vid(args: argparse.Namespace) -> int:
    vid = Path(args.video).resolve()
    sheet = Path(args.sheet_out).resolve() if args.sheet_out else vid.with_name(f"qa_{vid.stem}.png")
    ref = Path(args.ref_frame).resolve() if args.ref_frame else None
    brief = Path(args.brief).resolve() if args.brief else None
    res = qa_video(
        vid,
        out_sheet_path=sheet,
        ref_frame_path=ref,
        num_frames=args.frames,
        brief_path=brief,
        source_motion_ratio=args.source_motion_ratio,
        audio_mode=args.audio_mode,
        analyze_dynamics=not args.no_dynamics,
    )
    _emit(res)
    return 0 if res["passed"] else 1


def cmd_pack(args: argparse.Namespace) -> int:
    src = Path(args.src).resolve()
    ext = ".png" if PRESETS[args.preset]["format"] == "PNG" else ".webp"
    out = Path(args.out).resolve() if args.out else src.with_name(f"{src.stem}_{args.preset}{ext}")
    res = pack_image(src, out, preset=args.preset)
    _emit(res)
    return 0


def cmd_clean(args: argparse.Namespace) -> int:
    res = clean_white_bg(Path(args.src).resolve(), Path(args.out).resolve(), size=args.size)
    _emit(res)
    return 0


def cmd_last_frame(args: argparse.Namespace) -> int:
    res = extract_last_frame(Path(args.video).resolve(), Path(args.out).resolve())
    _emit(res)
    return 0


def cmd_manifest_mark(args: argparse.Namespace) -> int:
    ws = WorkspaceManifest(args.workspace)
    updated = ws.update_job(
        args.job_id,
        status=args.status,
        l2_score=args.score,
        l2_notes=args.notes or "",
    )
    if args.lock and args.status == "approved":
        ws.lock_asset(args.lock, str(updated.get("output_path") or ""))
    _emit({"updated": updated, "locked_assets": ws.data.get("locked_assets", {})})
    return 0


def cmd_cooldown_clear(args: argparse.Namespace) -> int:
    cfg = load_config(home_dir=Path(args.home_dir) if args.home_dir else None)
    CooldownStore(cfg.home_dir).clear(args.provider)
    _emit({"cleared": args.provider or "all"})
    return 0


def cmd_tts(args: argparse.Namespace) -> int:
    text = Path(args.text_file).read_text(encoding="utf-8").strip() if args.text_file else args.text
    if not text:
        raise ValueError("Provide --text or --text-file.")
    out_audio = Path(args.out).resolve()
    out_srt = Path(args.srt).resolve() if args.srt else None
    res = synthesize_tts(text=text, out_audio=out_audio, voice=args.voice, rate=args.rate, out_srt=out_srt, dry_run=args.dry_run)
    _emit(res)
    return 0


def cmd_card(args: argparse.Namespace) -> int:
    specs: list[tuple[str, str]] = []
    for raw in args.spec or []:
        if "=" in raw:
            k, v = raw.split("=", 1)
            specs.append((k.strip(), v.strip()))
        elif ":" in raw:
            k, v = raw.split(":", 1)
            specs.append((k.strip(), v.strip()))
        else:
            specs.append((raw.strip(), ""))
    res = render_card(
        out_path=Path(args.out).resolve(),
        template=args.template,
        ratio=args.ratio,
        title=args.title,
        subtitle=args.subtitle or "",
        brand=args.brand or "",
        footer=args.footer or "",
        specs=specs,
        image_path=Path(args.image).resolve() if args.image else None,
        theme=args.theme,
    )
    _emit(res)
    return 0


def cmd_compose(args: argparse.Namespace) -> int:
    inputs = [Path(p).resolve() for p in args.inputs]
    out = Path(args.out).resolve()
    qa_sheet = Path(args.qa_sheet).resolve() if args.qa_sheet else out.with_name(f"qa_{out.stem}.png")
    overlays = [None if (p in {"", "none", "-"}) else Path(p).resolve() for p in (args.overlays or [])] or None
    trims = [None if (t in {"", "none", "-"}) else t for t in (args.trims or [])] or None
    res = compose_video(
        inputs=inputs,
        out_path=out,
        ratio=args.ratio,
        fps=args.fps,
        image_duration=args.image_duration,
        audio_path=Path(args.audio).resolve() if args.audio else None,
        bgm_path=Path(args.bgm).resolve() if args.bgm else None,
        bgm_volume=args.bgm_volume,
        srt_path=Path(args.srt).resolve() if args.srt else None,
        qa_sheet_path=qa_sheet,
        crop_mode=args.crop_mode,
        strip_corner_badge=args.strip_corner_badge,
        sharpen=args.sharpen,
        crossfade=args.crossfade,
        overlay_pngs=overlays,
        trim_specs=trims,
        brief_path=Path(args.brief).resolve() if args.brief else None,
        audio_mode=args.audio_mode,
        manifest_path=Path(args.manifest).resolve() if args.manifest else None,
        auto_badge=not args.no_auto_badge,
        dry_run=args.dry_run,
    )
    _emit(res)
    return 0 if (args.dry_run or res.get("qa", {}).get("passed", True)) else 1


def _default_playbook_path(args: argparse.Namespace) -> Path:
    if getattr(args, "playbook_file", None):
        return Path(args.playbook_file).resolve()
    home = Path(args.home_dir).resolve() if getattr(args, "home_dir", None) else (Path.home() / ".media-forge")
    return home / "playbooks.json"


def cmd_brief(args: argparse.Namespace) -> int:
    ws = Path(args.workspace).resolve()
    hist = Path(args.history_dir).resolve() if args.history_dir else ws.parent
    res = create_creative_brief(
        ws,
        audience=args.audience,
        channel=args.channel,
        goal=args.goal,
        product_type=args.product_type or "",
        blueprint=args.blueprint,
        visual_tone=args.visual_tone,
        audio_mode=args.audio_mode,
        overlay_style=args.overlay_style,
        ratio=args.ratio,
        min_motion_ratio=args.min_motion,
        max_static_sec=args.max_static,
        forbid_tts=True if args.forbid_tts else (False if args.allow_tts else None),
        inspiration_refs=args.inspiration_ref or [],
        inspiration_note=args.inspiration_note or "",
        history_root=hist,
        playbook_path=_default_playbook_path(args),
    )
    _emit(res)
    return 0


def cmd_blueprints(args: argparse.Namespace) -> int:
    store = PlaybookStore(_default_playbook_path(args))
    _emit(
        {
            "note": "Starter seeds are optional shortcuts, NOT a closed allowlist. Pass any custom --blueprint or --channel to `mf brief`.",
            "starter_seeds": BLUEPRINTS,
            "active_playbooks": store.list_all(),
            "channel_defaults": CHANNEL_DEFAULTS,
        }
    )
    return 0


def cmd_playbook(args: argparse.Namespace) -> int:
    store = PlaybookStore(_default_playbook_path(args))
    action = args.playbook_action
    if action == "list":
        _emit(
            {
                "playbook_path": str(store.path),
                "active_playbooks": store.list_all(include_retired=args.include_retired, channel=args.channel),
            }
        )
        return 0
    if action == "promote":
        res = store.promote(
            name=args.name,
            title=args.title or "",
            channels=args.channel or [],
            visual_tone=args.visual_tone or "",
            audio_mode=args.audio_mode,
            overlay_style=args.overlay_style,
            min_motion_ratio=args.min_motion,
            max_static_sec=args.max_static,
            forbid_tts=args.forbid_tts,
            evidence_score=args.score,
            real_outcome=args.outcome or "",
            source_workspace=args.workspace or "",
            notes=args.notes or "",
        )
        _emit(res)
        return 0
    if action == "retire":
        res = store.retire(args.name, reason=args.reason or "")
        _emit(res)
        return 0
    raise ValueError(f"Unknown playbook action: {action}")


def cmd_overlay(args: argparse.Namespace) -> int:
    res = render_editorial_overlay(
        title=args.title,
        subtitle=args.subtitle or "",
        eyebrow=args.eyebrow or "",
        cta=args.cta or "",
        style=args.style,
        position=args.position,
        ratio=args.ratio,
        out_path=Path(args.out).resolve(),
    )
    _emit(res)
    return 0


def cmd_audio_bed(args: argparse.Namespace) -> int:
    res = generate_ambient_bed(
        out_path=Path(args.out).resolve(),
        duration_sec=args.duration,
        mood=args.mood,
    )
    _emit(res)
    return 0


def cmd_critique_prep(args: argparse.Namespace) -> int:
    ws = Path(args.workspace).resolve()
    vid = Path(args.video).resolve()
    brief = Path(args.brief).resolve() if args.brief else (ws / "creative_brief.json")
    sheet = Path(args.sheet_out).resolve() if args.sheet_out else (ws / "candidates" / f"qa_critic_{vid.stem}_r{args.loop}.png")
    l1 = qa_video(
        vid,
        out_sheet_path=sheet,
        brief_path=brief if brief.exists() else None,
        source_motion_ratio=args.source_motion_ratio,
        audio_mode=args.audio_mode,
    )
    res = prepare_critic_packet(ws, video_path=vid, l1_report=l1, brief_path=brief if brief.exists() else None, loop_index=args.loop)
    _emit(res)
    return 0


def cmd_critique_record(args: argparse.Namespace) -> int:
    scores = json.loads(args.scores_json) if args.scores_json else {}
    res = record_critic_verdict(
        Path(args.workspace).resolve(),
        video_path=Path(args.video).resolve(),
        reviewer_model=args.reviewer_model,
        total_score=args.score,
        verdict=args.verdict,
        scores=scores,
        failed_dims=args.failed_dim or [],
        blocking_issues=args.issue or [],
        rewrite_actions=args.action or [],
        loop_index=args.loop,
    )
    _emit(res)
    return 0 if res["review"]["verdict"] == "APPROVE" else 1


def cmd_channels(args: argparse.Namespace) -> int:
    cfg = load_config(home_dir=Path(args.home_dir) if args.home_dir else None)
    cd = CooldownStore(cfg.home_dir)
    specs = cfg.slot_chain(args.slot) if args.slot else cfg.all_providers()
    rows: list[dict[str, Any]] = []
    for sp in specs:
        if not args.all and (not sp.enabled or sp.status == "broken"):
            continue
        cooling = cd.is_cooling(sp.name)
        rows.append(
            {
                "name": sp.name,
                "status": sp.status,
                "funded": sp.funded,
                "enabled": sp.enabled,
                "tier": sp.tier,
                "relay_id": sp.effective_relay_id,
                "group": sp.group_name,
                "protocol": sp.protocol,
                "model": sp.model,
                "cost_cny": sp.estimated_cost_cny(),
                "quality": sp.quality_score,
                "secret_ready": True if not sp.api_key_env else bool(sp.api_key),
                "cooling": bool(cooling),
                "capabilities": sp.capabilities,
                "verified_at": sp.verified_at,
                "probe_notes": sp.probe_notes,
            }
        )
    if args.slot and args.preview_route:
        elig, skipped = select_candidates(cfg, slot_or_provider=args.slot, cooldowns=cd, dry_run=True)
        _emit({
            "slot": args.slot,
            "ranked_active": [s.name for s in elig],
            "skipped": skipped,
            "channels": rows,
        })
        return 0
    _emit({"count": len(rows), "slots": cfg.raw.get("slots") or {}, "channels": rows})
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    cfg = load_config(home_dir=Path(args.home_dir) if args.home_dir else None)
    mode = "live" if args.live else "preflight"
    if args.all:
        targets = [sp.name for sp in cfg.all_providers() if sp.enabled]
    elif args.slot:
        targets = [sp.name for sp in cfg.slot_chain(args.slot)]
    elif args.provider:
        targets = [args.provider]
    else:
        raise ValueError("Specify a provider name, --slot <slot>, or --all.")

    results: list[dict[str, Any]] = []
    spent_cny = 0.0
    for pname in targets:
        remaining = max(0.0, round(args.max_budget_cny - spent_cny, 4))
        rep = probe_provider(
            cfg,
            pname,
            mode=mode,
            max_budget_cny=remaining,
            save=not args.no_save,
            poll_timeout_sec=args.poll_timeout,
        )
        spent_cny = round(spent_cny + float(rep.get("cost_cny") or 0.0), 4)
        results.append(rep)

    ok_count = sum(1 for r in results if r.get("ok"))
    _emit({
        "mode": mode,
        "total": len(results),
        "ok": ok_count,
        "total_est_spend_cny": spent_cny,
        "results": results,
    })
    return 0 if ok_count == len(results) else 1


def _parse_bool_flag(val: str | None) -> bool | None:
    if val is None:
        return None
    low = val.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Expected true/false, got '{val}'")


def cmd_channel_set(args: argparse.Namespace) -> int:
    cfg = load_config(home_dir=Path(args.home_dir) if args.home_dir else None)
    cap_updates: dict[str, Any] = {}
    if args.max_res is not None:
        cap_updates["max_res"] = args.max_res
    if args.has_corner_badge is not None:
        cap_updates["has_corner_badge"] = _parse_bool_flag(args.has_corner_badge)
    if args.supports_transparent is not None:
        cap_updates["supports_transparent"] = _parse_bool_flag(args.supports_transparent)
    updated = update_provider_state(
        cfg,
        args.provider,
        status=args.status,
        funded=_parse_bool_flag(args.funded),
        enabled=_parse_bool_flag(args.enabled),
        probe_notes=args.notes,
        capability_updates=cap_updates or None,
        save=True,
    )
    _emit({
        "updated": updated.name,
        "status": updated.status,
        "funded": updated.funded,
        "enabled": updated.enabled,
        "capabilities": updated.capabilities,
        "probe_notes": updated.probe_notes,
    })
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mf", description="media-forge: cross-agent AI image & video production CLI")
    p.add_argument("--home-dir", default=None, help="Override ~/.media-forge config directory")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize ~/.media-forge/config.yaml with auto-detected Magpie waterfall")
    p_init.add_argument("--overwrite", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_doc = sub.add_parser("doctor", help="Check binaries, providers, secrets, and active cooldowns")
    p_doc.set_defaults(func=cmd_doctor)

    p_ws = sub.add_parser("workspace-init", help="Create generic/domain media workspace folders and manifest.json")
    p_ws.add_argument("workspace")
    p_ws.add_argument("--profile", default="generic", choices=["generic", "foreign-trade", "software-dev"])
    p_ws.set_defaults(func=cmd_workspace_init)

    p_in = sub.add_parser("intake", help="Scan raw/ images & videos inside a workspace")
    p_in.add_argument("workspace")
    p_in.set_defaults(func=cmd_intake)

    p_reg = sub.add_parser("register", help="Register a host-native subscription generation (e.g., Antigravity/Codex) into manifest + L1 QA")
    p_reg.add_argument("workspace")
    p_reg.add_argument("file")
    p_reg.add_argument("--slot", default="img.hero")
    p_reg.add_argument("--source", default="host-native-sub")
    p_reg.add_argument("--ref", default=None)
    p_reg.add_argument("--shot", default=None)
    p_reg.add_argument("--white-bg", action="store_true")
    p_reg.add_argument("--max-mb", type=float, default=None)
    p_reg.add_argument("--risk-notes", default="")
    p_reg.set_defaults(func=cmd_register)

    p_ig = sub.add_parser("img-gen", help="Generate/edit an image through the multi-tier quota waterfall + L1 QA")
    p_ig.add_argument("workspace")
    p_ig.add_argument("--slot", default="img.hero", help="Intent slot (img.hero, img.batch) or explicit provider name")
    p_ig.add_argument("--prompt", required=True)
    p_ig.add_argument("--ref", action="append", default=[])
    p_ig.add_argument("--resolution", default=None)
    p_ig.add_argument("--size", default=None)
    p_ig.add_argument("--min-res", type=int, default=None, help="Minimum pixel resolution capability (e.g. 2048, 4096)")
    p_ig.add_argument("--transparent", action="store_true", help="Route only to channels supporting transparent PNG backgrounds")
    p_ig.add_argument("--no-badge", action="store_true", help="Skip channels known to stamp corner watermarks/badges")
    p_ig.add_argument("--allow-unverified", action="store_true", help="Allow unverified channels in slot routing")
    p_ig.add_argument("--out", default=None)
    p_ig.add_argument("--shot", default=None)
    p_ig.add_argument("--max-budget", type=float, default=None)
    p_ig.add_argument("--max-retries", type=int, default=3)
    p_ig.add_argument("--white-bg", action="store_true")
    p_ig.add_argument("--max-mb", type=float, default=None)
    p_ig.add_argument("--risk-notes", default="")
    p_ig.add_argument("--dry-run", action="store_true")
    p_ig.set_defaults(func=cmd_img_gen)

    p_vs = sub.add_parser("vid-submit", help="Generate/submit a video through the quota waterfall + QA contact sheet")
    p_vs.add_argument("workspace")
    p_vs.add_argument("--slot", default="vid.i2v", help="Intent slot (vid.i2v, vid.cinema, vid.t2v) or explicit provider name")
    p_vs.add_argument("--prompt", required=True)
    p_vs.add_argument("--image", default=None, help="Optional first-frame reference image for I2V")
    p_vs.add_argument("--seconds", type=int, default=5)
    p_vs.add_argument("--size", default=None)
    p_vs.add_argument("--min-res", type=int, default=None, help="Minimum video height capability (e.g. 1080 skips 720p pools)")
    p_vs.add_argument("--no-badge", action="store_true", help="Skip channels that stamp platform corner badges (e.g. AI生成)")
    p_vs.add_argument("--with-audio", action="store_true", help="Route only to channels supporting native audio generation")
    p_vs.add_argument("--no-i2v", action="store_true", help="Do not require I2V capability")
    p_vs.add_argument("--allow-unverified", action="store_true", help="Allow unverified channels in slot routing")
    p_vs.add_argument("--out", default=None)
    p_vs.add_argument("--shot", default=None)
    p_vs.add_argument("--max-budget", type=float, default=None)
    p_vs.add_argument("--max-retries", type=int, default=3)
    p_vs.add_argument("--risk-notes", default="")
    p_vs.add_argument("--dry-run", action="store_true")
    p_vs.set_defaults(func=cmd_vid_submit)

    p_vp = sub.add_parser("vid-pull", help="Poll and download an async video job")
    p_vp.add_argument("workspace")
    p_vp.add_argument("job_id")
    p_vp.set_defaults(func=cmd_vid_pull)

    p_qi = sub.add_parser("qa-img", help="Run L1 0-token QA + optional L2 [REF|GEN] diff sheet")
    p_qi.add_argument("candidate")
    p_qi.add_argument("--ref", default=None)
    p_qi.add_argument("--diff-out", default=None)
    p_qi.add_argument("--min-dim", type=int, default=512)
    p_qi.add_argument("--max-mb", type=float, default=None)
    p_qi.add_argument("--white-bg", action="store_true")
    p_qi.add_argument("--check-no-cjk", action="store_true")
    p_qi.set_defaults(func=cmd_qa_img)

    p_qv = sub.add_parser("qa-vid", help="Run L1 ffprobe + anti-PPT/sharpness/badge QA + L2 6-frame contact sheet")
    p_qv.add_argument("video")
    p_qv.add_argument("--ref-frame", default=None)
    p_qv.add_argument("--sheet-out", default=None)
    p_qv.add_argument("--frames", type=int, default=6)
    p_qv.add_argument("--brief", default=None, help="Optional creative_brief.json to enforce anti-PPT & audio-fit gates")
    p_qv.add_argument("--source-motion-ratio", type=float, default=None)
    p_qv.add_argument("--audio-mode", default=None)
    p_qv.add_argument("--no-dynamics", action="store_true")
    p_qv.set_defaults(func=cmd_qa_vid)

    p_pk = sub.add_parser("pack", help="Deterministically pack/compress image for target delivery preset")
    p_pk.add_argument("src")
    p_pk.add_argument("--preset", default="webp-1500kb", choices=sorted(PRESETS))
    p_pk.add_argument("--out", default=None)
    p_pk.set_defaults(func=cmd_pack)

    p_cl = sub.add_parser("clean-bg", help="Deterministic rembg white background cutout")
    p_cl.add_argument("src")
    p_cl.add_argument("out")
    p_cl.add_argument("--size", type=int, default=1500)
    p_cl.set_defaults(func=cmd_clean)

    p_lf = sub.add_parser("last-frame", help="Extract final frame from a video for multi-clip I2V")
    p_lf.add_argument("video")
    p_lf.add_argument("out")
    p_lf.set_defaults(func=cmd_last_frame)

    p_mk = sub.add_parser("manifest-mark", help="Mark a job approved/rejected with L2 score and optional asset lock")
    p_mk.add_argument("workspace")
    p_mk.add_argument("job_id")
    p_mk.add_argument("--status", required=True, choices=["approved", "rejected", "pending"])
    p_mk.add_argument("--score", type=int, default=None)
    p_mk.add_argument("--notes", default="")
    p_mk.add_argument("--lock", default=None, help="Role name to lock if approved (e.g. master_white_bg)")
    p_mk.set_defaults(func=cmd_manifest_mark)

    p_cc = sub.add_parser("cooldown-clear", help="Clear provider cooldowns")
    p_cc.add_argument("--provider", default=None)
    p_cc.set_defaults(func=cmd_cooldown_clear)

    p_tts = sub.add_parser("tts", help="Synthesize free neural voiceover (.mp3 + optional .srt) via edge-tts")
    p_tts.add_argument("--text", default="")
    p_tts.add_argument("--text-file", default=None)
    p_tts.add_argument("--voice", default="en-us-male", help=f"Voice preset ({', '.join(sorted(VOICE_PRESETS))}) or full Edge voice ID")
    p_tts.add_argument("--rate", default="+0%")
    p_tts.add_argument("--out", required=True)
    p_tts.add_argument("--srt", default=None)
    p_tts.add_argument("--dry-run", action="store_true")
    p_tts.set_defaults(func=cmd_tts)

    p_card = sub.add_parser("card", help="Render zero-garble HTML/CSS spec card, feature card, or brand endcard")
    p_card.add_argument("--template", default="spec-card", choices=["spec-card", "brand-endcard", "feature-card"])
    p_card.add_argument("--ratio", default="16:9", choices=sorted(CARD_SIZES))
    p_card.add_argument("--theme", default="light", choices=["light", "dark"])
    p_card.add_argument("--brand", default="")
    p_card.add_argument("--title", required=True)
    p_card.add_argument("--subtitle", default="")
    p_card.add_argument("--spec", action="append", default=[], help="Key=Value spec row (repeatable)")
    p_card.add_argument("--footer", default="")
    p_card.add_argument("--image", default=None)
    p_card.add_argument("--out", required=True)
    p_card.set_defaults(func=cmd_card)

    p_cmp = sub.add_parser("compose", help="Compose clips/images + modular overlays + audio/BGM/SRT into final MP4")
    p_cmp.add_argument("--inputs", nargs="+", required=True, help="Ordered list of .mp4 clips and/or images/cards")
    p_cmp.add_argument("--ratio", default="16:9", choices=sorted(VIDEO_RATIOS))
    p_cmp.add_argument("--fps", type=int, default=30)
    p_cmp.add_argument("--image-duration", type=float, default=3.5)
    p_cmp.add_argument("--audio", default=None, help="Voiceover .mp3/.wav")
    p_cmp.add_argument("--bgm", default=None, help="Optional background music track (auto-ducked)")
    p_cmp.add_argument("--bgm-volume", type=float, default=0.14)
    p_cmp.add_argument("--srt", default=None, help="Optional .srt subtitle file to burn in")
    p_cmp.add_argument("--qa-sheet", default=None)
    p_cmp.add_argument("--crop-mode", default="pad", choices=["pad", "cover", "cover:left", "cover:right"])
    p_cmp.add_argument("--strip-corner-badge", action="store_true", help="Cleanly trim platform corner stamp (e.g. top-left AI badge)")
    p_cmp.add_argument("--sharpen", action="store_true", help="Apply subtle 1080p micro-sharpening and CRF 18 mastering")
    p_cmp.add_argument("--crossfade", type=float, default=0.0, help="Filmic fade crossfade duration in seconds (e.g. 0.35)")
    p_cmp.add_argument("--overlays", nargs="*", default=None, help="Per-clip transparent overlay PNGs (use 'none' to skip a clip)")
    p_cmp.add_argument("--trims", nargs="*", default=None, help="Per-clip start:end trim specs in seconds (e.g. 0.2:4.2 or 'none')")
    p_cmp.add_argument("--brief", default=None, help="Optional creative_brief.json to enforce commercial L1 anti-PPT gate")
    p_cmp.add_argument("--audio-mode", default=None)
    p_cmp.add_argument("--manifest", default=None, help="Optional manifest.json for automatic per-clip corner-badge stripping")
    p_cmp.add_argument("--no-auto-badge", action="store_true", help="Disable automatic per-clip corner-badge stripping from manifest")
    p_cmp.add_argument("--out", required=True)
    p_cmp.add_argument("--dry-run", action="store_true")
    p_cmp.set_defaults(func=cmd_compose)

    p_br = sub.add_parser("brief", help="Create open-world creative_brief.json (any channel or custom blueprint allowed)")
    p_br.add_argument("workspace")
    p_br.add_argument("--audience", required=True)
    p_br.add_argument("--channel", required=True, help="Target channel (e.g. ig_reels, linkedin, site_hero, whatsapp_followup, or any new custom channel)")
    p_br.add_argument("--goal", required=True)
    p_br.add_argument("--product-type", default="")
    p_br.add_argument("--blueprint", default=None, help="Starter seed, evolved playbook, or ANY free-form custom style slug")
    p_br.add_argument("--visual-tone", default=None)
    p_br.add_argument("--audio-mode", default=None)
    p_br.add_argument("--overlay-style", default=None)
    p_br.add_argument("--ratio", default=None)
    p_br.add_argument("--min-motion", type=float, default=None)
    p_br.add_argument("--max-static", type=float, default=None)
    p_br.add_argument("--forbid-tts", action="store_true")
    p_br.add_argument("--allow-tts", action="store_true")
    p_br.add_argument("--inspiration-ref", action="append", default=[], help="URL or video ID of live benchmark inspiration (repeatable)")
    p_br.add_argument("--inspiration-note", default="", help="Key pacing/hook takeaway from live trend/competitor research")
    p_br.add_argument("--history-dir", default=None, help="Parent dir scanned for recent same-channel briefs")
    p_br.add_argument("--playbook-file", default=None, help="Override ~/.media-forge/playbooks.json")
    p_br.set_defaults(func=cmd_brief)

    p_bps = sub.add_parser("blueprints", help="List optional starter seeds and evolved winning playbooks")
    p_bps.add_argument("--playbook-file", default=None)
    p_bps.set_defaults(func=cmd_blueprints)

    p_pb = sub.add_parser("playbook", help="Manage evolving winning creative playbooks (list | promote | retire)")
    p_pb.add_argument("--playbook-file", default=None)
    pb_sub = p_pb.add_subparsers(dest="playbook_action", required=True)

    pb_ls = pb_sub.add_parser("list", help="List active (or all) evolved playbooks")
    pb_ls.add_argument("--channel", default=None)
    pb_ls.add_argument("--include-retired", action="store_true")
    pb_ls.set_defaults(func=cmd_playbook)

    pb_pr = pb_sub.add_parser("promote", help="Graduate a high-scoring or high-converting custom style into active playbooks")
    pb_pr.add_argument("name")
    pb_pr.add_argument("--title", default="")
    pb_pr.add_argument("--channel", action="append", default=[])
    pb_pr.add_argument("--visual-tone", default="")
    pb_pr.add_argument("--audio-mode", default="ambient")
    pb_pr.add_argument("--overlay-style", default="minimal")
    pb_pr.add_argument("--min-motion", type=float, default=0.80)
    pb_pr.add_argument("--max-static", type=float, default=2.0)
    pb_pr.add_argument("--forbid-tts", action="store_true")
    pb_pr.add_argument("--score", type=int, default=None, help="L3 Critic evidence score (e.g. 93)")
    pb_pr.add_argument("--outcome", default="", help="Observed buyer/platform outcome (e.g. '2 RFQs on LinkedIn')")
    pb_pr.add_argument("--workspace", default="")
    pb_pr.add_argument("--notes", default="")
    pb_pr.set_defaults(func=cmd_playbook)

    pb_rt = pb_sub.add_parser("retire", help="Retire an outdated or underperforming playbook")
    pb_rt.add_argument("name")
    pb_rt.add_argument("--reason", default="")
    pb_rt.set_defaults(func=cmd_playbook)

    p_ov = sub.add_parser("overlay", help="Render a transparent-background PNG editorial overlay for video compositing")
    p_ov.add_argument("--title", required=True)
    p_ov.add_argument("--subtitle", default="")
    p_ov.add_argument("--eyebrow", default="")
    p_ov.add_argument("--cta", default="")
    p_ov.add_argument("--style", default="minimal", choices=list(OVERLAY_STYLES))
    p_ov.add_argument("--position", default="bottom-left", choices=["bottom-left", "top-right", "top", "bottom"])
    p_ov.add_argument("--ratio", default="16:9", choices=sorted(VIDEO_RATIOS))
    p_ov.add_argument("--out", required=True)
    p_ov.set_defaults(func=cmd_overlay)

    p_ab = sub.add_parser("audio-bed", help="Synthesize a subtle procedural ambient audio bed (no voiceover)")
    p_ab.add_argument("--mood", default="minimal", choices=list(AUDIO_BED_MOODS))
    p_ab.add_argument("--duration", type=float, default=15.0)
    p_ab.add_argument("--out", required=True)
    p_ab.set_defaults(func=cmd_audio_bed)

    p_cp = sub.add_parser("critique-prep", help="Build a Blind Buyer-POV Critic packet (brief + L1 metrics + 6-frame sheet)")
    p_cp.add_argument("workspace")
    p_cp.add_argument("video")
    p_cp.add_argument("--brief", default=None)
    p_cp.add_argument("--sheet-out", default=None)
    p_cp.add_argument("--source-motion-ratio", type=float, default=None)
    p_cp.add_argument("--audio-mode", default=None)
    p_cp.add_argument("--loop", type=int, default=1)
    p_cp.set_defaults(func=cmd_critique_prep)

    p_cr = sub.add_parser("critique-record", help="Record cross-model L3 Critic score (<85 triggers auto-rewrite, max 2 loops)")
    p_cr.add_argument("workspace")
    p_cr.add_argument("video")
    p_cr.add_argument("--reviewer-model", required=True)
    p_cr.add_argument("--score", type=int, required=True)
    p_cr.add_argument("--verdict", default=None, choices=["APPROVE", "REJECT"])
    p_cr.add_argument("--scores-json", default=None)
    p_cr.add_argument("--failed-dim", action="append", default=[])
    p_cr.add_argument("--issue", action="append", default=[])
    p_cr.add_argument("--action", action="append", default=[])
    p_cr.add_argument("--loop", type=int, default=1)
    p_cr.set_defaults(func=cmd_critique_record)

    p_ch = sub.add_parser("channels", help="List configured media channels, capabilities, costs, and health status")
    p_ch.add_argument("--slot", default=None, help="Filter by semantic intent slot (img.hero, img.batch, vid.i2v, vid.cinema, vid.t2v)")
    p_ch.add_argument("--all", action="store_true", help="Include disabled and broken channels")
    p_ch.add_argument("--preview-route", action="store_true", help="Show ranked active order and skip reasons for --slot")
    p_ch.set_defaults(func=cmd_channels)

    p_pr = sub.add_parser("probe", help="Two-tier channel verification: L0 preflight ($0) or L1 minimal live test")
    p_pr.add_argument("provider", nargs="?", default=None, help="Explicit provider name to probe")
    p_pr.add_argument("--slot", default=None, help="Probe all providers in a slot")
    p_pr.add_argument("--all", action="store_true", help="Probe all enabled providers")
    p_pr.add_argument("--preflight", action="store_true", help="L0 zero-cost auth & group model preflight (default)")
    p_pr.add_argument("--live", action="store_true", help="L1 minimal real generation probe respecting --max-budget-cny")
    p_pr.add_argument("--max-budget-cny", type=float, default=0.5, help="Hard total RMB cap for --live probes (default 0.5)")
    p_pr.add_argument("--poll-timeout", type=int, default=240, help="Max seconds to poll async video live probes")
    p_pr.add_argument("--no-save", action="store_true", help="Do not persist measured status/capabilities back to config.yaml")
    p_pr.set_defaults(func=cmd_probe)

    p_cs = sub.add_parser("channel-set", help="Update a channel's funded/enabled/status/capability flags in config.yaml")
    p_cs.add_argument("provider")
    p_cs.add_argument("--status", default=None, choices=["verified", "unverified", "standby_unfunded", "broken"])
    p_cs.add_argument("--funded", default=None, help="true or false")
    p_cs.add_argument("--enabled", default=None, help="true or false")
    p_cs.add_argument("--max-res", type=int, default=None)
    p_cs.add_argument("--has-corner-badge", default=None, help="true or false")
    p_cs.add_argument("--supports-transparent", default=None, help="true or false")
    p_cs.add_argument("--notes", default=None)
    p_cs.set_defaults(func=cmd_channel_set)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except GuardrailError as exc:
        _emit({"error": "guardrail_tripped", "message": str(exc)})
        return 2
    except Exception as exc:
        _emit({"error": type(exc).__name__, "message": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

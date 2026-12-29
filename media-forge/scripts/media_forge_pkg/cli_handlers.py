"""Thin CLI command handlers bridging argparse namespaces to media-forge v2.0 core modules."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from media_forge_pkg import __version__
from media_forge_pkg.config import detect_magpie_bin, is_headless_runtime, load_config
from media_forge_pkg.db import GlobalLedger, ProjectLedger, file_sha256, utc_now_iso
from media_forge_pkg.evolve import ecpa_report, hygiene_audit, recharge_advisor
from media_forge_pkg.ops.real_prep import prep_real_media
from media_forge_pkg.ops.render_html import find_headless_browser
from media_forge_pkg.pipeline import _sync_project_sink, run_single_shot
from media_forge_pkg.providers.governance import (
    governance_scorecard,
    relay_add,
    relay_add_channel,
    relay_audit,
    relay_pending,
    relay_promote,
    relay_set_secret,
    relay_set_status,
)
from media_forge_pkg.providers.magpie import sync_magpie_channels
from media_forge_pkg.providers.probe import probe_channel, probe_relay_balances
from media_forge_pkg.providers.router import compute_health_alerts, select_candidates
from media_forge_pkg.qa.critic import run_blind_critic
from media_forge_pkg.qa.l1_image import IMAGE_EXTS, qa_image_l1
from media_forge_pkg.qa.l1_video import qa_video_l1
from media_forge_pkg.qa.sheets import make_buyer_fit_sheet, make_diff_sheet, make_video_contact_sheet
from media_forge_pkg.traits import BUILTIN_RECIPES


def emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def load_ctx(args: argparse.Namespace) -> tuple[Any, GlobalLedger, ProjectLedger]:
    cfg = load_config(
        home_dir=Path(args.home_dir) if args.home_dir else None,
        project_dir=Path(args.project) if args.project else None,
    )
    return cfg, GlobalLedger(cfg.home_dir), ProjectLedger(cfg.project_ledger_path)


def cmd_image(args: argparse.Namespace) -> int:
    cfg, gl, pl = load_ctx(args)
    res = run_single_shot(
        cfg, gl, pl, kind="image", prompt=args.prompt,
        out_path=Path(args.out) if args.out else None, slot=args.slot, recipe=args.recipe,
        fidelity=args.fidelity, style=args.style, tier=args.tier, explore=args.explore,
        refs=[Path(r) for r in (args.ref or [])], size=args.size, min_res=args.min_res,
        no_badge=args.no_badge, transparent=args.transparent, white_bg=args.white_bg,
        pack_preset=args.pack, run_critic=args.critic or args.auto_fix > 0, auto_fix=args.auto_fix,
        track_id=args.track or "", source_url=args.source_url or "", risk_notes=args.risk_notes or "",
        allow_outside=args.allow_outside, allow_unverified=args.allow_unverified, dry_run=args.dry_run,
    )
    emit_json(res)
    return 0


def cmd_video(args: argparse.Namespace) -> int:
    cfg, gl, pl = load_ctx(args)
    res = run_single_shot(
        cfg, gl, pl, kind="video", prompt=args.prompt,
        out_path=Path(args.out) if args.out else None, slot=args.slot, recipe=args.recipe,
        fidelity=args.fidelity, style=args.style, motion_audio=("silent_bench" if args.silent else args.motion_audio),
        tier=args.tier, first_frame=Path(args.image) if args.image else None,
        seconds=args.seconds, size=args.size, min_res=args.min_res, no_badge=args.no_badge,
        with_audio=args.with_audio, wait=not args.no_wait,
        pack_preset=("web-mp4-silent" if args.silent else args.pack), poster=args.poster,
        run_critic=args.critic or args.auto_fix > 0, auto_fix=args.auto_fix,
        track_id=args.track or "", risk_notes=args.risk_notes or "",
        allow_outside=args.allow_outside, allow_unverified=args.allow_unverified, dry_run=args.dry_run,
    )
    emit_json(res)
    return 0


def cmd_real_prep(args: argparse.Namespace) -> int:
    cfg, _, pl = load_ctx(args)
    src = Path(args.src).resolve()
    out = cfg.enforce_write_fence(Path(args.out), allow_outside=args.allow_outside)
    res = prep_real_media(
        src, out, crop=args.crop, preset=args.pack, start_sec=args.start, end_sec=args.end,
        silent=args.silent, poster=args.poster, check_no_cjk=args.check_no_cjk,
    )
    asset = pl.upsert_asset({
        "sha256": file_sha256(out), "rel_path": cfg.to_rel_path(out), "media_type": res["kind"],
        "origin_type": args.origin or "real_cropped", "track_id": args.track or "",
        "source_url": args.source_url or "", "raw_source_rel": cfg.to_rel_path(src),
        "l1_passed": bool((res.get("l1_qa") or {}).get("passed", True)),
        "risk_notes": args.risk_notes or "", "approved_state": "approved", "sink_synced_at": utc_now_iso(),
    })
    res["asset"] = asset
    res["sink"] = _sync_project_sink(cfg, asset)
    emit_json(res)
    return 0


def cmd_qa(args: argparse.Namespace) -> int:
    cfg, gl, _ = load_ctx(args)
    target = Path(args.target).resolve()
    is_img = target.suffix.lower() in IMAGE_EXTS
    ref = Path(args.ref).resolve() if args.ref else None
    buyer_ref = Path(args.match_buyer_ref).resolve() if getattr(args, "match_buyer_ref", None) else None
    if is_img:
        l1 = qa_image_l1(target, white_bg=args.white_bg, transparent=args.transparent, check_no_cjk=args.check_no_cjk, ref_path=ref)
        if buyer_ref:
            if not buyer_ref.exists():
                raise FileNotFoundError(f"Buyer reference image not found: {buyer_ref}")
            sheet = make_buyer_fit_sheet(buyer_ref, target, target.with_name(f"qa_fit_{target.stem}.png"))["sheet_path"]
        elif ref:
            sheet = make_diff_sheet(ref, target, target.with_name(f"qa_{target.stem}.png"))["sheet_path"]
        else:
            sheet = str(target)
    else:
        l1 = qa_video_l1(target, motion_audio=args.motion_audio or "silent_bench", require_web_compat=args.web_compat, check_corner_badge=args.check_badge)
        sheet = make_video_contact_sheet(target, target.with_name(f"qa_{target.stem}.png"), ref_frame_path=ref)["sheet_path"]
    verdict = None
    should_run_critic = bool(args.critic or buyer_ref)
    if should_run_critic:
        default_rubric = "buyer-visual-fit" if (is_img and buyer_ref) else ("product-photo" if is_img else "industrial-demo")
        verdict = run_blind_critic(
            cfg, gl, visual_sheet=Path(sheet), rubric_id=args.rubric or default_rubric,
            author_model=args.author_model or "", context_summary=getattr(args, "context", "") or "", l1_report=l1,
        )
    emit_json({"l1_qa": l1, "l2_sheet": sheet, "l3_verdict": verdict, "buyer_ref": str(buyer_ref) if buyer_ref else None})
    return 0 if (l1["passed"] and (verdict is None or verdict["verdict"] == "APPROVE")) else 1


def cmd_channels(args: argparse.Namespace) -> int:
    cfg, gl, _ = load_ctx(args)
    act = args.ch_action
    if act == "sync":
        emit_json(sync_magpie_channels(cfg, save=not args.dry_run))
        return 0
    if act == "status":
        rep = probe_relay_balances(cfg, gl)
        rep["alerts"] = compute_health_alerts(cfg, gl)
        emit_json(rep)
        return 0
    if act == "probe":
        targets = [sp.name for sp in cfg.all_channels() if sp.enabled] if args.all else [args.channel]
        out = [probe_channel(cfg, gl, t, mode="live" if args.live else "preflight", cap=args.cap, max_budget_cny=args.max_budget_cny) for t in targets]
        emit_json({"results": out})
        return 0 if all(r.get("ok") for r in out) else 1
    if act == "cooldown-clear":
        emit_json({"cleared_rows": gl.clear_cooldown(args.channel)})
        return 0
    if act == "list":
        elig, skipped = (select_candidates(cfg, gl, slot_or_channel=args.slot, kind="video" if args.slot.startswith("vid.") else "image", dry_run=True) if args.slot else (cfg.all_channels(), []))
        emit_json({
            "channels": [{"name": c.name, "source": c.source, "relay_id": c.effective_relay_id, "tier": c.tier, "protocol": c.protocol, "model": c.model, "cost_cny": c.estimated_cost_cny(), "status": c.status, "funded": c.funded} for c in elig],
            "skipped": skipped,
            "alerts": compute_health_alerts(cfg, gl, slot=args.slot),
        })
        return 0
    raise ValueError(f"Unknown channels action: {act}")


def cmd_evolve(args: argparse.Namespace) -> int:
    cfg, gl, _ = load_ctx(args)
    if args.ev_action == "report":
        emit_json(ecpa_report(cfg, gl, days=args.days))
    elif args.ev_action == "recharge":
        emit_json(recharge_advisor(cfg, gl, days=args.days))
    elif args.ev_action == "scorecard":
        emit_json(governance_scorecard(cfg, gl, days=args.days))
    elif args.ev_action == "lessons":
        emit_json({"lessons": gl.list_lessons(limit=args.limit)})
    return 0


def _read_secret_arg(from_stdin: bool, from_env: str | None, value: str | None = None) -> str | None:
    if from_stdin:
        return sys.stdin.read().strip()
    if from_env:
        val = os.environ.get(from_env, "").strip()
        if not val:
            raise ValueError(f"Environment variable '{from_env}' is empty or unset.")
        return val
    return value.strip() if value else None


def cmd_relay(args: argparse.Namespace) -> int:
    cfg, gl, _ = load_ctx(args)
    act = args.relay_action
    if act == "set-secret":
        secret_val = _read_secret_arg(args.stdin, args.from_env, args.value)
        if not secret_val:
            raise ValueError("Provide secret via --stdin, --from-env <ENV>, or --value <SECRET>.")
        emit_json(relay_set_secret(cfg, env_name=args.env_name, value=secret_val))
        return 0
    if act == "add":
        secret_val = _read_secret_arg(args.api_key_stdin, args.api_key_from_env)
        emit_json(relay_add(
            cfg, gl, relay_id=args.relay_id, base_url=args.base_url, api_key_env=args.key_env,
            api_key_value=secret_val, daily_cap_cny=args.daily_cap, manual_topup_cny=args.topup_cny,
            auto_scaffold=not args.no_scaffold,
        ))
        return 0
    if act == "add-channel":
        tmpl = json.loads(args.template_json) if args.template_json else None
        schema = json.loads(args.schema_json) if args.schema_json else None
        emit_json(relay_add_channel(
            cfg, gl, relay_id=args.relay_id, channel_id=args.channel_id, model=args.model,
            protocol=args.protocol, endpoint=args.endpoint, tier=args.tier,
            est_cost_cny=args.est_cost_cny, template=tmpl, schema_profile=schema,
            supports_native_audio=args.with_audio,
        ))
        return 0
    if act == "audit":
        res = relay_audit(cfg, gl, channel_id=args.channel, cap=args.cap, max_budget_cny=args.max_budget_cny, run_critic=args.critic, dry_run=args.dry_run)
        emit_json(res)
        return 0 if res.get("ok") else 1
    if act == "pending":
        emit_json(relay_pending(cfg, gl))
        return 0
    if act == "promote":
        emit_json(relay_promote(cfg, gl, channel_id=args.channel, cost_cny=args.cost_cny, cost_per_sec_cny=args.cost_per_sec_cny, pricing_trust=args.pricing_trust, daily_cap_cny=args.daily_cap))
        return 0
    if act in ("disable", "standby", "enable"):
        st = "active" if act == "enable" else ("disabled" if act == "disable" else "standby")
        emit_json(relay_set_status(cfg, gl, relay_id=args.relay_id, status=st, daily_cap_cny=getattr(args, "daily_cap", None), reason=getattr(args, "reason", "")))
        return 0
    if act == "status":
        emit_json(probe_relay_balances(cfg, gl))
        return 0
    raise ValueError(f"Unknown relay action: {act}")


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg, gl, pl = load_ctx(args)
    payload: dict[str, Any] = {
        "version": __version__,
        "headless": is_headless_runtime(),
        "home_dir": str(cfg.home_dir),
        "project_root": str(cfg.project_root) if cfg.project_root else None,
        "state_dir": str(cfg.state_dir),
        "binaries": {
            "magpie": detect_magpie_bin(),
            "ffmpeg": shutil.which("ffmpeg"),
            "ffprobe": shutil.which("ffprobe"),
            "headless_browser": find_headless_browser(),
        },
        "optional_packages": {
            "rapidocr_onnxruntime": importlib.util.find_spec("rapidocr_onnxruntime") is not None,
            "edge_tts": importlib.util.find_spec("edge_tts") is not None,
        },
        "channel_count": len(cfg.channels_map),
        "recipes": sorted({**BUILTIN_RECIPES, **(cfg.project_raw.get("recipes") or {})}),
        "budgets_cny": cfg.budgets_cny,
    }
    if args.hygiene:
        payload["hygiene"] = hygiene_audit(cfg, gl, pl)
    else:
        payload["alerts"] = compute_health_alerts(cfg, gl)
    emit_json(payload)
    return 0

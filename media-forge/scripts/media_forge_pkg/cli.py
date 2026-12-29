"""Clean 10-family CLI parser for media-forge v2.0 (delegates all execution to cli_handlers)."""

from __future__ import annotations

import argparse
from pathlib import Path

from media_forge_pkg.batch_runner import resume_batch, run_batch_spec
from media_forge_pkg.cli_compat import register_compat_aliases
from media_forge_pkg.cli_handlers import (
    cmd_channels,
    cmd_doctor,
    cmd_evolve,
    cmd_image,
    cmd_qa,
    cmd_real_prep,
    cmd_relay,
    cmd_video,
    emit_json,
    load_ctx,
)
from media_forge_pkg.config import init_home_config
from media_forge_pkg.dashboard import generate_dashboard
from media_forge_pkg.evolve import run_gc
from media_forge_pkg.ops.compose import VIDEO_RATIOS, compose_video, resolve_audio_bed
from media_forge_pkg.ops.render_html import render_html_to_png
from media_forge_pkg.pipeline import ingest_external_asset, prep_t0_handoff
from media_forge_pkg.providers.base import GuardrailError
from media_forge_pkg.styles import add_golden_ref, list_style_kits


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mf", description="media-forge v2.0: cross-agent multimodal visual production engine")
    p.add_argument("--home-dir", default=None)
    p.add_argument("--project", default=None, help="Explicit project root containing .media-forge.yaml")
    sub = p.add_subparsers(dest="cmd", required=True)

    # 1. image
    p_im = sub.add_parser("image", help="Zero-ceremony single image generation/edit + QA + pack + ledger")
    p_im.add_argument("prompt")
    p_im.add_argument("-o", "--out", default=None)
    p_im.add_argument("--slot", default=None)
    p_im.add_argument("--recipe", default=None)
    p_im.add_argument("--fidelity", default=None)
    p_im.add_argument("--style", default=None)
    p_im.add_argument("--tier", default=None, choices=["standard", "flagship"])
    p_im.add_argument("--explore", type=int, default=None)
    p_im.add_argument("--ref", action="append", default=[])
    p_im.add_argument("--size", default=None)
    p_im.add_argument("--min-res", type=int, default=None)
    p_im.add_argument("--no-badge", action="store_true")
    p_im.add_argument("--transparent", action="store_true")
    p_im.add_argument("--white-bg", action="store_true")
    p_im.add_argument("--pack", default=None)
    p_im.add_argument("--critic", action="store_true")
    p_im.add_argument("--auto-fix", type=int, default=0)
    p_im.add_argument("--track", default="")
    p_im.add_argument("--source-url", default="")
    p_im.add_argument("--risk-notes", default="")
    p_im.add_argument("--allow-outside", action="store_true")
    p_im.add_argument("--allow-unverified", action="store_true")
    p_im.add_argument("--dry-run", action="store_true")
    p_im.set_defaults(func=cmd_image)

    # 2. video
    p_vd = sub.add_parser("video", help="Single video generation (default --wait) + L1/L2/L3 QA + poster")
    p_vd.add_argument("prompt")
    p_vd.add_argument("-o", "--out", default=None)
    p_vd.add_argument("--image", default=None, help="First-frame anchor image for I2V")
    p_vd.add_argument("--slot", default=None)
    p_vd.add_argument("--recipe", default=None)
    p_vd.add_argument("--fidelity", default=None)
    p_vd.add_argument("--style", default=None)
    p_vd.add_argument("--motion-audio", default=None)
    p_vd.add_argument("--tier", default=None, choices=["standard", "flagship"])
    p_vd.add_argument("--seconds", type=int, default=5)
    p_vd.add_argument("--size", default=None)
    p_vd.add_argument("--min-res", type=int, default=None)
    p_vd.add_argument("--no-badge", action="store_true")
    p_vd.add_argument("--with-audio", action="store_true")
    p_vd.add_argument("--silent", action="store_true")
    p_vd.add_argument("--poster", action="store_true")
    p_vd.add_argument("--no-wait", action="store_true")
    p_vd.add_argument("--pack", default=None)
    p_vd.add_argument("--critic", action="store_true")
    p_vd.add_argument("--auto-fix", type=int, default=0)
    p_vd.add_argument("--track", default="")
    p_vd.add_argument("--risk-notes", default="")
    p_vd.add_argument("--allow-outside", action="store_true")
    p_vd.add_argument("--allow-unverified", action="store_true")
    p_vd.add_argument("--dry-run", action="store_true")
    p_vd.set_defaults(func=cmd_video)

    # 3. real-prep
    p_rp = sub.add_parser("real-prep", help="First-class real factory photo/video crop, web-pack, and provenance")
    p_rp.add_argument("src")
    p_rp.add_argument("-o", "--out", required=True)
    p_rp.add_argument("--crop", default=None, help="'top,right,bottom,left' in px or %%")
    p_rp.add_argument("--pack", default="webp-1500kb")
    p_rp.add_argument("--start", type=float, default=None)
    p_rp.add_argument("--end", type=float, default=None)
    p_rp.add_argument("--silent", action="store_true")
    p_rp.add_argument("--poster", action="store_true")
    p_rp.add_argument("--check-no-cjk", action="store_true")
    p_rp.add_argument("--origin", default="real_cropped")
    p_rp.add_argument("--track", default="")
    p_rp.add_argument("--source-url", default="")
    p_rp.add_argument("--risk-notes", default="")
    p_rp.add_argument("--allow-outside", action="store_true")
    p_rp.set_defaults(func=cmd_real_prep)

    # 4 & 5. run / resume
    p_rn = sub.add_parser("run", help="Run declarative shots.yaml DAG batch with concurrency, @ref, and review sheet")
    p_rn.add_argument("spec")
    p_rn.add_argument("--concurrency", type=int, default=None)
    p_rn.add_argument("--auto-fix", type=int, default=None)
    p_rn.add_argument("--t0-handoff", action="store_true")
    p_rn.add_argument("--approve-budget", action="store_true")
    p_rn.add_argument("--dry-run", action="store_true")
    p_rn.set_defaults(func=lambda a: (emit_json(run_batch_spec(*load_ctx(a), Path(a.spec), concurrency=a.concurrency, auto_fix=a.auto_fix, t0_handoff=a.t0_handoff, force_approve_budget=a.approve_budget, dry_run=a.dry_run)), 0)[1])

    p_rs = sub.add_parser("resume", help="Pull submitted remote async videos and resume interrupted DAG batch")
    p_rs.add_argument("batch_id", nargs="?", default=None)
    p_rs.set_defaults(func=lambda a: (emit_json(resume_batch(*load_ctx(a), batch_id=a.batch_id)), 0)[1])

    # 6. prep / ingest (T0 host-native workflow)
    p_pp = sub.add_parser("prep", help="Compile Style-Kit prompt & output path for T0 host-native generator")
    p_pp.add_argument("prompt")
    p_pp.add_argument("--recipe", default=None)
    p_pp.add_argument("--style", default=None)
    p_pp.add_argument("--fidelity", default=None)
    p_pp.add_argument("--ref", action="append", default=[])
    p_pp.add_argument("--slug", default=None)
    p_pp.set_defaults(func=lambda a: (emit_json(prep_t0_handoff(load_ctx(a)[0], prompt=a.prompt, recipe=a.recipe, style=a.style, fidelity=a.fidelity, refs=[Path(r) for r in a.ref], slug=a.slug)), 0)[1])

    p_in = sub.add_parser("ingest", help="Ingest T0 host-native or external asset through QA, pack, ledger & sink")
    p_in.add_argument("file")
    p_in.add_argument("-o", "--out", default=None)
    p_in.add_argument("--source", default="host-native")
    p_in.add_argument("--ref", default=None)
    p_in.add_argument("--recipe", default=None)
    p_in.add_argument("--style", default=None)
    p_in.add_argument("--origin", default="ai_derived")
    p_in.add_argument("--track", default="")
    p_in.add_argument("--batch", default="")
    p_in.add_argument("--shot", default="")
    p_in.add_argument("--pack", default="webp-1500kb")
    p_in.add_argument("--white-bg", action="store_true")
    p_in.add_argument("--critic", action="store_true")
    p_in.add_argument("--risk-notes", default="")
    p_in.add_argument("--allow-outside", action="store_true")
    p_in.set_defaults(func=lambda a: (emit_json(ingest_external_asset(*load_ctx(a), src_file=Path(a.file).resolve(), out_path=Path(a.out) if a.out else None, source_label=a.source, ref_path=Path(a.ref).resolve() if a.ref else None, recipe=a.recipe, style=a.style, origin_type=a.origin, track_id=a.track, batch_id=a.batch, shot_id=a.shot, pack_preset=a.pack, white_bg=a.white_bg, run_critic=a.critic, risk_notes=a.risk_notes, allow_outside=a.allow_outside)), 0)[1])

    # 7. qa
    p_qa = sub.add_parser("qa", help="Run L1 + L2 + optional L3 automated blind vision critic on image or video")
    p_qa.add_argument("target")
    p_qa.add_argument("--ref", default=None)
    p_qa.add_argument("--match-buyer-ref", default=None, help="Buyer equipment/product photo for multimodal buyer-visual-fit gate")
    p_qa.add_argument("--rubric", default=None, help="Rubric: product-photo | catalog-white-bg | workshop-real | buyer-visual-fit | industrial-demo | social-clip")
    p_qa.add_argument("--context", default="", help="Optional business context for the blind vision critic")
    p_qa.add_argument("--author-model", default="")
    p_qa.add_argument("--motion-audio", default=None)
    p_qa.add_argument("--white-bg", action="store_true")
    p_qa.add_argument("--transparent", action="store_true")
    p_qa.add_argument("--check-no-cjk", action="store_true")
    p_qa.add_argument("--web-compat", action="store_true")
    p_qa.add_argument("--check-badge", action="store_true")
    p_qa.add_argument("--critic", action="store_true")
    p_qa.set_defaults(func=cmd_qa)

    # 8. compose / render-html
    p_cp = sub.add_parser("compose", help="Multi-clip FFmpeg composer (crossfade, badge trim, static CC0 BGM)")
    p_cp.add_argument("inputs", nargs="+")
    p_cp.add_argument("-o", "--out", required=True)
    p_cp.add_argument("--ratio", default="16:9", choices=sorted(VIDEO_RATIOS))
    p_cp.add_argument("--crop-mode", default="cover", choices=["pad", "cover", "cover:left", "cover:right"])
    p_cp.add_argument("--crossfade", type=float, default=0.0)
    p_cp.add_argument("--bgm", default=None, help="Path or static CC0 bed name inside ~/.media-forge/audio-beds/")
    p_cp.add_argument("--audio", default=None)
    p_cp.add_argument("--strip-corner-badge", action="store_true")
    p_cp.add_argument("--sharpen", action="store_true")
    p_cp.add_argument("--dry-run", action="store_true")
    p_cp.set_defaults(func=lambda a: (emit_json(compose_video(inputs=[Path(p).resolve() for p in a.inputs], out_path=Path(a.out).resolve(), ratio=a.ratio, crop_mode=a.crop_mode, crossfade=a.crossfade, bgm_path=resolve_audio_bed(a.bgm, load_ctx(a)[0].home_dir), audio_path=Path(a.audio).resolve() if a.audio else None, strip_corner_badge=a.strip_corner_badge, sharpen=a.sharpen, dry_run=a.dry_run)), 0)[1])

    p_rh = sub.add_parser("render-html", help="Render any HTML file to opaque or transparent PNG")
    p_rh.add_argument("html_file")
    p_rh.add_argument("-o", "--out", required=True)
    p_rh.add_argument("--size", default="16:9")
    p_rh.add_argument("--transparent", action="store_true")
    p_rh.add_argument("--dry-run", action="store_true")
    p_rh.set_defaults(func=lambda a: (emit_json(render_html_to_png(html_source=Path(a.html_file).resolve(), out_path=Path(a.out).resolve(), size=a.size, transparent=a.transparent, dry_run=a.dry_run)), 0)[1])

    # 9. channels
    p_ch = sub.add_parser("channels", help="Channel control plane: list | sync | status | probe | cooldown-clear")
    ch_sub = p_ch.add_subparsers(dest="ch_action", required=True)
    c_ls = ch_sub.add_parser("list")
    c_ls.add_argument("--slot", default=None)
    c_sy = ch_sub.add_parser("sync")
    c_sy.add_argument("--dry-run", action="store_true")
    ch_sub.add_parser("status")
    c_pr = ch_sub.add_parser("probe")
    c_pr.add_argument("channel", nargs="?", default=None)
    c_pr.add_argument("--all", action="store_true")
    c_pr.add_argument("--live", action="store_true")
    c_pr.add_argument("--cap", default=None)
    c_pr.add_argument("--max-budget-cny", type=float, default=0.5)
    c_cc = ch_sub.add_parser("cooldown-clear")
    c_cc.add_argument("channel", nargs="?", default=None)
    p_ch.set_defaults(func=cmd_channels)

    # 10. relay governance & evolve / style / gc / doctor / init
    p_rl = sub.add_parser("relay", help="Agent-first relay governance: set-secret | add | add-channel | audit | pending | promote | disable | standby | enable | status")
    rl_sub = p_rl.add_subparsers(dest="relay_action", required=True)
    rss = rl_sub.add_parser("set-secret")
    rss.add_argument("env_name")
    rss.add_argument("--stdin", action="store_true", help="Read secret from stdin (recommended for agents)")
    rss.add_argument("--from-env", default=None, help="Copy secret from an existing OS environment variable")
    rss.add_argument("--value", default=None, help="Secret value (masked in output)")
    ra = rl_sub.add_parser("add")
    ra.add_argument("relay_id")
    ra.add_argument("--base-url", required=True)
    ra.add_argument("--key-env", required=True)
    ra.add_argument("--api-key-stdin", action="store_true")
    ra.add_argument("--api-key-from-env", default=None)
    ra.add_argument("--daily-cap", type=float, default=3.0)
    ra.add_argument("--topup-cny", type=float, default=None)
    ra.add_argument("--no-scaffold", action="store_true")
    rac = rl_sub.add_parser("add-channel")
    rac.add_argument("relay_id")
    rac.add_argument("channel_id")
    rac.add_argument("--model", required=True)
    rac.add_argument("--protocol", required=True)
    rac.add_argument("--endpoint", default="")
    rac.add_argument("--tier", default=None)
    rac.add_argument("--est-cost-cny", type=float, default=0.5)
    rac.add_argument("--template-json", default=None)
    rac.add_argument("--schema-json", default=None)
    rac.add_argument("--with-audio", action="store_true")
    rau = rl_sub.add_parser("audit")
    rau.add_argument("channel")
    rau.add_argument("--cap", default=None)
    rau.add_argument("--max-budget-cny", type=float, default=1.0)
    rau.add_argument("--critic", action="store_true")
    rau.add_argument("--dry-run", action="store_true")
    rl_sub.add_parser("pending")
    rpr = rl_sub.add_parser("promote")
    rpr.add_argument("channel")
    rpr.add_argument("--cost-cny", type=float, default=None)
    rpr.add_argument("--cost-per-sec-cny", type=float, default=None)
    rpr.add_argument("--pricing-trust", default="confirmed_paid", choices=["confirmed_free", "confirmed_paid"])
    rpr.add_argument("--daily-cap", type=float, default=None)
    for r_act in ("disable", "standby", "enable"):
        rs = rl_sub.add_parser(r_act)
        rs.add_argument("relay_id")
        rs.add_argument("--daily-cap", type=float, default=None)
        rs.add_argument("--reason", default="")
    rl_sub.add_parser("status")
    p_rl.set_defaults(func=cmd_relay)

    p_ev = sub.add_parser("evolve", help="Empirical ECPA analytics, recharge advisor, governance scorecard, and lessons")
    ev_sub = p_ev.add_subparsers(dest="ev_action", required=True)
    for act_name in ("report", "recharge", "scorecard"):
        s = ev_sub.add_parser(act_name)
        s.add_argument("--days", type=int, default=30)
    el = ev_sub.add_parser("lessons")
    el.add_argument("--limit", type=int, default=20)
    p_ev.set_defaults(func=cmd_evolve)

    p_st = sub.add_parser("style", help="Manage two-tier Style Kits (list | add-golden)")
    st_sub = p_st.add_subparsers(dest="st_action", required=True)
    st_sub.add_parser("list")
    sg = st_sub.add_parser("add-golden")
    sg.add_argument("style_id")
    sg.add_argument("image")
    sg.add_argument("--global-scope", action="store_true")
    p_st.set_defaults(func=lambda a: (emit_json({"styles": list_style_kits(load_ctx(a)[0])} if a.st_action == "list" else add_golden_ref(load_ctx(a)[0], style_id=a.style_id, image_path=Path(a.image).resolve(), project_scope=not a.global_scope)), 0)[1])

    p_gc = sub.add_parser("gc", help="Garbage-collect expired probe_cache and stale temporary artifacts")
    p_gc.add_argument("--days", type=int, default=14)
    p_gc.add_argument("--dry-run", action="store_true")
    p_gc.set_defaults(func=lambda a: (emit_json(run_gc(load_ctx(a)[0], max_age_days=a.days, dry_run=a.dry_run)), 0)[1])

    p_dc = sub.add_parser("doctor", help="Inspect binaries, channels, budgets, and optional hygiene audit")
    p_dc.add_argument("--hygiene", action="store_true")
    p_dc.set_defaults(func=cmd_doctor)

    p_db = sub.add_parser("dashboard", help="Generate zero-daemon static HTML snapshot (channels, ECPA, pending relays, gallery)")
    p_db.add_argument("-o", "--out", default=None)
    p_db.add_argument("--days", type=int, default=30)
    p_db.add_argument("--limit", type=int, default=24)
    p_db.add_argument("--open", action="store_true", help="Open the generated HTML dashboard in default browser")
    p_db.set_defaults(func=lambda a: (emit_json(generate_dashboard(*load_ctx(a), out_path=Path(a.out) if a.out else None, days=a.days, gallery_limit=a.limit, open_browser=a.open)), 0)[1])

    p_in0 = sub.add_parser("init", help="Initialize clean vendor-neutral ~/.media-forge/ home directory")
    p_in0.add_argument("--overwrite", action="store_true")
    p_in0.set_defaults(func=lambda a: (emit_json(init_home_config(home_dir=Path(a.home_dir) if a.home_dir else None, overwrite=a.overwrite)), 0)[1])

    register_compat_aliases(sub, emit_json)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except GuardrailError as exc:
        emit_json({"error": "guardrail_tripped", "message": str(exc)})
        return 2
    except Exception as exc:
        emit_json({"error": type(exc).__name__, "message": str(exc)})
        return 1

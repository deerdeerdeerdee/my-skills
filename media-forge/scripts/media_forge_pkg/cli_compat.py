"""Backward-compatible v0.4 CLI aliases (1-version deprecation bridge so legacy cron prompts never break)."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Callable

from media_forge_pkg.config import load_config
from media_forge_pkg.db import GlobalLedger, ProjectLedger
from media_forge_pkg.extras.tts import VOICE_PRESETS, synthesize_tts
from media_forge_pkg.ops.pack import IMAGE_PRESETS, extract_last_frame, pack_image
from media_forge_pkg.pipeline import ingest_external_asset, run_single_shot
from media_forge_pkg.providers.probe import probe_channel
from media_forge_pkg.qa.l1_image import qa_image_l1
from media_forge_pkg.qa.l1_video import qa_video_l1
from media_forge_pkg.qa.sheets import make_diff_sheet, make_video_contact_sheet


def _warn(old: str, new: str) -> str:
    return f"Deprecated v0.4 command '{old}' -> migrate to `{new}`."


def register_compat_aliases(sub: argparse._SubParsersAction, emit: Callable[[dict[str, Any]], None]) -> None:
    def _cfg_ledgers(args: argparse.Namespace) -> tuple[Any, GlobalLedger, ProjectLedger]:
        cfg = load_config(home_dir=Path(args.home_dir) if args.home_dir else None, project_dir=Path(args.project) if args.project else None)
        return cfg, GlobalLedger(cfg.home_dir), ProjectLedger(cfg.project_ledger_path)

    # img-gen -> image
    p_ig = sub.add_parser("img-gen", help="[v0.4 alias] Use `mf image`")
    p_ig.add_argument("workspace")
    p_ig.add_argument("--slot", default="img.hero")
    p_ig.add_argument("--prompt", required=True)
    p_ig.add_argument("--ref", action="append", default=[])
    p_ig.add_argument("--size", default=None)
    p_ig.add_argument("--min-res", type=int, default=None)
    p_ig.add_argument("--transparent", action="store_true")
    p_ig.add_argument("--no-badge", action="store_true")
    p_ig.add_argument("--white-bg", action="store_true")
    p_ig.add_argument("--allow-unverified", action="store_true")
    p_ig.add_argument("--out", default=None)
    p_ig.add_argument("--risk-notes", default="")
    p_ig.add_argument("--dry-run", action="store_true")

    def _run_ig(args: argparse.Namespace) -> int:
        cfg, gl, pl = _cfg_ledgers(args)
        ws = Path(args.workspace).resolve()
        out = Path(args.out).resolve() if args.out else (ws / "candidates" / "img.png")
        res = run_single_shot(
            cfg, gl, pl, kind="image", prompt=args.prompt, out_path=out, slot=args.slot,
            refs=[Path(r) for r in args.ref], size=args.size, min_res=args.min_res,
            no_badge=args.no_badge, transparent=args.transparent, white_bg=args.white_bg,
            allow_unverified=args.allow_unverified, risk_notes=args.risk_notes,
            allow_outside=True, dry_run=args.dry_run, pack_preset="raw",
        )
        res["deprecation_notice"] = _warn("img-gen", "mf image")
        emit(res)
        return 0

    p_ig.set_defaults(func=_run_ig)

    # vid-submit -> video
    p_vs = sub.add_parser("vid-submit", help="[v0.4 alias] Use `mf video`")
    p_vs.add_argument("workspace")
    p_vs.add_argument("--slot", default="vid.i2v")
    p_vs.add_argument("--prompt", required=True)
    p_vs.add_argument("--image", default=None)
    p_vs.add_argument("--seconds", type=int, default=5)
    p_vs.add_argument("--size", default=None)
    p_vs.add_argument("--min-res", type=int, default=None)
    p_vs.add_argument("--no-badge", action="store_true")
    p_vs.add_argument("--with-audio", action="store_true")
    p_vs.add_argument("--allow-unverified", action="store_true")
    p_vs.add_argument("--out", default=None)
    p_vs.add_argument("--no-wait", action="store_true")
    p_vs.add_argument("--risk-notes", default="")
    p_vs.add_argument("--dry-run", action="store_true")

    def _run_vs(args: argparse.Namespace) -> int:
        cfg, gl, pl = _cfg_ledgers(args)
        ws = Path(args.workspace).resolve()
        out = Path(args.out).resolve() if args.out else (ws / "candidates" / "vid.mp4")
        res = run_single_shot(
            cfg, gl, pl, kind="video", prompt=args.prompt, out_path=out, slot=args.slot,
            first_frame=Path(args.image) if args.image else None, seconds=args.seconds, size=args.size,
            min_res=args.min_res, no_badge=args.no_badge, with_audio=args.with_audio, wait=not args.no_wait,
            allow_unverified=args.allow_unverified, risk_notes=args.risk_notes,
            allow_outside=True, dry_run=args.dry_run, pack_preset="raw", poster=False,
        )
        res["deprecation_notice"] = _warn("vid-submit", "mf video")
        emit(res)
        return 0

    p_vs.set_defaults(func=_run_vs)

    # register -> ingest
    p_reg = sub.add_parser("register", help="[v0.4 alias] Use `mf ingest`")
    p_reg.add_argument("workspace")
    p_reg.add_argument("file")
    p_reg.add_argument("--source", default="host-native-sub")
    p_reg.add_argument("--ref", default=None)
    p_reg.add_argument("--white-bg", action="store_true")
    p_reg.add_argument("--risk-notes", default="")

    def _run_reg(args: argparse.Namespace) -> int:
        cfg, gl, pl = _cfg_ledgers(args)
        res = ingest_external_asset(
            cfg, gl, pl, src_file=Path(args.file).resolve(), source_label=args.source,
            ref_path=Path(args.ref).resolve() if args.ref else None, white_bg=args.white_bg,
            risk_notes=args.risk_notes, allow_outside=True, pack_preset="raw",
        )
        res["deprecation_notice"] = _warn("register", "mf ingest")
        emit(res)
        return 0

    p_reg.set_defaults(func=_run_reg)

    # pack / last-frame / qa-img / qa-vid / probe / tts
    p_pk = sub.add_parser("pack", help="[v0.4 alias] Pack image to delivery preset")
    p_pk.add_argument("src")
    p_pk.add_argument("--preset", default="webp-1500kb", choices=sorted(IMAGE_PRESETS))
    p_pk.add_argument("--out", default=None)
    p_pk.set_defaults(func=lambda a: (emit(pack_image(Path(a.src).resolve(), Path(a.out).resolve() if a.out else Path(a.src).with_suffix(".webp"), preset=a.preset)), 0)[1])

    p_lf = sub.add_parser("last-frame", help="Extract final frame from video")
    p_lf.add_argument("video")
    p_lf.add_argument("out")
    p_lf.set_defaults(func=lambda a: (emit(extract_last_frame(Path(a.video).resolve(), Path(a.out).resolve())), 0)[1])

    p_qi = sub.add_parser("qa-img", help="[v0.4 alias] Use `mf qa`")
    p_qi.add_argument("candidate")
    p_qi.add_argument("--ref", default=None)
    p_qi.add_argument("--white-bg", action="store_true")
    p_qi.add_argument("--check-no-cjk", action="store_true")

    def _run_qi(a: argparse.Namespace) -> int:
        cand = Path(a.candidate).resolve()
        l1 = qa_image_l1(cand, white_bg=a.white_bg, check_no_cjk=a.check_no_cjk, ref_path=Path(a.ref).resolve() if a.ref else None)
        diff = make_diff_sheet(Path(a.ref).resolve(), cand, cand.with_name(f"qa_{cand.stem}.png")) if a.ref else None
        emit({"l1_qa": l1, "diff_sheet": diff, "deprecation_notice": _warn("qa-img", "mf qa")})
        return 0 if l1["passed"] else 1

    p_qi.set_defaults(func=_run_qi)

    p_qv = sub.add_parser("qa-vid", help="[v0.4 alias] Use `mf qa`")
    p_qv.add_argument("video")
    p_qv.add_argument("--ref-frame", default=None)
    p_qv.add_argument("--sheet-out", default=None)

    def _run_qv(a: argparse.Namespace) -> int:
        vid = Path(a.video).resolve()
        l1 = qa_video_l1(vid)
        sheet = make_video_contact_sheet(vid, Path(a.sheet_out).resolve() if a.sheet_out else vid.with_name(f"qa_{vid.stem}.png"), ref_frame_path=Path(a.ref_frame).resolve() if a.ref_frame else None)
        emit({**l1, **sheet, "deprecation_notice": _warn("qa-vid", "mf qa")})
        return 0 if l1["passed"] else 1

    p_qv.set_defaults(func=_run_qv)

    p_pr = sub.add_parser("probe", help="[v0.4 alias] Use `mf channels probe`")
    p_pr.add_argument("provider")
    p_pr.add_argument("--live", action="store_true")
    p_pr.add_argument("--cap", default=None)
    p_pr.add_argument("--max-budget-cny", type=float, default=0.5)
    p_pr.set_defaults(func=lambda a: (emit(probe_channel(*_cfg_ledgers(a)[:2], a.provider, mode="live" if a.live else "preflight", cap=a.cap, max_budget_cny=a.max_budget_cny)), 0)[1])

    p_tts = sub.add_parser("tts", help="[Optional extra] Synthesize narration via edge-tts")
    p_tts.add_argument("--text", required=True)
    p_tts.add_argument("--voice", default="en-us-male", help=f"Choices: {', '.join(sorted(VOICE_PRESETS))}")
    p_tts.add_argument("--out", required=True)
    p_tts.add_argument("--srt", default=None)
    p_tts.add_argument("--dry-run", action="store_true")
    p_tts.set_defaults(func=lambda a: (emit(synthesize_tts(text=a.text, out_audio=Path(a.out).resolve(), voice=a.voice, out_srt=Path(a.srt).resolve() if a.srt else None, dry_run=a.dry_run)), 0)[1])

"""Unit tests for Phase 2: L1 image/video QA, false-positive-free badge/motion checks, L3 blind critic, recovery, and ops."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from media_forge_pkg.cli import build_parser
from media_forge_pkg.config import ForgeConfig
from media_forge_pkg.db import GlobalLedger
from media_forge_pkg.ops.compose import compose_video
from media_forge_pkg.ops.pack import pack_image
from media_forge_pkg.ops.real_prep import prep_real_image
from media_forge_pkg.ops.render_html import render_html_to_png
from media_forge_pkg.qa.critic import RUBRICS, pick_reviewer_models, run_blind_critic, run_tournament_pick, validate_critic_verdict
from media_forge_pkg.qa.l1_image import _classify_rapidocr_cjk, qa_image_l1
from media_forge_pkg.qa.l1_video import _block_max_motion, _detect_corner_text_badge
from media_forge_pkg.qa.recovery import plan_recovery
from media_forge_pkg.qa.sheets import make_batch_review_sheet, make_buyer_fit_sheet, make_diff_sheet, make_tournament_sheet


def _make_subject_img(path: Path, size: tuple[int, int] = (800, 800), *, transparent: bool = False, subject_box: tuple[int, int, int, int] | None = None) -> Path:
    mode = "RGBA" if transparent else "RGB"
    bg = (0, 0, 0, 0) if transparent else (255, 255, 255)
    fg = (40, 45, 50, 255) if transparent else (40, 45, 50)
    im = Image.new(mode, size, bg)
    draw = ImageDraw.Draw(im)
    box = subject_box or (size[0] // 5, size[1] // 5, 4 * size[0] // 5, 4 * size[1] // 5)
    draw.rectangle(box, fill=fg)
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, format="PNG")
    return path


def test_l1_image_alpha_white_bg_fill_ratio_and_real_prep(tmp_path: Path) -> None:
    # 1. Transparent check passes on real RGBA cutout, fails on opaque RGB
    rgba = _make_subject_img(tmp_path / "cutout.png", transparent=True)
    opaque = _make_subject_img(tmp_path / "opaque.png", transparent=False)
    assert qa_image_l1(rgba, transparent=True)["passed"] is True
    assert qa_image_l1(opaque, transparent=True)["passed"] is False

    # 2. White-bg subject fill ratio measured accurately (~36% for 0.6x0.6 box)
    rep = qa_image_l1(opaque, white_bg=True)
    assert rep["passed"] is True
    assert 0.30 <= rep["metrics"]["subject_fill_ratio"] <= 0.45

    # Tiny dot subject triggers warning
    tiny = _make_subject_img(tmp_path / "tiny.png", subject_box=(380, 380, 420, 420))
    rep_tiny = qa_image_l1(tiny, white_bg=True)
    assert any("subject_too_small" in w for w in rep_tiny["warnings"])

    # 3. real-prep safe crop + WebP pack
    out_webp = tmp_path / "cropped.webp"
    prepped = prep_real_image(opaque, out_webp, crop="10%,0,10%,0", preset="webp-250kb")
    assert Path(prepped["output_path"]).exists()
    assert prepped["packed"]["within_limit"] is True


def test_l1_video_block_max_motion_and_zero_false_positive_on_static_bench() -> None:
    # Simulate fixed tripod industrial bench: 85% static textured wood + 15% localized hand/brake action
    f1 = Image.new("L", (320, 180), 110)
    draw1 = ImageDraw.Draw(f1)
    # Add static wood grain lines in corners
    for y in range(0, 180, 4):
        draw1.line([(0, y), (320, y)], fill=140 if y % 8 == 0 else 90)
    f2 = f1.copy()
    draw2 = ImageDraw.Draw(f2)
    # Localized hand/pedal move in small center region (only ~8% of frame!)
    draw2.rectangle([(130, 75), (185, 115)], fill=235)

    bm = _block_max_motion(f1, f2, grid=8)
    assert bm >= 15.0  # Clearly detected as living localized motion!

    # Static textured bench frames MUST NOT trigger false-positive corner badge!
    flags = _detect_corner_text_badge([f1, f2, f1, f2])
    assert flags == []


def test_l3_blind_critic_enforces_cross_model_and_strict_schema(tmp_path: Path) -> None:
    models = pick_reviewer_models(["gemini-3-pro", "group/deepseek-v4.1-flash", "auto/claude-sonnet"], author_model="ai-studio/gemini-nano-banana-3")
    assert "gemini-3-pro" not in models
    assert models[0] == "group/deepseek-v4.1-flash"

    # Empty scores dict MUST fail strict validation (eliminating v0.4 empty-shell reviews!)
    with pytest.raises(ValueError, match="empty or missing"):
        validate_critic_verdict({"total_score": 90, "verdict": "APPROVE", "scores": {}}, rubric_id="product-photo")

    sheet = _make_subject_img(tmp_path / "sheet.png")
    cfg = ForgeConfig(home_dir=tmp_path / "home", raw={"critic": {"models": ["group/deepseek-v4.1-flash"]}}, secrets={})
    ledger = GlobalLedger(cfg.home_dir)

    good_json = json.dumps({
        "total_score": 91,
        "verdict": "APPROVE",
        "scores": {
            "geometry_fidelity": 28, "brand_clean_no_garble": 24,
            "material_lighting_realism": 18, "composition_restraint": 13, "origin_authenticity": 8,
        },
        "root_cause": "NONE",
        "blocking_issues": [],
        "prompt_patch": "",
        "recommended_action": "approve",
    })
    verdict = run_blind_critic(
        cfg, ledger, visual_sheet=sheet, rubric_id="product-photo",
        author_model="ai-studio/gemini-nano-banana-3",
        critic_fn=lambda m, p, imgs: good_json,
    )
    assert verdict["verdict"] == "APPROVE"
    assert verdict["total_score"] == 91
    assert verdict["reviewer_model"] == "group/deepseek-v4.1-flash"


def test_root_cause_recovery_ladder_switches_family_and_stops_on_physics_boundary() -> None:
    # 1. MODEL_WEAKNESS -> switches away from current model family
    r1 = plan_recovery(
        prompt="Show 10-hole butterfly latch",
        verdict={"verdict": "REJECT", "total_score": 68, "root_cause": "MODEL_WEAKNESS", "blocking_issues": ["only 8 holes"], "prompt_patch": "exact 10 rivet holes"},
        author_family="gemini", loop_idx=1, max_auto_fix=2,
    )
    assert r1.should_retry is True
    assert r1.strategy == "switch_model_family"
    assert "gemini" in r1.exclude_families
    assert "exact 10 rivet holes" in r1.next_prompt

    # 2. AI_PHYSICS_BOUNDARY -> immediate stop-loss + real shoot card!
    r2 = plan_recovery(
        prompt="Show millimeter ruler sliding across castor plate",
        verdict={"verdict": "REJECT", "total_score": 52, "root_cause": "AI_PHYSICS_BOUNDARY", "blocking_issues": ["ruler markings wobble"]},
        author_family="grok", loop_idx=1, max_auto_fix=2,
    )
    assert r2.should_retry is False
    assert r2.strategy == "escalate_real_or_cad"
    assert r2.escalation_card is not None
    assert len(r2.escalation_card["real_shoot_card"]) >= 2


def test_sheets_tournament_compose_and_render_html_dry_run(tmp_path: Path) -> None:
    a = _make_subject_img(tmp_path / "a.png")
    b = _make_subject_img(tmp_path / "b.png")
    diff = make_diff_sheet(a, b, tmp_path / "diff.png", tile=200)
    assert Path(diff["diff_sheet_path"]).exists()

    t_sheet = make_tournament_sheet([("CAND_A", a), ("CAND_B", b)], tmp_path / "pk.png", ref_path=a, tile=200)
    assert Path(t_sheet["sheet_path"]).exists()

    cfg = ForgeConfig(home_dir=tmp_path / "home", raw={}, secrets={})
    pick = run_tournament_pick(
        cfg, tournament_sheet=Path(t_sheet["sheet_path"]), candidate_labels=["CAND_A", "CAND_B"],
        critic_fn=lambda m, p, imgs: json.dumps({"winner": "CAND_B", "ranking": ["CAND_B", "CAND_A"], "reason": "sharper"}),
    )
    assert pick["winner"] == "CAND_B"

    batch_board = make_batch_review_sheet([{"shot_id": "hero", "preview_path": str(a), "l3_score": 92, "status": "approved"}], tmp_path / "batch.png")
    assert Path(batch_board["sheet_path"]).exists()

    cmp = compose_video(inputs=[a, b], out_path=tmp_path / "out.mp4", ratio="16:9", crossfade=0.3, dry_run=True)
    assert cmp["dry_run"] is True
    assert cmp["resolution"] == "1920x1080"

    r_html = render_html_to_png(html_source="<html><body>Hi</body></html>", out_path=tmp_path / "h.png", size="3:4", transparent=True, dry_run=True)
    assert (r_html["width"], r_html["height"]) == (1080, 1440)

    packed = pack_image(a, tmp_path / "p.webp", preset="ig-3x4")
    assert (packed["width"], packed["height"]) == (1080, 1440)


def test_v32_rapidocr_noise_filter_buyer_fit_rubric_and_real_prep_help(tmp_path: Path) -> None:
    # 1. RapidOCR low-confidence single-char workshop window noise must not block; multi-char/high-conf watermark must block
    blocking, low_conf = _classify_rapidocr_cjk([
        ([[0, 0], [10, 0], [10, 10], [0, 10]], "联", 0.58),
        ([[0, 0], [40, 0], [40, 12], [0, 12]], "源头工厂", 0.78),
        ([[0, 0], [12, 0], [12, 12], [0, 12]], "厂", 0.92),
        ([[0, 0], [30, 0], [30, 10], [0, 10]], "ABC-123", 0.99),
    ])
    assert blocking == ["源头工厂", "厂"]
    assert len(low_conf) == 1 and low_conf[0]["text"] == "联"

    # 2. real-prep --help must format cleanly without argparse % crash
    parser = build_parser()
    sub_actions = [a for a in parser._actions if getattr(a, "choices", None) and "real-prep" in a.choices]
    assert sub_actions
    rp_help = sub_actions[0].choices["real-prep"].format_help()
    assert "px or %" in rp_help

    # 3. buyer-visual-fit + workshop-real + catalog-white-bg rubrics and buyer fit sheet
    for rname in ("catalog-white-bg", "workshop-real", "buyer-visual-fit"):
        assert rname in RUBRICS
    buyer = _make_subject_img(tmp_path / "buyer.png")
    cand = _make_subject_img(tmp_path / "cand.png")
    fit = make_buyer_fit_sheet(buyer, cand, tmp_path / "fit.png", tile=200)
    assert Path(fit["fit_sheet_path"]).exists()

    cfg = ForgeConfig(home_dir=tmp_path / "home", raw={"critic": {"models": ["group/deepseek-v4.1-flash"]}}, secrets={})
    reject_json = json.dumps({
        "total_score": 42,
        "verdict": "REJECT",
        "scores": {
            "visual_appearance_match": 6,
            "geometry_structure_fit": 14,
            "use_case_plausibility": 10,
            "cleanliness_and_b2b_trust": 12,
        },
        "root_cause": "WEAK_ANCHOR",
        "blocking_issues": ["White sparse brush visibly clashes with buyer black high-density helical roller"],
        "prompt_patch": "Source black high-density helical roller matching buyer machine",
        "recommended_action": "re_anchor",
    })
    verdict = run_blind_critic(
        cfg, None, visual_sheet=Path(fit["fit_sheet_path"]), rubric_id="buyer-visual-fit",
        critic_fn=lambda m, p, imgs: reject_json,
    )
    assert verdict["verdict"] == "REJECT"
    assert verdict["total_score"] == 42
    assert verdict["rubric"] == "buyer-visual-fit"

"""Unit tests for Phase 3: 5-axis traits, Style Kits, DAG shots.yaml, Flagship tournament, T0 handoff, resume, evolve, gc."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from media_forge_pkg.batch_runner import resume_batch, run_batch_spec
from media_forge_pkg.config import ForgeConfig
from media_forge_pkg.db import GlobalLedger, ProjectLedger
from media_forge_pkg.evolve import ecpa_report, hygiene_audit, recharge_advisor, run_gc
from media_forge_pkg.pipeline import ingest_external_asset, prep_t0_handoff, run_single_shot
from media_forge_pkg.providers.base import GuardrailError
from media_forge_pkg.styles import add_golden_ref, compile_prompt, load_style_kit
from media_forge_pkg.traits import resolve_traits


def _draw_img(path: Path, color: tuple[int, int, int] = (40, 80, 120)) -> Path:
    im = Image.new("RGB", (800, 800), (245, 247, 248))
    ImageDraw.Draw(im).rectangle([(180, 180), (620, 620)], fill=color)
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, format="PNG")
    return path


def _make_cfg(tmp_path: Path) -> ForgeConfig:
    repo = tmp_path / "repo"
    (repo / ".soho-state" / "media").mkdir(parents=True)
    channels = {
        "ch_gemini": {
            "protocol": "magpie_image", "model": "ai-studio/gemini-nano-banana-3", "source": "magpie",
            "tier": "T1_free_pool", "relay_id": "magpie-ai", "real_cost_cny": 0.0, "quality_score": 92,
            "status": "verified", "funded": True, "capabilities": {"max_res": 2048},
        },
        "ch_gpt": {
            "protocol": "openai_images", "base_url": "https://r.example", "api_key_env": "K",
            "model": "gpt-image-2.6", "tier": "T2_paid_relay", "relay_id": "relay-r",
            "real_cost_cny": 0.05, "quality_score": 94, "status": "verified", "funded": True,
            "capabilities": {"max_res": 4096, "supports_transparent": True},
        },
        "ch_vid": {
            "protocol": "openai_video", "base_url": "https://v.example", "api_key_env": "KV",
            "model": "seedance-2.5", "tier": "T3_specialist_video", "relay_id": "relay-v",
            "real_cost_cny": 1.20, "quality_score": 94, "status": "verified", "funded": True,
            "capabilities": {"max_res": 1080, "supports_i2v": True, "has_corner_badge": False},
        },
    }
    return ForgeConfig(
        home_dir=tmp_path / "home",
        raw={"schema_version": 2, "slots": {"img.hero": ["ch_gemini", "ch_gpt"], "img.batch": ["ch_gemini", "ch_gpt"], "vid.i2v": ["ch_vid"], "vid.cinema": ["ch_vid"]}},
        secrets={"K": "s1", "KV": "s2"},
        project_root=repo,
        project_raw={
            "project": "ft-test", "state_dir": ".soho-state/media", "default_style": "clean-white-catalog",
            "sink": {"type": "foreign_trade_manifest", "manifest_path": ".soho-state/media/media-manifest.json"},
        },
        channels_map=channels,
    )


def test_traits_style_kit_golden_cap_and_prompt_compile(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    tr = resolve_traits(kind="image", recipe="site.product_kit", style="raw-workshop", tier="flagship")
    assert tr.fidelity == "grounded_edit"
    assert tr.style == "raw-workshop"
    assert tr.default_slot("image") == "img.hero"

    for i in range(7):
        g = _draw_img(tmp_path / f"g{i}.png")
        res = add_golden_ref(cfg, style_id="pengbridge-daylight", image_path=g, project_scope=True)
    assert len(res["golden_refs"]) == 5  # Hard cap of 5 golden refs enforced!
    sk = load_style_kit(cfg, "pengbridge-daylight")
    assert sk is not None and len(sk.golden_refs) == 5
    compiled = compile_prompt("French pricking iron hero", traits=tr, style_kit=sk)
    assert "exact physical geometry" in compiled


def test_flagship_tournament_and_dag_shots_yaml_with_at_ref(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    gl = GlobalLedger(cfg.home_dir)
    pl = ProjectLedger(cfg.project_ledger_path)
    raw_ref = _draw_img(cfg.state_dir / "raw" / "1688.png", color=(20, 20, 20))

    spec_path = tmp_path / "shots.yaml"
    spec_path.write_text(yaml.safe_dump({
        "batch": "s09-test",
        "track_id": "S09-V2-01",
        "budget_cny": 10.0,
        "concurrency": 2,
        "shots": [
            {"id": "hero", "kind": "image", "tier": "flagship", "explore": 2, "refs": [str(raw_ref)], "prompt": "Hero pricking iron", "out": "deliverables/hero.webp"},
            {"id": "detail", "kind": "image", "depends_on": ["hero"], "refs": ["@hero"], "prompt": "Macro tines", "out": "deliverables/detail.webp"},
        ],
    }), encoding="utf-8")

    called: list[str] = []

    def fake_runner(spec, req):
        called.append(f"{spec.name}:{len(req.ref_images)}")
        _draw_img(req.out_path, color=(60, 90, 120) if spec.name == "ch_gpt" else (100, 60, 40))
        return {"output_path": str(req.out_path)}

    def fake_critic(model, prompt, imgs):
        if "Compare the candidates" in prompt:
            return json.dumps({"winner": "CAND_B(ch_gpt)", "ranking": ["CAND_B(ch_gpt)", "CAND_A(ch_gemini)"], "reason": "sharper"})
        return json.dumps({
            "total_score": 92, "verdict": "APPROVE",
            "scores": {"geometry_fidelity": 28, "brand_clean_no_garble": 24, "material_lighting_realism": 18, "composition_restraint": 13, "origin_authenticity": 9},
            "root_cause": "NONE", "blocking_issues": [], "prompt_patch": "", "recommended_action": "approve",
        })

    out = run_batch_spec(cfg, gl, pl, spec_path, auto_fix=1, runner_fn=fake_runner, critic_fn=fake_critic)
    assert out["status"] == "completed"
    assert Path(out["review_sheet_path"]).exists()
    assert Path(out["results"]["hero"]["output_path"]).exists()
    assert Path(out["results"]["detail"]["output_path"]).exists()
    # Foreign-trade sink auto-synced both assets without unassigned orphans!
    mf = json.loads((cfg.project_root / ".soho-state/media/media-manifest.json").read_text(encoding="utf-8"))
    assert len(mf["assets"]) == 2
    assert all(a["track_id"] == "S09-V2-01" for a in mf["assets"])


def test_t0_handoff_ingest_resume_evolve_and_gc(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    gl = GlobalLedger(cfg.home_dir)
    pl = ProjectLedger(cfg.project_ledger_path)

    # 1. T0 prep & ingest
    handoff = prep_t0_handoff(cfg, prompt="Watch bench hero", style="clean-white-catalog")
    assert handoff["mode"] == "t0_handoff"
    t0_img = _draw_img(tmp_path / "antigravity_gen.png")
    ing = ingest_external_asset(cfg, gl, pl, src_file=t0_img, source_label="antigravity-sub", track_id="S09-WATCHBENCH", pack_preset="webp-250kb")
    assert Path(ing["output_path"]).exists()
    assert ing["asset"]["track_id"] == "S09-WATCHBENCH"

    # 2. Resume pulls pending async video job without re-submitting!
    vid_rel = ".soho-state/media/runs/test/clip.mp4"
    pl.upsert_job({"job_id": "vj1", "batch_id": "b_async", "shot_id": "v1", "kind": "video", "provider": "ch_vid", "remote_task_id": "rem_99", "status": "submitted", "output_rel_path": vid_rel})
    def fake_poll(sp, tid, op):
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_bytes(b"mp4data")
        return {"status": "completed", "output_path": str(op)}
    resumed = resume_batch(cfg, gl, pl, batch_id="b_async", poll_fn_override=fake_poll)
    assert resumed["pulled_async_jobs"][0]["status"] == "completed"

    # 3. Evolve ECPA, Recharge Advisor, Hygiene & GC
    assert "channels" in ecpa_report(cfg, gl)
    adv = recharge_advisor(cfg, gl)
    assert adv["top_pick"]["relay_id"] == "relay-v"  # Covers 1080p clean video!
    hyg = hygiene_audit(cfg, gl, pl)
    assert hyg["pending_async_jobs"] == 0
    stale = cfg.home_dir / "probe_cache" / "old.tmp"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"x")
    gc_res = run_gc(cfg, max_age_days=14)
    assert gc_res["removed_count"] >= 1

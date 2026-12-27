"""Unit tests for Safety x Cost x Quality channel governance v2.1."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from media_forge_pkg.config import ForgeConfig, load_config
from media_forge_pkg.dashboard import generate_dashboard
from media_forge_pkg.db import GlobalLedger, ProjectLedger
from media_forge_pkg.providers.base import GenerationRequest, GuardrailError
from media_forge_pkg.providers.errors import ProviderError
from media_forge_pkg.providers.governance import (
    check_post_run_drift,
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
from media_forge_pkg.providers.router import execute_generation, select_candidates


def test_default_deny_quarantine_for_opendesign_and_unconfirmed_magpie_channels(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg0 = load_config(home_dir=home, include_home=False)
    img_help = "--model <ai-studio/gemini-nano-banana-3|easytokens-image/gpt-image-2.6-sunburst|modelscope/Qwen/Qwen-Image-Edit>"
    vid_help = "--model <opendesign/magi-2|workbuddy-ai/kling-video-v3>"
    sync_magpie_channels(cfg0, image_help_text=img_help, video_help_text=vid_help, save=True)

    cfg = load_config(home_dir=home, include_home=True)
    gl = GlobalLedger(home)

    # opendesign/magi-2 MUST be quarantined, unconfirmed, ¥0.35/s (¥1.75 for 5s), and native_audio=True!
    magi = cfg.get_channel("magpie_vid_opendesign_magi_2")
    assert magi.status == "quarantine"
    assert magi.pricing_trust == "unconfirmed"
    assert magi.is_free is False
    assert abs(magi.estimated_cost_cny(seconds=5) - 1.75) < 1e-4
    assert magi.cap("supports_native_audio") is True

    # Production routing MUST skip quarantined opendesign/magi-2 and unconfirmed easytokens!
    vid_elig, vid_skip = select_candidates(cfg, gl, slot_or_channel="vid.cinema", kind="video", min_res=1080, no_badge=True)
    assert all(c.name != "magpie_vid_opendesign_magi_2" for c in vid_elig)
    assert any(s["provider"] == "magpie_vid_opendesign_magi_2" and "quarantine" in s["skipped"] for s in vid_skip)

    img_elig, img_skip = select_candidates(cfg, gl, slot_or_channel="img.hero", kind="image")
    names = {c.name for c in img_elig}
    assert "magpie_img_ai_studio_gemini_nano_banana_3" in names
    assert "magpie_img_modelscope_qwen_qwen_image_edit" in names
    assert "magpie_img_easytokens_image_gpt_image_2_6_sunburst" not in names


def test_relay_kill_switch_and_sandbox_daily_cap_fuse(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg = ForgeConfig(
        home_dir=home,
        raw={"schema_version": 2, "slots": {"img.hero": ["r_new_img", "r_backup_img"]}},
        secrets={"K1": "s1", "K2": "s2"},
        channels_map={
            "r_new_img": {
                "protocol": "openai_images", "base_url": "https://new.example", "api_key_env": "K1",
                "model": "gpt-image-2.6", "tier": "T2_paid_relay", "relay_id": "new-relay",
                "real_cost_cny": 0.50, "quality_score": 95, "status": "verified", "pricing_trust": "confirmed_paid", "funded": True,
            },
            "r_backup_img": {
                "protocol": "openai_images", "base_url": "https://bak.example", "api_key_env": "K2",
                "model": "gpt-image-2.6", "tier": "T2_paid_relay", "relay_id": "bak-relay",
                "real_cost_cny": 0.60, "quality_score": 90, "status": "verified", "pricing_trust": "confirmed_paid", "funded": True,
            },
        },
    )
    gl = GlobalLedger(home)

    # 1. Per-relay daily cap ¥0.80 blocks second ¥0.50 call on new-relay (even though global daily cap is ¥30!)
    gl.upsert_relay_state("new-relay", status="active", daily_cap_cny=0.80)
    gl.record_usage(channel_id="r_new_img", relay_id="new-relay", kind="image", status="ok", est_cost_cny=0.50)
    req = GenerationRequest(kind="image", prompt="test", out_path=tmp_path / "o.png")
    with pytest.raises(GuardrailError, match="Per-relay daily cap tripped"):
        execute_generation(cfg, gl, slot_or_channel="r_new_img", req=req)

    # 2. One-command relay kill-switch immediately excludes all channels on new-relay!
    relay_set_status(cfg, gl, relay_id="new-relay", status="disabled", reason="owner kill switch")
    elig, skipped = select_candidates(cfg, gl, slot_or_channel="img.hero", kind="image")
    assert [c.name for c in elig] == ["r_backup_img"]
    assert any(s["provider"] == "r_new_img" and s["skipped"] == "relay:disabled" for s in skipped)


def test_relay_onboarding_dialect_auto_audit_and_promote(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg = load_config(home_dir=home, include_home=False)
    gl = GlobalLedger(home)

    added = relay_add(
        cfg, gl, relay_id="fresh-relay", base_url="https://fresh.example", api_key_env="FRESH_KEY",
        daily_cap_cny=3.0, models_fetcher=lambda u, k: ["gpt-4o", "grok-imagine-video-1.5", "vidu-q4"],
    )
    assert added["status"] == "sandbox"
    assert "grok-imagine-video-1.5" in added["media_model_candidates"]

    # Add quarantined channel to cfg and test dialect auto-detection during relay_audit
    cfg.channels_map["fresh_grok"] = {
        "protocol": "newapi_video", "base_url": "https://fresh.example", "api_key_env": "FRESH_KEY",
        "model": "grok-imagine-video-1.5", "tier": "T3_specialist_video", "relay_id": "fresh-relay",
        "real_cost_cny": 0.60, "status": "quarantine", "pricing_trust": "unconfirmed", "funded": True,
    }
    cfg.secrets["FRESH_KEY"] = "sk-fresh"
    bals = iter([100.0, 99.45])

    def fake_dialect_runner(spec, req):
        if spec.schema_profile.get("image_field") != "image_urls":
            raise ProviderError("HTTP 400: image is not supported", http_status=400)
        req.out_path.write_bytes(b"mp4")
        return {"status": "completed", "output_path": str(req.out_path)}

    aud = relay_audit(cfg, gl, channel_id="fresh_grok", cap="i2v", max_budget_cny=1.0, live_runner_fn=fake_dialect_runner, balance_fn=lambda: next(bals))
    assert aud["ok"] is True
    assert aud["detected_schema_profile"] == {"image_field": "image_urls", "image_is_list": True}
    assert abs(aud["measured_balance_delta_cny"] - 0.55) < 1e-4

    # Promote with confirmed price -> becomes active in production
    prom = relay_promote(cfg, gl, channel_id="fresh_grok", cost_cny=0.55, pricing_trust="confirmed_paid", daily_cap_cny=5.0)
    assert prom["promoted"] == "fresh_grok"
    assert gl.get_channel_state("fresh_grok")["status"] == "verified"
    assert gl.get_relay_state("fresh-relay")["status"] == "active"


def test_runtime_quality_drift_and_price_spike_guards_and_scorecard(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg = ForgeConfig(
        home_dir=home, raw={"schema_version": 2, "slots": {"vid.cinema": ["v1"]}}, secrets={"K": "s"},
        channels_map={
            "v1": {
                "protocol": "openai_video", "base_url": "https://v.example", "api_key_env": "K",
                "model": "vid-pro", "tier": "T3_specialist_video", "relay_id": "rv",
                "real_cost_cny": 1.00, "status": "verified", "pricing_trust": "confirmed_paid", "funded": True,
                "capabilities": {"max_res": 1080, "has_corner_badge": False},
            }
        },
    )
    gl = GlobalLedger(home)
    spec = cfg.get_channel("v1")
    gl.upsert_relay_state("rv", status="active", last_balance_cny=50.0)
    # 3 consecutive poor L3 runs (spent est ¥3.00, but real balance dropped ¥8.00 -> >1.5x price spike!)
    for _ in range(3):
        gl.record_usage(channel_id="v1", relay_id="rv", kind="video", status="ok", est_cost_cny=1.00, l1_passed=True, l3_score=55, accepted=False)

    alerts = check_post_run_drift(cfg, gl, spec=spec, measured_res=720, detected_badge=True, actual_balance_cny=42.0)
    assert any("QUALITY_DRIFT_RES_DOWNGRADE" in a for a in alerts)
    assert any("QUALITY_DRIFT_UNEXPECTED_BADGE" in a for a in alerts)
    assert any("QUALITY_DEGRADED" in a for a in alerts)
    assert any("PRICE_SPIKE_ALERT" in a for a in alerts)
    assert gl.get_channel_state("v1")["status"] == "degraded"
    assert gl.get_relay_state("rv")["status"] == "disabled"

    sc = governance_scorecard(cfg, gl)
    assert len(sc["quality_degraded"]) == 1


def test_agent_first_secret_auto_scaffold_protocol_fallback_and_pending_review(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg = load_config(home_dir=home, include_home=False)
    gl = GlobalLedger(home)

    # 1. Masked secret write + auto-scaffold of quarantined channels from /v1/models
    added = relay_add(
        cfg, gl, relay_id="novapix", base_url="https://novapix.example", api_key_env="NOVAPIX_KEY",
        api_key_value="sk-supersecret-12345678", daily_cap_cny=3.0,
        models_fetcher=lambda u, k: ["gpt-4o", "text-embedding-3-large", "gpt-image-2.6", "vidu-q4"],
    )
    assert added["secret_stored"]["masked"] == "sk-s***5678"
    assert "sk-supersecret" not in str(added)
    scaff_ids = {s["channel_id"] for s in added["scaffolded_channels"]}
    assert "novapix_gpt_image_2_6" in scaff_ids
    assert "novapix_vidu_q4" in scaff_ids
    assert all(s["status"] == "quarantine" for s in added["scaffolded_channels"])

    # Reload from disk to verify persistence of secrets.json + channels.d/relays.yaml
    cfg2 = load_config(home_dir=home, include_home=True)
    assert cfg2.resolve_secret("NOVAPIX_KEY") == "sk-supersecret-12345678"

    # 2. Protocol auto-fallback during relay_audit (newapi_video fails 404 -> flips to openai_video & succeeds!)
    bals = iter([20.0, 19.20])

    def fake_proto_fallback(spec, req):
        if spec.protocol != "openai_video":
            raise ProviderError("HTTP 404: /v1/videos/generations not found", http_status=404)
        req.out_path.write_bytes(b"mp4-stub")
        return {"status": "completed", "output_path": str(req.out_path)}

    aud = relay_audit(cfg2, gl, channel_id="novapix_vidu_q4", cap="i2v", max_budget_cny=1.0, live_runner_fn=fake_proto_fallback, balance_fn=lambda: next(bals))
    assert aud["ok"] is True
    assert aud["detected_protocol"] == "openai_video"
    assert abs(aud["measured_balance_delta_cny"] - 0.80) < 1e-4
    assert "渠道准入审核卡" in aud["review_markdown"]
    assert "mf relay promote novapix_vidu_q4" in aud["decision_commands"]["approve_active"]

    # 3. Custom http_async_template channel via zero-YAML CLI + dry-run audit
    custom = relay_add_channel(
        cfg2, gl, relay_id="novapix", channel_id="novapix_custom_vid", model="kling-custom",
        protocol="http_async_template",
        template={"submit": {"url": "{{base_url}}/jobs", "json": {"prompt": "{{prompt}}"}}},
    )
    assert custom["status"] == "quarantine"
    dry = relay_audit(cfg2, gl, channel_id="novapix_custom_vid", dry_run=True)
    assert dry["ok"] is True and dry["template_preview"]["dry_run"] is True

    # 4. Boss pending review queue shows novapix_vidu_q4 as audited=True
    pend = relay_pending(cfg2, gl)
    assert pend["pending_relays_count"] == 1
    assert any(it["channel_id"] == "novapix_vidu_q4" and it["audited"] is True for it in pend["by_relay"]["novapix"])
    assert "novapix_vidu_q4" in pend["boss_review_markdown"]

    # 5. Standalone set-secret preserves unrelated secrets
    s2 = relay_set_secret(cfg2, env_name="OTHER_KEY", value="sk-other-9999")
    assert s2["masked"] == "sk-o***9999"
    cfg3 = load_config(home_dir=home, include_home=True)
    assert cfg3.resolve_secret("NOVAPIX_KEY") == "sk-supersecret-12345678"
    assert cfg3.resolve_secret("OTHER_KEY") == "sk-other-9999"


def test_zero_daemon_static_html_dashboard_renders_offline_snapshot(tmp_path: Path) -> None:
    home = tmp_path / "home"
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".media-forge.yaml").write_text("project: test-proj\nstate_dir: .mf-state\n", encoding="utf-8")
    cfg = load_config(home_dir=home, project_dir=proj, include_home=False)
    gl = GlobalLedger(home)
    pl = ProjectLedger(cfg.project_ledger_path)

    sample = cfg.state_dir / "sample_hero.png"
    sample.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (640, 360), (200, 210, 220)).save(sample, format="PNG")
    pl.upsert_asset({"rel_path": str(sample), "media_type": "image", "origin_type": "ai_derived", "l1_passed": True, "l3_score": 91})

    relay_add(
        cfg, gl, relay_id="novapix", base_url="https://novapix.example", api_key_env="K",
        api_key_value="sk-1234567890", models_fetcher=lambda u, k: ["vidu-q4"],
    )
    res = generate_dashboard(cfg, gl, pl, open_browser=False)
    out = Path(res["dashboard_path"])
    assert out.is_file()
    html_text = out.read_text(encoding="utf-8")
    assert "Media Forge" in html_text
    assert "novapix_vidu_q4" in html_text
    assert "sample_hero.png" in html_text
    assert "https://cdn." not in html_text
    assert res["summary"]["quarantined_channels"] == 1
    assert res["summary"]["gallery_items"] >= 1

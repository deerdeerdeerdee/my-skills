"""Unit tests for 6-class error taxonomy, linked circuit breaker, 4-tier RMB budget fuse, and ECPA routing."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from media_forge_pkg.config import ForgeConfig
from media_forge_pkg.db import GlobalLedger
from media_forge_pkg.providers.base import GenerationRequest, GuardrailError
from media_forge_pkg.providers.errors import (
    AUTH_OR_GROUP,
    BALANCE_EXHAUSTED,
    CONTENT_POLICY,
    ProviderError,
    RATE_LIMIT,
    SCHEMA_MISMATCH,
    TRANSIENT,
    classify_error,
)
from media_forge_pkg.providers.router import compute_health_alerts, execute_generation, select_candidates


def _sample_cfg(home: Path) -> ForgeConfig:
    channels = {
        "free_img": {
            "protocol": "magpie_image", "model": "ai-studio/gemini-nano-banana-3", "source": "magpie",
            "tier": "T1_free_pool", "relay_id": "magpie-ai", "real_cost_cny": 0.0, "quality_score": 90,
            "status": "verified", "funded": True, "capabilities": {"max_res": 2048, "supports_transparent": False},
        },
        "relay_a_img1": {
            "protocol": "openai_images", "base_url": "https://a.example", "api_key_env": "KEY_A",
            "model": "gpt-image-2.6", "tier": "T2_paid_relay", "relay_id": "relay-a",
            "real_cost_cny": 0.10, "quality_score": 93, "status": "verified", "funded": True,
            "capabilities": {"max_res": 4096, "supports_transparent": True},
        },
        "relay_a_img2": {
            "protocol": "openai_images", "base_url": "https://a.example", "api_key_env": "KEY_A",
            "model": "gpt-image-2.6-4k", "tier": "T2_paid_relay", "relay_id": "relay-a",
            "real_cost_cny": 0.20, "quality_score": 95, "status": "verified", "funded": True,
            "capabilities": {"max_res": 4096, "supports_transparent": True},
        },
        "relay_b_img": {
            "protocol": "openai_images", "base_url": "https://b.example", "api_key_env": "KEY_B",
            "model": "gpt-image-2.6", "tier": "T2_paid_relay", "relay_id": "relay-b",
            "real_cost_cny": 0.12, "quality_score": 92, "status": "verified", "funded": True,
            "capabilities": {"max_res": 4096, "supports_transparent": True},
        },
        "vid_schema_bad": {
            "protocol": "newapi_video", "base_url": "https://a.example", "api_key_env": "KEY_VA",
            "model": "grok-1.5", "tier": "T3_specialist_video", "relay_id": "relay-va",
            "real_cost_cny": 0.45, "quality_score": 90, "status": "verified", "funded": True,
            "capabilities": {"max_res": 1080, "supports_i2v": True, "has_corner_badge": False},
        },
        "vid_good": {
            "protocol": "openai_video", "base_url": "https://b.example", "api_key_env": "KEY_VB",
            "model": "seedance-2.5", "tier": "T3_specialist_video", "relay_id": "relay-vb",
            "real_cost_cny": 1.20, "quality_score": 94, "status": "verified", "funded": True,
            "capabilities": {"max_res": 1080, "supports_i2v": True, "has_corner_badge": False},
        },
    }
    raw = {
        "schema_version": 2,
        "budgets_cny": {"per_image": 0.80, "per_video": 5.00, "per_batch": 15.00, "daily_hard": 30.00, "monthly_soft": 150.00},
        "slots": {
            "img.hero": ["free_img", "relay_a_img1", "relay_a_img2", "relay_b_img"],
            "vid.i2v": ["vid_schema_bad", "vid_good"],
            "vid.cinema": ["vid_schema_bad", "vid_good"],
        },
    }
    return ForgeConfig(
        home_dir=home, raw=raw, secrets={"KEY_A": "sk-a", "KEY_B": "sk-b", "KEY_VA": "sk-va", "KEY_VB": "sk-vb"},
        channels_map=channels,
    )


def test_six_class_error_classifier() -> None:
    assert classify_error("HTTP 400: image is not supported; use reference_image_urls").error_class == SCHEMA_MISMATCH
    assert classify_error("HTTP 403: INSUFFICIENT_BALANCE").error_class == BALANCE_EXHAUSTED
    assert classify_error("429 Too Many Requests: Credits exhausted").error_class == BALANCE_EXHAUSTED
    assert classify_error("HTTP 401: GROUP_DELETED").error_class == AUTH_OR_GROUP
    assert classify_error("Request rejected by content_policy safety moderation").error_class == CONTENT_POLICY
    assert classify_error("HTTP 429: rate limit exceeded").error_class == RATE_LIMIT
    assert classify_error("HTTP 503: upstream gateway timeout").error_class == TRANSIENT


def test_linked_balance_depletion_prunes_same_key_siblings(tmp_path: Path) -> None:
    cfg = _sample_cfg(tmp_path / "home")
    ledger = GlobalLedger(cfg.home_dir)
    tried: list[str] = []

    def fake_runner(spec, req):
        tried.append(spec.name)
        if spec.effective_relay_id == "relay-a":
            raise ProviderError("HTTP 403: INSUFFICIENT_BALANCE", http_status=403)
        req.out_path.write_bytes(b"png")
        return {"output_path": str(req.out_path)}

    req = GenerationRequest(kind="image", prompt="test", out_path=tmp_path / "o.png", transparent=True)
    res = execute_generation(cfg, ledger, slot_or_channel="img.hero", req=req, runner_fn=fake_runner)
    assert res["provider"] == "relay_b_img"
    # relay_a_img2 shares KEY_A with relay_a_img1, so it MUST NOT be tried!
    assert tried == ["relay_a_img2", "relay_b_img"] or tried == ["relay_a_img1", "relay_b_img"]
    assert ledger.get_channel_state("relay_a_img1")["status"] == "depleted"
    assert ledger.get_channel_state("relay_a_img2")["status"] == "depleted"


def test_schema_mismatch_marks_only_capability_not_whole_channel(tmp_path: Path) -> None:
    cfg = _sample_cfg(tmp_path / "home")
    ledger = GlobalLedger(cfg.home_dir)
    ref = tmp_path / "ref.png"
    ref.write_bytes(b"img")

    def fake_runner(spec, req):
        if spec.name == "vid_schema_bad":
            raise ProviderError("HTTP 400: image is not supported; use reference_image_urls", http_status=400)
        req.out_path.write_bytes(b"mp4")
        return {"status": "completed", "output_path": str(req.out_path)}

    req = GenerationRequest(kind="video", prompt="pan", out_path=tmp_path / "v.mp4", first_frame=ref)
    res = execute_generation(cfg, ledger, slot_or_channel="vid.i2v", req=req, runner_fn=fake_runner)
    assert res["provider"] == "vid_good"
    st = ledger.get_channel_state("vid_schema_bad")
    assert st["cap_matrix"]["i2v"] == "schema_error"
    # Next I2V call automatically skips vid_schema_bad!
    elig, skipped = select_candidates(cfg, ledger, slot_or_channel="vid.i2v", kind="video", require_i2v=True)
    assert [c.name for c in elig] == ["vid_good"]
    assert any("i2v=schema_error" in s["skipped"] for s in skipped)


def test_content_policy_does_not_cool_channel(tmp_path: Path) -> None:
    cfg = _sample_cfg(tmp_path / "home")
    ledger = GlobalLedger(cfg.home_dir)

    def fake_runner(spec, req):
        raise ProviderError("Blocked by safety content_policy")

    req = GenerationRequest(kind="image", prompt="bad", out_path=tmp_path / "o.png")
    with pytest.raises(RuntimeError, match="CONTENT_POLICY"):
        execute_generation(cfg, ledger, slot_or_channel="img.hero", req=req, runner_fn=fake_runner)
    assert ledger.is_cooling("free_img") is None


def test_budget_fuse_uses_actual_top_candidate_not_min_free(tmp_path: Path) -> None:
    cfg = _sample_cfg(tmp_path / "home")
    ledger = GlobalLedger(cfg.home_dir)
    # Cool free_img -> actual Top-1 candidate becomes paid relay_a_img2 (¥0.20)
    ledger.mark_cooldown("free_img", relay_id="magpie-ai", minutes=30, reason="429")
    req = GenerationRequest(kind="image", prompt="test", out_path=tmp_path / "o.png", dry_run=False)
    # With shot_spent=¥0.70 and cap=¥0.80, actual ¥0.20 MUST trip GuardrailError (v0.4 min() bug would have passed!)
    with pytest.raises(GuardrailError, match="Per-image budget fuse tripped"):
        execute_generation(cfg, ledger, slot_or_channel="img.hero", req=req, shot_spent_cny=0.70)


def test_ecpa_ranking_prefers_lower_effective_cost_channel(tmp_path: Path) -> None:
    cfg = _sample_cfg(tmp_path / "home")
    ledger = GlobalLedger(cfg.home_dir)
    # relay_a_img1: cheap ¥0.10 nominal, but 4 runs only 1 approved -> ECPA ¥0.40
    for ok in (False, False, False, True):
        ledger.record_usage(channel_id="relay_a_img1", relay_id="relay-a", kind="image", status="ok", est_cost_cny=0.10, l1_passed=ok, accepted=ok)
    # relay_b_img: ¥0.12 nominal, 3/3 approved -> ECPA ¥0.12
    for _ in range(3):
        ledger.record_usage(channel_id="relay_b_img", relay_id="relay-b", kind="image", status="ok", est_cost_cny=0.12, l1_passed=True, accepted=True)

    elig, _ = select_candidates(cfg, ledger, slot_or_channel="img.hero", kind="image", transparent=True, exclude_channels={"relay_a_img2"})
    # Quality-first img.hero without l3 scores uses quality_score; test cost-first slot img.batch
    cfg.raw["slots"]["img.batch"] = ["relay_a_img1", "relay_b_img"]
    elig_batch, _ = select_candidates(cfg, ledger, slot_or_channel="img.batch", kind="image", transparent=True)
    assert elig_batch[0].name == "relay_b_img"


def test_health_alerts_detect_spof_and_empty(tmp_path: Path) -> None:
    cfg = _sample_cfg(tmp_path / "home")
    ledger = GlobalLedger(cfg.home_dir)
    ledger.mark_cooldown("vid_schema_bad", relay_id="relay-va", minutes=60, reason="broken", status="broken")
    alerts = compute_health_alerts(cfg, ledger, slot="vid.cinema")
    assert any("SLOT_SPOF:vid.cinema" in a for a in alerts)

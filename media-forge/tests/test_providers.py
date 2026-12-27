"""Unit tests for Magpie sync, schema_profile video dialect mapping, async --wait, http_template, and contract probe."""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from media_forge_pkg.config import ForgeConfig, load_config
from media_forge_pkg.db import GlobalLedger
from media_forge_pkg.providers.base import ChannelSpec, GenerationRequest
from media_forge_pkg.providers.http_template import submit_http_template
from media_forge_pkg.providers.magpie import normalize_magpie_video_size, sync_magpie_channels
from media_forge_pkg.providers.probe import probe_channel
from media_forge_pkg.providers.router import execute_generation
from media_forge_pkg.providers.video_async import submit_newapi_video, wait_for_video


def test_magpie_sync_discovers_new_models_and_writes_channels_d(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg = load_config(home_dir=home, include_home=False)
    img_help = "--model <ai-studio/gemini-nano-banana-3|modelscope/Qwen/Qwen-Image-Edit|workbuddy-ai/hy-image-3.5>"
    vid_help = "--model <opendesign/magi-2|workbuddy-ai/kling-video-v3>"
    res = sync_magpie_channels(cfg, image_help_text=img_help, video_help_text=vid_help, save=True)
    assert res["image_models_found"] == 3
    assert res["video_models_found"] == 2
    assert "opendesign/magi-2" in res["new_discoveries"]
    assert (home / "channels.d" / "magpie-sync.yaml").is_file()

    reloaded = load_config(home_dir=home, include_home=True)
    models = {c.model for c in reloaded.all_channels()}
    assert "opendesign/magi-2" in models
    assert "modelscope/Qwen/Qwen-Image-Edit" in models


def test_newapi_schema_profile_maps_reference_image_urls(tmp_path: Path) -> None:
    ref = tmp_path / "first.png"
    Image.new("RGB", (64, 64), (200, 200, 200)).save(ref)
    spec = ChannelSpec(
        name="cx_grok", protocol="newapi_video", model="grok-imagine-video-1.5",
        base_url="https://relay.example", video_endpoint="/v1/videos/generations",
        schema_profile={"image_field": "reference_image_urls", "image_is_list": True},
    )
    req = GenerationRequest(kind="video", prompt="press brake", out_path=tmp_path / "v.mp4", first_frame=ref, size="16:9", dry_run=True)
    res = submit_newapi_video(spec, req)
    assert res["dry_run"] is True
    assert "reference_image_urls" in res["payload"]
    assert "image" not in res["payload"]
    assert normalize_magpie_video_size("16:9") == "1920x1080"


def test_http_async_template_dry_run_renders_variables(tmp_path: Path) -> None:
    ref = tmp_path / "ref.png"
    ref.write_bytes(b"png")
    spec = ChannelSpec(
        name="custom_kling", protocol="http_async_template", model="kling-v2",
        template={
            "submit": {
                "method": "POST",
                "url": "https://api.example.com/v1/videos",
                "body": {"model_name": "{{model}}", "prompt": "{{prompt}}", "image": "{{image_b64}}", "duration": "{{seconds}}"},
                "task_id_path": "data.task_id",
            }
        },
    )
    req = GenerationRequest(kind="video", prompt="macro zoom", out_path=tmp_path / "v.mp4", first_frame=ref, seconds=6, dry_run=True)
    res = submit_http_template(spec, req)
    assert res["endpoint"] == "https://api.example.com/v1/videos"
    assert res["payload"]["model_name"] == "kling-v2"
    assert res["payload"]["duration"] == 6
    assert str(res["payload"]["image"]).startswith("<b64:")


def test_async_video_wait_loop_and_router_auto_wait(tmp_path: Path) -> None:
    calls = {"n": 0}
    out_vid = tmp_path / "out.mp4"

    def fake_poll() -> dict:
        calls["n"] += 1
        if calls["n"] < 2:
            return {"status": "processing"}
        out_vid.write_bytes(b"fake-mp4")
        return {"status": "completed", "output_path": str(out_vid), "size_bytes": 8}

    res = wait_for_video(fake_poll, timeout_sec=30, sleep_fn=lambda _: None)
    assert res["status"] == "completed"
    assert calls["n"] == 2

    # Also verify execute_generation triggers auto-wait when runner returns submitted
    home = tmp_path / "home"
    cfg = ForgeConfig(
        home_dir=home,
        raw={"schema_version": 2, "slots": {"vid.i2v": ["v1"]}},
        secrets={"K": "s"},
        channels_map={
            "v1": {
                "protocol": "openai_video", "base_url": "https://v.example", "api_key_env": "K",
                "model": "grok", "tier": "T3_specialist_video", "relay_id": "rv",
                "real_cost_cny": 0.5, "status": "verified", "funded": True,
            }
        },
    )
    ledger = GlobalLedger(home)
    out2 = tmp_path / "out2.mp4"
    req = GenerationRequest(kind="video", prompt="test", out_path=out2, wait=True)
    def _fake_poll_override(sp, tid, op):
        op.write_bytes(b"mp4")
        return {"status": "completed", "output_path": str(op)}

    from unittest.mock import patch

    with patch("media_forge_pkg.providers.video_async.time.sleep", return_value=None):
        res2 = execute_generation(
            cfg, ledger, slot_or_channel="vid.i2v", req=req,
            runner_fn=lambda sp, r: {"status": "submitted", "remote_task_id": "t_123", "output_path": str(out2)},
            poll_fn_override=_fake_poll_override,
        )
    assert res2["status"] == "completed"
    assert out2.exists()


def test_contract_live_probe_persists_capability_to_global_db(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg = ForgeConfig(
        home_dir=home, raw={"schema_version": 2, "slots": {"img.hero": ["c1"]}}, secrets={"K": "s"},
        channels_map={
            "c1": {
                "protocol": "openai_images", "base_url": "https://i.example", "api_key_env": "K",
                "model": "gpt-image-2.6", "tier": "T2_paid_relay", "relay_id": "ri",
                "real_cost_cny": 0.05, "status": "unverified", "funded": True,
            }
        },
    )
    ledger = GlobalLedger(home)

    def fake_live(spec, req):
        Image.new("RGBA", (1536, 1536), (0, 0, 0, 0)).save(req.out_path, format="PNG")
        return {"output_path": str(req.out_path)}

    rep = probe_channel(cfg, ledger, "c1", mode="live", cap="transparent", max_budget_cny=0.5, live_runner_fn=fake_live)
    assert rep["ok"] is True
    st = ledger.get_channel_state("c1")
    assert st["status"] == "verified"
    assert st["cap_matrix"]["transparent"] == "verified"
    assert st["cap_matrix"]["max_res"] == 1536

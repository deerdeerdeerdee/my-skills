"""Unit tests for media-forge (fully synthetic, zero live network or host-home reads)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))

from media_forge_pkg.adapters import (
    _normalize_magpie_video_size,
    execute_image_waterfall,
    execute_video_waterfall,
    probe_provider,
)
from media_forge_pkg.cards import render_card, render_card_html
from media_forge_pkg.composer import compose_video
from media_forge_pkg.config import CooldownStore, ForgeConfig, load_config, save_config
from media_forge_pkg.director import PlaybookStore, create_creative_brief, prepare_critic_packet, record_critic_verdict
from media_forge_pkg.manifest import GuardrailError, WorkspaceManifest
from media_forge_pkg.post_ops import pack_image
from media_forge_pkg.qa import make_diff_sheet, qa_image_l1, qa_video, scan_raw_media
from media_forge_pkg.tts import resolve_voice, synthesize_tts


def _make_sample_image(path: Path, size: tuple[int, int] = (800, 800), bg: tuple[int, int, int] = (255, 255, 255)) -> Path:
    im = Image.new("RGB", size, bg)
    for x in range(size[0] // 4, 3 * size[0] // 4):
        for y in range(size[1] // 4, 3 * size[1] // 4):
            im.putpixel((x, y), (30, 35, 40))
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, format="PNG")
    return path


class MediaForgeTests(unittest.TestCase):
    def test_waterfall_fallback_and_cooldown(self) -> None:
        with TemporaryDirectory() as td:
            home = Path(td) / "home"
            cfg = load_config(home_dir=home, include_home=False)
            out_img = Path(td) / "out.png"
            called: list[str] = []

            def fake_runner(spec):
                called.append(spec.name)
                if len(called) == 1:
                    raise RuntimeError("429 Too Many Requests")
                _make_sample_image(out_img)
                return {
                    "output_path": str(out_img),
                    "provider": spec.name,
                    "tier": spec.tier,
                    "model": spec.model,
                    "est_cost_usd": spec.estimated_cost(),
                }

            res = execute_image_waterfall(cfg, slot_or_provider="img.hero", prompt="test", out_path=out_img, runner_fn=fake_runner)
            self.assertEqual(len(called), 2)
            self.assertEqual(res["provider"], called[1])
            cd = CooldownStore(home)
            self.assertIsNotNone(cd.is_cooling(called[0]))

            called2: list[str] = []

            def fake_runner2(spec):
                called2.append(spec.name)
                return {"output_path": str(out_img), "provider": spec.name, "tier": spec.tier, "model": spec.model, "est_cost_usd": 0.0}

            res2 = execute_image_waterfall(cfg, slot_or_provider="img.hero", prompt="test2", out_path=out_img, runner_fn=fake_runner2)
            self.assertEqual(called2, [called[1]])
            self.assertEqual(res2["provider"], called[1])

    def test_video_waterfall_dry_run_and_hd_size_normalization(self) -> None:
        self.assertEqual(_normalize_magpie_video_size("16:9"), "1920x1080")
        self.assertEqual(_normalize_magpie_video_size("9:16"), "1080x1920")
        self.assertEqual(_normalize_magpie_video_size("1280x720"), "1280x720")
        with TemporaryDirectory() as td:
            home = Path(td) / "home"
            cfg = load_config(home_dir=home, include_home=False)
            out_vid = Path(td) / "out.mp4"
            res = execute_video_waterfall(cfg, slot_or_provider="vid.i2v", prompt="rotate product", out_path=out_vid, size="16:9", dry_run=True)
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["provider"], "magpie_workbuddy_kling3")
            self.assertIn("1920x1080", res["cmd"])

    def test_qa_l1_white_bg_and_diff_sheet(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            ref = _make_sample_image(root / "ref.png", bg=(255, 255, 255))
            cand = _make_sample_image(root / "cand.png", bg=(252, 252, 252))
            dark = _make_sample_image(root / "dark.png", bg=(10, 10, 10))
            blank = root / "blank.png"
            Image.new("RGB", (800, 800), (255, 255, 255)).save(blank)

            self.assertTrue(qa_image_l1(cand, white_bg=True, max_mb=1.5)["passed"])
            self.assertFalse(qa_image_l1(dark, white_bg=True)["passed"])
            self.assertFalse(qa_image_l1(blank)["passed"])

            diff = make_diff_sheet(ref, cand, root / "diff.png", tile=256)
            self.assertTrue(Path(diff["diff_sheet_path"]).exists())

    def test_pack_presets_and_manifest_guardrails(self) -> None:
        with TemporaryDirectory() as td:
            ws_dir = Path(td) / "ws"
            ws = WorkspaceManifest(ws_dir, profile="foreign-trade")
            ws.init_dirs()
            raw_img = _make_sample_image(ws_dir / "raw" / "item.png", size=(1800, 1800))
            scan = scan_raw_media(ws_dir)
            self.assertEqual(scan["image_count"], 1)

            packed = pack_image(raw_img, ws_dir / "deliverables" / "item.webp", preset="webp-1500kb")
            self.assertTrue(packed["within_limit"])
            self.assertLessEqual(packed["size_bytes"], 1_500_000)

            ig = pack_image(raw_img, ws_dir / "deliverables" / "ig.webp", preset="ig-3x4")
            self.assertEqual((ig["width"], ig["height"]), (1080, 1440))

            ws.record_job({"job_id": "j1", "shot_id": "s1", "est_cost_usd": 0.6})
            ws.record_job({"job_id": "j2", "shot_id": "s1", "est_cost_usd": 0.3})
            with self.assertRaises(GuardrailError):
                ws.check_guardrails(est_cost_usd=0.2, max_budget_usd=1.0)
            ws.record_job({"job_id": "j3", "shot_id": "s1", "est_cost_usd": 0.0})
            with self.assertRaises(GuardrailError):
                ws.check_guardrails(est_cost_usd=0.0, max_budget_usd=5.0, shot_id="s1", max_retries=3)

            ws.update_job("j1", status="approved", l2_score=91)
            ws.lock_asset("master_white_bg", str(raw_img))
            saved = json.loads((ws_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["locked_assets"]["master_white_bg"], str(raw_img))

    def test_phase2_cards_tts_compose_dry_run_and_cjk_hook(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            img = _make_sample_image(root / "prod.png", size=(600, 600))
            html_out = render_card_html(
                template="spec-card",
                width=1600,
                height=900,
                title="Biodegradable PLA Pouch",
                brand="PengBridge",
                specs=[("Material", "Frosted PLA"), ("MOQ", "500 pcs")],
                image_path=img,
            )
            self.assertIn("Biodegradable PLA Pouch", html_out)
            self.assertIn("data:image/png;base64,", html_out)

            card_out = root / "spec_card.png"
            card_res = render_card(
                out_path=card_out,
                template="spec-card",
                ratio="16:9",
                title="Biodegradable PLA Pouch",
                specs=[("MOQ", "500 pcs")],
                browser_bin="",
            )
            self.assertTrue(card_out.exists())
            self.assertEqual((card_res["width"], card_res["height"]), (1600, 900))

            self.assertEqual(resolve_voice("en-us-male"), "en-US-AndrewNeural")
            tts_res = synthesize_tts(text="Hello world", out_audio=root / "v.mp3", voice="en-gb-female", dry_run=True)
            self.assertTrue(tts_res["dry_run"])
            self.assertEqual(tts_res["voice"], "en-GB-SoniaNeural")

            cmp_res = compose_video(
                inputs=[img, card_out],
                out_path=root / "final.mp4",
                ratio="9:16",
                audio_path=root / "v.mp3",
                crop_mode="cover",
                strip_corner_badge=True,
                sharpen=True,
                crossfade=0.35,
                dry_run=True,
            )
            self.assertTrue(cmp_res["dry_run"])
            self.assertEqual(cmp_res["resolution"], "1080x1920")
            self.assertTrue(cmp_res["strip_corner_badge"])
            self.assertTrue(cmp_res["sharpen"])

            qa_res = qa_image_l1(img, white_bg=True, check_no_cjk=True)
            self.assertTrue(qa_res["passed"])
            self.assertIn("cjk_ocr", qa_res["metrics"])

    def test_v03_creative_brief_diversity_guard_and_tts_conflict(self) -> None:
        with TemporaryDirectory() as td:
            hist = Path(td) / "reprocessed"
            # Two prior briefs on ig_reels using tactile-unbox
            create_creative_brief(hist / "sku1", audience="Watchmakers", channel="ig_reels", goal="Hook", blueprint="tactile-unbox", history_root=hist)
            create_creative_brief(hist / "sku2", audience="Leather studios", channel="ig_reels", goal="Hook", blueprint="tactile-unbox", history_root=hist)
            # Third consecutive tactile-unbox on ig_reels should trigger diversity_warning!
            res3 = create_creative_brief(hist / "sku3", audience="Makeup academies", channel="ig_reels", goal="Hook", blueprint="tactile-unbox", history_root=hist)
            self.assertIsNotNone(res3["brief"]["diversity_check"]["diversity_warning"])
            self.assertTrue(len(res3["brief"]["diversity_check"]["suggested_alternatives"]) >= 1)

            # TTS on whatsapp_followup should flag warning and set forbid_tts=True
            wa = create_creative_brief(hist / "wa1", audience="Laser shop", channel="whatsapp_followup", goal="QC proof", audio_mode="tts_vo", history_root=hist)
            self.assertTrue(wa["brief"]["guardrails"]["forbid_tts"])
            self.assertTrue(any("forbid_tts" in w for w in wa["brief"]["warnings"]))

    def test_v03_l1_anti_ppt_and_audio_fit_gate(self) -> None:
        from unittest.mock import patch

        with TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            brief_res = create_creative_brief(ws, audience="UK Watchmakers", channel="site_hero", goal="Showcase", blueprint="tactile-unbox")
            brief_path = Path(brief_res["brief_path"])
            fake_vid = ws / "demo.mp4"
            fake_vid.write_bytes(b"fake")

            fake_meta = {"path": str(fake_vid), "duration_sec": 20.0, "width": 1920, "height": 1080, "fps": "30/1", "has_audio": True, "size_mb": 2.0}
            with patch("media_forge_pkg.qa.ffprobe_info", return_value=fake_meta):
                # 1. Narrated PPT (25% motion + tts_vo on tactile-unbox) MUST FAIL both gates!
                bad = qa_video(fake_vid, brief_path=brief_path, source_motion_ratio=0.25, max_static_hold_sec=4.0, audio_mode="tts_vo", analyze_dynamics=False)
                self.assertFalse(bad["passed"])
                self.assertTrue(any("FAIL_SLIDESHOW_PPT" in i for i in bad["issues"]))
                self.assertTrue(any("FAIL_AUDIO_CHANNEL_MISMATCH" in i for i in bad["issues"]))

                # 2. All-motion showcase (100% motion + ambient) MUST PASS!
                good = qa_video(fake_vid, brief_path=brief_path, source_motion_ratio=1.0, max_static_hold_sec=0.0, audio_mode="ambient", analyze_dynamics=False)
                self.assertTrue(good["passed"])
                self.assertEqual(good["issues"], [])

    def test_v03_critic_packet_and_bounded_rewrite_loop(self) -> None:
        with TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            create_creative_brief(ws, audience="PPF shops", channel="ig_reels", goal="Contrast", blueprint="pain-compare")
            vid = ws / "cut.mp4"
            vid.write_bytes(b"fake")

            pkt = prepare_critic_packet(ws, video_path=vid, l1_report={"passed": False, "issues": ["FAIL_SLIDESHOW_PPT"], "contact_sheet_path": "qa.png"}, loop_index=1)
            self.assertTrue(Path(pkt["packet_path"]).exists())
            self.assertEqual(pkt["packet"]["critic_rubric"]["pass_threshold"], 85)

            # Loop 1 score 62 -> REJECT + auto_rewrite_required
            r1 = record_critic_verdict(ws, video_path=vid, reviewer_model="claude-opus", total_score=62, failed_dims=["anti_slideshow"], rewrite_actions=["switch_blueprint:tactile-unbox"], loop_index=1)
            self.assertEqual(r1["review"]["verdict"], "REJECT")
            self.assertEqual(r1["review"]["next_step"], "auto_rewrite_required")

            # Loop 2 score 78 -> still REJECT -> escalate_to_owner_handoff (circuit breaker!)
            r2 = record_critic_verdict(ws, video_path=vid, reviewer_model="claude-opus", total_score=78, loop_index=2)
            self.assertEqual(r2["review"]["verdict"], "REJECT")
            self.assertEqual(r2["review"]["next_step"], "escalate_to_owner_handoff")

            # Score 91 -> APPROVE + release_to_deliverables + promotion eligible
            r3 = record_critic_verdict(ws, video_path=vid, reviewer_model="claude-opus", total_score=91, loop_index=2)
            self.assertEqual(r3["review"]["verdict"], "APPROVE")
            self.assertEqual(r3["review"]["next_step"], "release_to_deliverables")
            self.assertTrue(r3["review"]["playbook_promotion_eligible"])

    def test_v031_open_world_brief_and_evolving_playbook(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            pb_file = root / "playbooks.json"

            # 1. Completely custom channel + invented blueprint + live inspiration refs work without pre-registration!
            res = create_creative_brief(
                root / "ws_custom",
                audience="EU laser job-shop owners",
                channel="reddit_native",
                goal="Show real cutting edge improvement without ad polish",
                blueprint="asmr-cnc-closeup",
                visual_tone="raw machine-shop sound + crisp macro sparks",
                audio_mode="foley",
                forbid_tts=True,
                inspiration_refs=["https://example.com/viral-laser-reel"],
                inspiration_note="2s spark hook + caliper check",
                playbook_path=pb_file,
            )
            b = res["brief"]
            self.assertTrue(b["is_custom_channel"])
            self.assertEqual(b["blueprint_origin"], "custom_open")
            self.assertTrue(b["guardrails"]["forbid_tts"])
            self.assertEqual(b["inspiration"]["refs"], ["https://example.com/viral-laser-reel"])

            # 2. Graduate winning custom style into evolving PlaybookStore -> future brief inherits it as evolved_playbook!
            store = PlaybookStore(pb_file)
            store.promote(
                name="asmr-cnc-closeup",
                channels=["reddit_native", "ig_reels"],
                visual_tone="raw machine-shop foley + macro edge check",
                audio_mode="foley",
                forbid_tts=True,
                evidence_score=94,
                real_outcome="3 RFQs from EU laser workshops",
            )
            res2 = create_creative_brief(
                root / "ws_next",
                audience="AU fabrication shops",
                channel="ig_reels",
                goal="Consumable kit demo",
                blueprint="asmr-cnc-closeup",
                playbook_path=pb_file,
            )
            self.assertEqual(res2["brief"]["blueprint_origin"], "evolved_playbook")
            self.assertTrue(res2["brief"]["guardrails"]["forbid_tts"])

            # 3. Retire outdated playbook -> disappears from active pool while history remains
            store.retire("asmr-cnc-closeup", reason="replaced_by_4k_pov")
            self.assertEqual(store.list_all(), {})
            self.assertIn("asmr-cnc-closeup", store.list_all(include_retired=True))

    def test_v04_capability_routing_and_cross_relay_failover(self) -> None:
        with TemporaryDirectory() as td:
            home = Path(td) / "home"
            raw = {
                "schema_version": 2,
                "magpie": {"bin": "magpie", "gateway_url": "http://127.0.0.1:3425"},
                "cooldown_minutes": {"rate_limit": 30, "error": 15, "balance": 180},
                "slots": {
                    "vid.cinema": ["free_kling_720", "relay_a_1080", "relay_a_1080_alt", "relay_b_1080", "standby_unfunded_1080"],
                    "img.hero": ["img_opaque", "img_transparent"],
                },
                "providers": {
                    "free_kling_720": {
                        "protocol": "magpie_video", "model": "workbuddy/kling3", "tier": "T1_free_pool",
                        "relay_id": "magpie-wb", "real_cost_cny": 0.0, "quality_score": 84,
                        "status": "verified", "funded": True,
                        "capabilities": {"max_res": 720, "supports_i2v": True, "has_corner_badge": True, "max_seconds": 10},
                    },
                    "relay_a_1080": {
                        "protocol": "newapi_video", "base_url": "https://a.example", "model": "vidu-q4",
                        "tier": "T3_specialist_video", "relay_id": "relay-a", "real_cost_cny": 1.12, "quality_score": 92,
                        "status": "verified", "funded": True,
                        "capabilities": {"max_res": 1080, "supports_i2v": True, "has_corner_badge": False, "max_seconds": 8},
                    },
                    "relay_a_1080_alt": {
                        "protocol": "newapi_video", "base_url": "https://a.example", "model": "wan-1080p",
                        "tier": "T3_specialist_video", "relay_id": "relay-a", "real_cost_cny": 1.50, "quality_score": 91,
                        "status": "verified", "funded": True,
                        "capabilities": {"max_res": 1080, "supports_i2v": True, "has_corner_badge": False, "max_seconds": 8},
                    },
                    "relay_b_1080": {
                        "protocol": "openai_video", "base_url": "https://b.example", "model": "kling-v3",
                        "tier": "T3_specialist_video", "relay_id": "relay-b", "real_cost_cny": 1.15, "quality_score": 90,
                        "status": "verified", "funded": True,
                        "capabilities": {"max_res": 1080, "supports_i2v": True, "has_corner_badge": False, "max_seconds": 10},
                    },
                    "standby_unfunded_1080": {
                        "protocol": "newapi_video", "base_url": "https://c.example", "model": "seedance",
                        "tier": "T3_specialist_video", "relay_id": "relay-c", "real_cost_cny": 0.50, "quality_score": 95,
                        "status": "standby_unfunded", "funded": False,
                        "capabilities": {"max_res": 1080, "supports_i2v": True, "has_corner_badge": False, "max_seconds": 10},
                    },
                    "img_opaque": {
                        "protocol": "magpie_image", "model": "nb3", "tier": "T1_free_pool",
                        "relay_id": "r1", "real_cost_cny": 0.0, "quality_score": 92,
                        "status": "verified", "funded": True,
                        "capabilities": {"max_res": 2048, "supports_transparent": False},
                    },
                    "img_transparent": {
                        "protocol": "openai_images", "base_url": "https://img.example", "model": "gpt-image-2.6",
                        "tier": "T2_paid_relay", "relay_id": "r2", "real_cost_cny": 0.12, "quality_score": 94,
                        "status": "verified", "funded": True,
                        "capabilities": {"max_res": 4096, "supports_transparent": True},
                    },
                },
            }
            cfg = ForgeConfig(home_dir=home, raw=raw, secrets={})
            out_vid = Path(td) / "v.mp4"

            # 1. --min-res 1080 --no-badge skips free_kling_720 and standby_unfunded_1080;
            #    when relay_a_1080 fails, cross-relay diversity jumps to relay_b_1080 BEFORE relay_a_1080_alt!
            tried: list[str] = []

            def fake_vid_runner(spec):
                tried.append(spec.name)
                if spec.name == "relay_a_1080":
                    raise RuntimeError("503 relay-a overloaded")
                out_vid.write_bytes(b"mp4")
                return {"status": "completed", "output_path": str(out_vid)}

            res = execute_video_waterfall(
                cfg, slot_or_provider="vid.cinema", prompt="macro pan", out_path=out_vid,
                min_res=1080, no_badge=True, runner_fn=fake_vid_runner,
            )
            self.assertEqual(tried, ["relay_a_1080", "relay_b_1080"])
            self.assertEqual(res["provider"], "relay_b_1080")
            self.assertFalse(res["has_corner_badge"])

            # 2. --transparent skips free opaque provider and selects img_transparent
            res_img = execute_image_waterfall(
                cfg, slot_or_provider="img.hero", prompt="icon", out_path=Path(td) / "i.png",
                transparent=True, dry_run=True,
            )
            self.assertEqual(res_img["provider"], "img_transparent")
            self.assertEqual(res_img["payload"].get("background"), "transparent")

    def test_v04_two_tier_probe_and_config_persistence(self) -> None:
        with TemporaryDirectory() as td:
            home = Path(td) / "home"
            raw = {
                "schema_version": 2,
                "magpie": {"bin": "magpie", "gateway_url": "http://127.0.0.1:3425"},
                "slots": {"img.hero": ["cheap_img", "expensive_img"]},
                "providers": {
                    "cheap_img": {
                        "protocol": "openai_images", "base_url": "https://ok.example", "model": "gpt-image-2.6",
                        "tier": "T2_paid_relay", "relay_id": "ok", "real_cost_cny": 0.08,
                        "status": "unverified", "funded": True, "capabilities": {"max_res": 1024},
                    },
                    "expensive_img": {
                        "protocol": "openai_images", "base_url": "https://ok.example", "model": "gpt-image-max",
                        "tier": "T2_paid_relay", "relay_id": "ok", "real_cost_cny": 2.50,
                        "status": "unverified", "funded": True, "capabilities": {"max_res": 4096},
                    },
                },
            }
            cfg = ForgeConfig(home_dir=home, raw=raw, secrets={})
            save_config(cfg)

            # L0 preflight ($0)
            pre = probe_provider(cfg, "cheap_img", mode="preflight", preflight_fn=lambda sp: {"ok": True, "http_status": 200, "note": "synthetic ok"})
            self.assertTrue(pre["ok"])
            self.assertEqual(pre["cost_cny"], 0.0)

            # L1 live budget guard refuses expensive_img
            over = probe_provider(cfg, "expensive_img", mode="live", max_budget_cny=0.50)
            self.assertFalse(over["ok"])
            self.assertIn("over_budget", over["skipped"])

            # L1 live probe measures real image resolution and persists status=verified to config.yaml
            def fake_live(spec, out_path: Path):
                _make_sample_image(out_path, size=(2048, 2048))
                return {"output_path": str(out_path), "width": 2048, "height": 2048}

            live = probe_provider(cfg, "cheap_img", mode="live", max_budget_cny=0.50, live_fn=fake_live)
            self.assertTrue(live["ok"])
            reloaded = load_config(home_dir=home, include_home=True)
            sp = reloaded.get_provider("cheap_img")
            self.assertEqual(sp.status, "verified")
            self.assertEqual(sp.cap("max_res"), 2048)
            self.assertTrue(bool(sp.verified_at))

    def test_v04_compose_auto_badge_from_manifest(self) -> None:
        with TemporaryDirectory() as td:
            ws_dir = Path(td) / "ws"
            ws = WorkspaceManifest(ws_dir, profile="foreign-trade")
            ws.init_dirs()
            badged_clip = ws_dir / "candidates" / "clip_kling.mp4"
            clean_clip = ws_dir / "candidates" / "clip_vidu.mp4"
            badged_clip.write_bytes(b"fake1")
            clean_clip.write_bytes(b"fake2")
            ws.record_job({"job_id": "v1", "output_path": str(badged_clip), "has_corner_badge": True})
            ws.record_job({"job_id": "v2", "output_path": str(clean_clip), "has_corner_badge": False})

            res = compose_video(
                inputs=[badged_clip, clean_clip],
                out_path=ws_dir / "deliverables" / "final.mp4",
                manifest_path=ws_dir / "manifest.json",
                auto_badge=True,
                dry_run=True,
            )
            self.assertEqual(res["per_clip_strip_badge"], [True, False])
            self.assertEqual(res["auto_badged_clips"], ["clip_kling.mp4"])


if __name__ == "__main__":
    unittest.main()

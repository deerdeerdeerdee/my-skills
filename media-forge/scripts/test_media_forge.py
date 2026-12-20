"""Unit tests for media-forge (fully synthetic, zero live network or host-home reads)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))

from media_forge_pkg.adapters import execute_image_waterfall, execute_video_waterfall
from media_forge_pkg.cards import render_card, render_card_html
from media_forge_pkg.composer import compose_video
from media_forge_pkg.config import CooldownStore, load_config
from media_forge_pkg.manifest import GuardrailError, WorkspaceManifest
from media_forge_pkg.post_ops import pack_image
from media_forge_pkg.qa import make_diff_sheet, qa_image_l1, scan_raw_media
from media_forge_pkg.tts import resolve_voice, synthesize_tts


def _make_sample_image(path: Path, size: tuple[int, int] = (800, 800), bg: tuple[int, int, int] = (255, 255, 255)) -> Path:
    im = Image.new("RGB", size, bg)
    # Draw a dark object in the center so stddev > 3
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

            # Second call should skip the cooled-down first provider directly
            called2: list[str] = []

            def fake_runner2(spec):
                called2.append(spec.name)
                return {"output_path": str(out_img), "provider": spec.name, "tier": spec.tier, "model": spec.model, "est_cost_usd": 0.0}

            res2 = execute_image_waterfall(cfg, slot_or_provider="img.hero", prompt="test2", out_path=out_img, runner_fn=fake_runner2)
            self.assertEqual(called2, [called[1]])
            self.assertEqual(res2["provider"], called[1])

    def test_video_waterfall_dry_run_and_fallback(self) -> None:
        with TemporaryDirectory() as td:
            home = Path(td) / "home"
            cfg = load_config(home_dir=home, include_home=False)
            out_vid = Path(td) / "out.mp4"
            res = execute_video_waterfall(cfg, slot_or_provider="vid.i2v", prompt="rotate product", out_path=out_vid, dry_run=True)
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["provider"], "magpie_workbuddy_kling3")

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

            # Budget & retry guardrails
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

            # Force Pillow fallback (browser_bin="") so CI never requires Chrome/Edge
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

            # TTS dry run & voice preset resolution
            self.assertEqual(resolve_voice("en-us-male"), "en-US-AndrewNeural")
            tts_res = synthesize_tts(text="Hello world", out_audio=root / "v.mp3", voice="en-gb-female", dry_run=True)
            self.assertTrue(tts_res["dry_run"])
            self.assertEqual(tts_res["voice"], "en-GB-SoniaNeural")

            # Composer dry run
            cmp_res = compose_video(
                inputs=[img, card_out],
                out_path=root / "final.mp4",
                ratio="9:16",
                audio_path=root / "v.mp3",
                dry_run=True,
            )
            self.assertTrue(cmp_res["dry_run"])
            self.assertEqual(cmp_res["resolution"], "1080x1920")

            # Optional CJK OCR hook should never crash even if no OCR engine is installed
            qa_res = qa_image_l1(img, white_bg=True, check_no_cjk=True)
            self.assertTrue(qa_res["passed"])
            self.assertIn("cjk_ocr", qa_res["metrics"])


if __name__ == "__main__":
    unittest.main()

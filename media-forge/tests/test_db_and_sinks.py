"""Unit tests for SQLite WAL concurrency, write-fence guard, lesson TTL/cap, and foreign-trade sink."""

from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from media_forge_pkg.config import ForgeConfig, default_config_dict
from media_forge_pkg.db import GlobalLedger, ProjectLedger
from media_forge_pkg.providers.base import WriteFenceError
from media_forge_pkg.sinks.foreign_trade import sync_asset_to_foreign_trade_manifest


def test_default_config_has_zero_private_relay_domains() -> None:
    raw = json.dumps(default_config_dict("magpie"))
    for forbidden in ("chuangxiangai", "llmgw", "988665", "centos.hk", "eaheng", "zzone", "easytokens"):
        assert forbidden not in raw


def test_sqlite_wal_concurrent_writes_are_safe(tmp_path: Path) -> None:
    g = GlobalLedger(tmp_path / "home")
    p = ProjectLedger(tmp_path / "state" / "ledger.db")

    def worker(i: int) -> None:
        g.record_usage(channel_id=f"ch_{i % 3}", relay_id="r1", kind="image", status="ok", est_cost_cny=0.05)
        p.upsert_job({"job_id": f"j_{i}", "batch_id": "b1", "shot_id": f"s_{i}", "kind": "image", "est_cost_cny": 0.05})

    with ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(worker, range(24)))

    assert abs(g.daily_spend_cny() - 1.20) < 1e-4
    assert abs(p.batch_spent_cny("b1") - 1.20) < 1e-4


def test_write_fence_blocks_repo_root_scatter(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = repo / ".soho-state" / "media"
    state.mkdir(parents=True)
    cfg = ForgeConfig(
        home_dir=tmp_path / "home", raw={}, secrets={}, project_root=repo,
        project_raw={"state_dir": ".soho-state/media"},
    )
    # Inside state_dir -> allowed
    ok = cfg.enforce_write_fence(state / "runs" / "hero.webp")
    assert ok == (state / "runs" / "hero.webp").resolve()
    # Repo root -> blocked!
    with pytest.raises(WriteFenceError):
        cfg.enforce_write_fence(repo / "stray-hero.jpg")
    # Explicit override -> allowed
    assert cfg.enforce_write_fence(repo / "stray-hero.jpg", allow_outside=True) == (repo / "stray-hero.jpg").resolve()


def test_lessons_dedup_and_cap(tmp_path: Path) -> None:
    g = GlobalLedger(tmp_path / "home")
    lid1 = g.add_lesson(category="physics", model_family="grok", symptom="pedal drifts", fix_rule="specify 30deg lock")
    lid2 = g.add_lesson(category="physics", model_family="grok", symptom="pedal drifts", fix_rule="specify 30deg lock v2")
    assert lid1 == lid2
    rows = g.list_lessons(model_family="grok")
    assert len(rows) == 1
    assert rows[0]["hit_count"] == 2


def test_foreign_trade_sink_syncs_without_unassigned_orphans(tmp_path: Path) -> None:
    repo = tmp_path / "ft"
    mf = repo / ".soho-state" / "media" / "media-manifest.json"
    res = sync_asset_to_foreign_trade_manifest(
        manifest_path=mf,
        repo_root=repo,
        asset={
            "rel_path": ".soho-state/media/runs/2026-12-27/s09/hero.webp",
            "track_id": "S09-V2-01",
            "origin_type": "ai_cleaned",
            "source_url": "https://detail.1688.com/offer/123.html",
            "raw_source_rel": ".soho-state/media/raw-sources/S09-V2-01/1688-123.jpg",
            "l3_score": 91,
            "risk_notes": "Cleaned Chinese text overlay",
        },
    )
    assert res["entry"]["path"] == "soho-state/media/runs/2026-12-27/s09/hero.webp"
    assert res["entry"]["origin_type"] == "ai_cleaned_from_real"
    assert res["entry"]["vision_verified"] is True
    assert res["entry"]["usable_for_buyer_pdf"] is True
    saved = json.loads(mf.read_text(encoding="utf-8"))
    assert len(saved["assets"]) == 1

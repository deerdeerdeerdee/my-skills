"""Self-evolution engine: ECPA analytics, data-driven Recharge Advisor, garbage collection (mf gc), and hygiene audit."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from media_forge_pkg.config import ForgeConfig
from media_forge_pkg.db import GlobalLedger, ProjectLedger
from media_forge_pkg.providers.probe import probe_relay_balances
from media_forge_pkg.providers.router import compute_health_alerts, select_candidates
from media_forge_pkg.styles import MAX_GOLDEN_REFS, list_style_kits


def ecpa_report(cfg: ForgeConfig, ledger: GlobalLedger, *, days: int = 30) -> dict[str, Any]:
    stats = ledger.ecpa_stats(days=days)
    ranked = sorted(
        stats.values(),
        key=lambda x: (x["ecpa_cny"] if x["ecpa_cny"] is not None else 999.0, -(x["avg_l3_score"] or 0)),
    )
    return {
        "window_days": days,
        "daily_spend_cny": ledger.daily_spend_cny(),
        "monthly_spend_cny": ledger.monthly_spend_cny(),
        "budgets_cny": cfg.budgets_cny,
        "channels": ranked,
        "lessons_count": len(ledger.list_lessons(limit=100)),
    }


def recharge_advisor(cfg: ForgeConfig, ledger: GlobalLedger, *, days: int = 30) -> dict[str, Any]:
    """Identify true capability gaps and rank relays by real ECPA, coverage, and safe small-batch top-up amount."""
    ecpa = ledger.ecpa_stats(days=days)
    balances = probe_relay_balances(cfg, ledger)
    bal_map = {r["relay_id"]: r for r in balances["relays"]}

    # 1. Detect capability gaps across core slots
    gaps: list[dict[str, Any]] = []
    for slot, want_vid, min_r, nb in (
        ("img.hero", False, 2048, True),
        ("img.batch", False, 1024, False),
        ("vid.i2v", True, 720, False),
        ("vid.cinema", True, 1080, True),
    ):
        elig, _ = select_candidates(cfg, ledger, slot_or_channel=slot, kind="video" if want_vid else "image", min_res=min_r, no_badge=nb)
        free_cnt = sum(1 for c in elig if c.is_free)
        relays_ok = sorted({c.effective_relay_id for c in elig})
        severity = "critical" if len(elig) == 0 else ("warning" if len(relays_ok) <= 1 and free_cnt == 0 else "healthy")
        gaps.append({"slot": slot, "healthy_channels": len(elig), "free_channels": free_cnt, "healthy_relays": relays_ok, "severity": severity})

    # 2. Score each paid relay by multi-slot coverage + ECPA efficiency + stability
    relay_scores: dict[str, dict[str, Any]] = {}
    for sp in cfg.all_channels():
        if sp.is_free:
            continue
        rid = sp.effective_relay_id
        rec = relay_scores.setdefault(rid, {
            "relay_id": rid, "base_url": sp.base_url, "models": [], "covers_1080_clean_vid": False,
            "covers_transparent_img": False, "avg_cost_cny": [], "approval_rates": [], "l3_scores": [],
        })
        rec["models"].append(sp.model)
        if sp.is_video and int(sp.cap("max_res", 0) or 0) >= 1080 and not bool(sp.cap("has_corner_badge", False)):
            rec["covers_1080_clean_vid"] = True
        if not sp.is_video and bool(sp.cap("supports_transparent", False)):
            rec["covers_transparent_img"] = True
        st = ecpa.get(sp.name)
        eff_c = float(st["ecpa_cny"]) if (st and st["ecpa_cny"] is not None) else sp.estimated_cost_cny()
        rec["avg_cost_cny"].append(eff_c)
        if st:
            rec["approval_rates"].append(float(st["approval_rate"]))
            if st["avg_l3_score"] is not None:
                rec["l3_scores"].append(float(st["avg_l3_score"]))

    recommendations: list[dict[str, Any]] = []
    for rid, rec in relay_scores.items():
        binfo = bal_map.get(rid) or {}
        avg_c = round(sum(rec["avg_cost_cny"]) / max(1, len(rec["avg_cost_cny"])), 3)
        avg_appr = round(sum(rec["approval_rates"]) / len(rec["approval_rates"]), 3) if rec["approval_rates"] else 0.80
        avg_l3 = round(sum(rec["l3_scores"]) / len(rec["l3_scores"]), 1) if rec["l3_scores"] else 86.0
        # Value score: rewards 1080p clean video coverage + multi-model utility + low cost + high approval
        score = (
            (30 if rec["covers_1080_clean_vid"] else 0)
            + (15 if rec["covers_transparent_img"] else 0)
            + min(15, len(rec["models"]) * 4)
            + avg_appr * 25.0
            + (avg_l3 / 100.0) * 20.0
            - min(20.0, avg_c * 8.0)
        )
        daily_burn = float(binfo.get("spent_30d_cny") or 0.0) / 30.0
        # Safe small-batch top-up: 45 days of burn, clamped to ¥30–¥100 to avoid relay rug-pull capital lock
        rec_topup = round(max(30.0, min(100.0, daily_burn * 45.0)), 0)
        recommendations.append({
            "relay_id": rid,
            "base_url": rec["base_url"],
            "value_score": round(score, 1),
            "depleted": bool(binfo.get("depleted", False)),
            "balance_cny": binfo.get("balance_cny"),
            "covers_1080_clean_vid": rec["covers_1080_clean_vid"],
            "covers_transparent_img": rec["covers_transparent_img"],
            "model_count": len(rec["models"]),
            "avg_effective_cost_cny": avg_c,
            "recommended_small_topup_cny": rec_topup,
        })

    recommendations.sort(key=lambda x: (-x["value_score"], x["avg_effective_cost_cny"]))
    return {
        "capability_gaps": gaps,
        "alerts": compute_health_alerts(cfg, ledger),
        "recommended_relays": recommendations[:5],
        "top_pick": recommendations[0] if recommendations else None,
        "advice_note": "Top up in small batches (¥30-¥100 covering ~45d burn) to minimize third-party relay credit risk.",
    }


def run_gc(cfg: ForgeConfig, *, max_age_days: int = 14, dry_run: bool = False) -> dict[str, Any]:
    """Garbage-collect expired probe_cache files and stale temporary artifacts."""
    cutoff = time.time() - max_age_days * 86400.0
    removed: list[str] = []
    freed_bytes = 0
    targets = [cfg.home_dir / "probe_cache"]
    if cfg.state_dir.exists():
        targets.append(cfg.state_dir / "runs")

    for root in targets:
        if not root.exists():
            continue
        for f in root.rglob("*"):
            if not f.is_file():
                continue
            is_probe = root.name == "probe_cache"
            is_temp = f.name.endswith(".tmp") or ".realprep." in f.name
            is_old_cand = (not is_probe) and f.parent.name == "candidates" and f.stat().st_mtime < cutoff
            if (is_probe and f.stat().st_mtime < cutoff) or is_temp or is_old_cand:
                sz = f.stat().st_size
                if not dry_run:
                    f.unlink(missing_ok=True)
                removed.append(str(f))
                freed_bytes += sz

    return {
        "dry_run": dry_run,
        "max_age_days": max_age_days,
        "removed_count": len(removed),
        "freed_mb": round(freed_bytes / (1024 * 1024), 3),
        "sample_removed": removed[:20],
    }


def hygiene_audit(cfg: ForgeConfig, gledger: GlobalLedger, pledger: ProjectLedger | None = None) -> dict[str, Any]:
    """Check anti-entropy invariants: stale channels, oversized styles, pending async zombies, and budget alerts."""
    issues: list[str] = []
    states = gledger.list_channel_states()
    broken_cnt = sum(1 for s in states.values() if s.get("status") in ("broken", "depleted"))
    if broken_cnt:
        issues.append(f"{broken_cnt} channels marked broken/depleted in global.db")

    for sk in list_style_kits(cfg):
        if len(sk.get("golden_refs") or []) > MAX_GOLDEN_REFS:
            issues.append(f"StyleKit '{sk['id']}' exceeds {MAX_GOLDEN_REFS} golden refs")

    zombies = pledger.list_jobs(statuses=["submitted"]) if pledger else []
    if zombies:
        issues.append(f"{len(zombies)} unpulled async video jobs in ledger.db — run `mf resume`")

    probe_dir = cfg.home_dir / "probe_cache"
    probe_cnt = sum(1 for _ in probe_dir.glob("*")) if probe_dir.exists() else 0
    if probe_cnt > 30:
        issues.append(f"probe_cache has {probe_cnt} files — run `mf gc`")

    alerts = compute_health_alerts(cfg, gledger)
    return {
        "healthy": len(issues) == 0 and len(alerts) == 0,
        "issues": issues,
        "alerts": alerts,
        "daily_spend_cny": gledger.daily_spend_cny(),
        "monthly_spend_cny": gledger.monthly_spend_cny(),
        "probe_cache_files": probe_cnt,
        "pending_async_jobs": len(zombies),
    }

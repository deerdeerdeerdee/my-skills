"""Safety x Cost x Quality channel governance: relay onboarding, dialect audit, drift guards, and 3-axis scorecard."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml
from PIL import Image

from media_forge_pkg.config import ForgeConfig, _atomic_write_text
from media_forge_pkg.db import GlobalLedger, utc_now_iso
from media_forge_pkg.providers.base import ChannelSpec, GenerationRequest, api_v1_base
from media_forge_pkg.providers.errors import SCHEMA_MISMATCH, classify_error
from media_forge_pkg.providers.probe import _try_newapi_balance, probe_channel
from media_forge_pkg.providers.router import select_candidates

I2V_DIALECT_CANDIDATES: list[dict[str, Any]] = [
    {"image_field": "reference_image_urls", "image_is_list": True},
    {"image_field": "image_urls", "image_is_list": True},
    {"image_field": "image", "image_is_list": False},
    {"image_field": "first_image_url", "image_is_list": False},
]


def _load_relays_yaml(home_dir: Path) -> tuple[Path, dict[str, Any]]:
    path = home_dir / "channels.d" / "relays.yaml"
    if path.is_file():
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    else:
        doc = {}
    doc.setdefault("relays", {})
    doc.setdefault("channels", {})
    return path, doc


def relay_add(
    cfg: ForgeConfig,
    ledger: GlobalLedger,
    *,
    relay_id: str,
    base_url: str,
    api_key_env: str,
    daily_cap_cny: float = 3.0,
    manual_topup_cny: float | None = None,
    discover_models: bool = True,
    models_fetcher: Callable[[str, str], list[str]] | None = None,
) -> dict[str, Any]:
    """Register a new direct relay in SANDBOX/QUARANTINE mode (zero production impact until audited & promoted)."""
    path, doc = _load_relays_yaml(cfg.home_dir)
    clean_url = base_url.rstrip("/")
    doc["relays"][relay_id] = {
        "base_url": clean_url,
        "api_key_env": api_key_env,
        "daily_cap_cny": round(float(daily_cap_cny), 2),
        **({"manual_topup_cny": round(float(manual_topup_cny), 2)} if manual_topup_cny else {}),
    }
    _atomic_write_text(path, yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    rstate = ledger.upsert_relay_state(
        relay_id, status="sandbox", daily_cap_cny=daily_cap_cny, manual_topup_cny=manual_topup_cny,
    )

    discovered: list[str] = []
    if discover_models:
        key = cfg.resolve_secret(api_key_env)
        if models_fetcher:
            discovered = list(models_fetcher(clean_url, key))
        elif key:
            try:
                with httpx.Client(timeout=12.0, follow_redirects=True) as client:
                    r = client.get(f"{api_v1_base(clean_url)}/models", headers={"Authorization": f"Bearer {key}", "User-Agent": "openai-python/1.66.0"})
                    if r.status_code == 200:
                        discovered = sorted({str(m.get("id")) for m in (r.json().get("data") or []) if isinstance(m, dict) and m.get("id")})
            except Exception:
                pass

    media_candidates = [
        m for m in discovered
        if any(k in m.lower() for k in ("image", "banana", "flux", "video", "kling", "vidu", "seedance", "wan", "grok", "sora", "veo", "magi"))
    ]
    return {
        "relay_id": relay_id,
        "status": "sandbox",
        "daily_cap_cny": daily_cap_cny,
        "relays_yaml": str(path),
        "relay_state": rstate,
        "total_models_visible": len(discovered),
        "media_model_candidates": media_candidates[:25],
        "next_step": f"Run `mf relay audit {relay_id} <channel_or_model>` before promoting to active production.",
    }


def relay_set_status(
    cfg: ForgeConfig,
    ledger: GlobalLedger,
    *,
    relay_id: str,
    status: str,
    daily_cap_cny: float | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """One-command kill-switch or status control for an entire relay (active | sandbox | standby | disabled)."""
    if status not in ("active", "sandbox", "standby", "disabled"):
        raise ValueError(f"Invalid relay status '{status}'")
    st = ledger.upsert_relay_state(relay_id, status=status, daily_cap_cny=daily_cap_cny, drift_notes=reason or None)
    affected = [sp.name for sp in cfg.all_channels() if sp.effective_relay_id == relay_id]
    return {"relay_id": relay_id, "relay_state": st, "affected_channels": affected}


def relay_promote(
    cfg: ForgeConfig,
    ledger: GlobalLedger,
    *,
    channel_id: str,
    cost_cny: float | None = None,
    cost_per_sec_cny: float | None = None,
    pricing_trust: str = "confirmed_paid",
    daily_cap_cny: float | None = None,
) -> dict[str, Any]:
    """Graduate an audited channel from quarantine/sandbox into active production with confirmed pricing."""
    if pricing_trust not in ("confirmed_free", "confirmed_paid"):
        raise ValueError("pricing_trust must be 'confirmed_free' or 'confirmed_paid'")
    spec = cfg.get_channel(channel_id)
    path, doc = _load_relays_yaml(cfg.home_dir)
    entry = dict(cfg.channels_map.get(channel_id) or {})
    entry["status"] = "verified"
    entry["pricing_trust"] = pricing_trust
    entry["funded"] = True
    if pricing_trust == "confirmed_free":
        entry["tier"] = "T1_free_pool"
        entry["real_cost_cny"] = 0.0
    else:
        if cost_per_sec_cny is not None:
            entry["real_cost_per_sec_cny"] = round(float(cost_per_sec_cny), 4)
            entry.pop("real_cost_cny", None)
        elif cost_cny is not None:
            entry["real_cost_cny"] = round(float(cost_cny), 4)
    doc["channels"][channel_id] = entry
    _atomic_write_text(path, yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))

    ledger.upsert_channel_state(
        channel_id, relay_id=spec.effective_relay_id, api_key_env=spec.api_key_env,
        source=spec.source, status="verified", cooldown_until_ts=0.0, cooldown_reason="",
        last_probed_at=utc_now_iso(),
    )
    rstate = ledger.upsert_relay_state(
        spec.effective_relay_id, status="active",
        daily_cap_cny=(daily_cap_cny if daily_cap_cny is not None else 10.0),
    )
    return {"promoted": channel_id, "pricing_trust": pricing_trust, "relay_state": rstate, "saved_to": str(path)}


def relay_audit(
    cfg: ForgeConfig,
    ledger: GlobalLedger,
    *,
    channel_id: str,
    cap: str | None = None,
    max_budget_cny: float = 1.0,
    live_runner_fn: Callable[[ChannelSpec, GenerationRequest], dict[str, Any]] | None = None,
    balance_fn: Callable[[], float | None] | None = None,
) -> dict[str, Any]:
    """Standardized 3-axis (Safety x Cost x Quality) admission audit with I2V dialect auto-detection & benchmark card."""
    spec = cfg.get_channel(channel_id)
    target_cap = cap or ("i2v" if spec.is_video else "t2i")
    bal_before = balance_fn() if balance_fn else (_try_newapi_balance(spec.base_url, cfg, spec.effective_relay_id) if spec.base_url else None)

    t0 = time.time()
    detected_dialect: dict[str, Any] | None = None
    probe_res = probe_channel(cfg, ledger, channel_id, mode="live", cap=target_cap, max_budget_cny=max_budget_cny, save=False, live_runner_fn=live_runner_fn)

    # Auto-detect newapi_video I2V field dialect when initial schema fails with SCHEMA_MISMATCH
    if not probe_res.get("ok") and probe_res.get("error_class") == SCHEMA_MISMATCH and spec.protocol == "newapi_video" and target_cap == "i2v":
        raw_entry = cfg.channels_map[channel_id]
        for cand_schema in I2V_DIALECT_CANDIDATES:
            raw_entry["schema_profile"] = cand_schema
            trial = probe_channel(cfg, ledger, channel_id, mode="live", cap="i2v", max_budget_cny=max_budget_cny, save=False, live_runner_fn=live_runner_fn)
            if trial.get("ok"):
                probe_res = trial
                detected_dialect = cand_schema
                prev_st = (ledger.get_channel_state(channel_id) or {}).get("status") or spec.status
                ledger.upsert_channel_state(
                    channel_id, relay_id=spec.effective_relay_id, api_key_env=spec.api_key_env,
                    source=spec.source, status=prev_st, cap_updates={"i2v": "ok", **(trial.get("measured") or {})},
                    cooldown_reason="",
                )
                rpath, rdoc = _load_relays_yaml(cfg.home_dir)
                entry = dict(rdoc["channels"].get(channel_id) or raw_entry)
                entry["schema_profile"] = cand_schema
                rdoc["channels"][channel_id] = entry
                _atomic_write_text(rpath, yaml.safe_dump(rdoc, sort_keys=False, allow_unicode=True))
                break

    elapsed_s = round(time.time() - t0, 2)
    bal_after = balance_fn() if balance_fn else (_try_newapi_balance(spec.base_url, cfg, spec.effective_relay_id) if spec.base_url else None)
    measured_cost = round(max(0.0, bal_before - bal_after), 4) if (bal_before is not None and bal_after is not None) else None

    # Compare against current active champion in same slot
    slot = "vid.cinema" if spec.is_video else "img.hero"
    champs, _ = select_candidates(cfg, ledger, slot_or_channel=slot, kind="video" if spec.is_video else "image", dry_run=True)
    champ = next((c for c in champs if c.name != channel_id and not c.is_free), champs[0] if champs else None)
    eff_cost = measured_cost if measured_cost is not None else spec.estimated_cost_cny()
    champ_cost = champ.estimated_cost_cny() if champ else None

    recommendation = "reject_or_fix"
    if probe_res.get("ok"):
        if champ_cost is not None and eff_cost <= champ_cost * 1.15:
            recommendation = "promote_with_sandbox_cap"
        else:
            recommendation = "keep_as_standby_backup"

    return {
        "channel_id": channel_id,
        "relay_id": spec.effective_relay_id,
        "cap_tested": target_cap,
        "ok": bool(probe_res.get("ok")),
        "latency_s": elapsed_s,
        "measured_capabilities": probe_res.get("measured") or {},
        "detected_schema_profile": detected_dialect,
        "nominal_cost_cny": spec.estimated_cost_cny(),
        "measured_balance_delta_cny": measured_cost,
        "comparison_vs_champion": {
            "champion_channel": champ.name if champ else None,
            "champion_cost_cny": champ_cost,
            "delta_pct": round(((eff_cost - champ_cost) / champ_cost) * 100.0, 1) if (champ_cost and champ_cost > 0) else None,
        },
        "recommendation": recommendation,
        "error": probe_res.get("error"),
        "next_command": (
            f"mf relay promote {channel_id} --cost-cny {eff_cost:.2f} --pricing-trust confirmed_paid --daily-cap 5.0"
            if probe_res.get("ok") else None
        ),
    }


def check_post_run_drift(
    cfg: ForgeConfig,
    ledger: GlobalLedger,
    *,
    spec: ChannelSpec,
    measured_res: int | None = None,
    detected_badge: bool = False,
    actual_balance_cny: float | None = None,
) -> list[str]:
    """Runtime Quality + Cost Drift Guard: catches silent resolution downgrades, unexpected badges, quality decay & price spikes."""
    alerts: list[str] = []
    promised_res = int(spec.cap("max_res", 0) or 0)
    cap_updates: dict[str, Any] = {}

    if measured_res and promised_res >= 1080 and measured_res < int(promised_res * 0.82):
        cap_updates["max_res"] = measured_res
        alerts.append(f"QUALITY_DRIFT_RES_DOWNGRADE:{spec.name} promised {promised_res}p but returned {measured_res}p")

    if detected_badge and not bool(spec.cap("has_corner_badge", False)):
        cap_updates["has_corner_badge"] = True
        alerts.append(f"QUALITY_DRIFT_UNEXPECTED_BADGE:{spec.name} produced corner watermark")

    if cap_updates:
        prev = (ledger.get_channel_state(spec.name) or {}).get("status") or spec.status
        ledger.upsert_channel_state(
            spec.name, relay_id=spec.effective_relay_id, api_key_env=spec.api_key_env,
            source=spec.source, status=prev, cap_updates=cap_updates,
        )

    # Auto-degrade channel after 3 consecutive quality failures (L1 fail or L3 < 70)
    if ledger.recent_quality_failures(spec.name, window=3) >= 3:
        ledger.mark_cooldown(
            spec.name, relay_id=spec.effective_relay_id, api_key_env=spec.api_key_env,
            minutes=180, reason="auto_degraded_3_consecutive_quality_failures", status="degraded",
        )
        alerts.append(f"QUALITY_DEGRADED:{spec.name} hit 3 consecutive failures -> auto-degraded for 180m")

    # Price-spike check when live balance is supplied
    rstate = ledger.get_relay_state(spec.effective_relay_id)
    if actual_balance_cny is not None and rstate and rstate.get("last_balance_cny") is not None:
        actual_drop = float(rstate["last_balance_cny"]) - float(actual_balance_cny)
        est_spend = ledger.relay_daily_spend_cny(spec.effective_relay_id)
        if actual_drop > 1.0 and est_spend > 0 and actual_drop > est_spend * 1.5:
            ledger.upsert_relay_state(
                spec.effective_relay_id, status="disabled", last_balance_cny=actual_balance_cny,
                last_balance_checked_at=utc_now_iso(),
                drift_notes=f"PRICE_SPIKE: drop ¥{actual_drop:.2f} > 1.5x est ¥{est_spend:.2f}",
            )
            alerts.append(f"PRICE_SPIKE_ALERT:{spec.effective_relay_id} actual drop ¥{actual_drop:.2f} vs est ¥{est_spend:.2f} -> relay suspended")
    return alerts


def governance_scorecard(cfg: ForgeConfig, ledger: GlobalLedger, *, days: int = 30) -> dict[str, Any]:
    """3-axis (Safety x Cost x Quality) governance scorecard flagging quarantined, cost-inefficient & degraded channels."""
    ecpa = ledger.ecpa_stats(days=days)
    c_states = ledger.list_channel_states()
    r_states = ledger.list_relay_states()

    quarantined: list[str] = []
    cost_inefficient: list[dict[str, Any]] = []
    quality_degraded: list[dict[str, Any]] = []
    active_summary: list[dict[str, Any]] = []

    for sp in cfg.all_channels():
        cst = c_states.get(sp.name) or {}
        rst = r_states.get(sp.effective_relay_id) or {}
        eff_st = str(cst.get("status") or sp.status)
        if eff_st == "quarantine" or sp.pricing_trust == "unconfirmed":
            quarantined.append(sp.name)
            continue
        st = ecpa.get(sp.name)
        row = {
            "channel": sp.name, "relay_id": sp.effective_relay_id, "relay_status": rst.get("status", "active"),
            "relay_daily_cap_cny": rst.get("daily_cap_cny"), "pricing_trust": sp.pricing_trust,
            "status": eff_st, "nominal_cost_cny": sp.estimated_cost_cny(),
            "ecpa_cny": st["ecpa_cny"] if st else None, "approval_rate": st["approval_rate"] if st else None,
            "avg_l3_score": st["avg_l3_score"] if st else None, "runs": st["total_runs"] if st else 0,
        }
        active_summary.append(row)
        if st and st["total_runs"] >= 5 and st["approval_rate"] < 0.40:
            cost_inefficient.append({**row, "reason": f"low_approval_rate:{st['approval_rate']}"})
        if eff_st == "degraded" or (st and st["avg_l3_score"] is not None and st["avg_l3_score"] < 75.0):
            quality_degraded.append({**row, "reason": "quality_below_75_or_degraded"})

    return {
        "window_days": days,
        "quarantined_count": len(quarantined),
        "quarantined_channels": quarantined[:30],
        "cost_inefficient": cost_inefficient,
        "quality_degraded": quality_degraded,
        "relay_controls": list(r_states.values()),
        "active_channels_count": len(active_summary),
        "active_channels": active_summary,
    }

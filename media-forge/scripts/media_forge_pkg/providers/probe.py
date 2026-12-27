"""Capability contract probes (L0 preflight / L1 live --cap) and relay balance telemetry."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

import httpx
from PIL import Image

from media_forge_pkg.config import ForgeConfig
from media_forge_pkg.db import GlobalLedger, utc_now_iso
from media_forge_pkg.providers.base import ChannelSpec, GenerationRequest, api_root_base, api_v1_base
from media_forge_pkg.providers.errors import classify_error
from media_forge_pkg.providers.magpie import fetch_magpie_quota
from media_forge_pkg.providers.router import execute_generation


def _preflight_http(spec: ChannelSpec) -> dict[str, Any]:
    if not spec.base_url:
        return {"ok": False, "note": "missing base_url", "status_suggestion": "broken"}
    if not spec.api_key:
        return {"ok": False, "note": f"missing secret {spec.api_key_env}", "status_suggestion": "broken"}
    url = f"{api_v1_base(spec.base_url)}/models"
    headers = {"Authorization": f"Bearer {spec.api_key}", "User-Agent": "openai-python/1.66.0", **spec.extra_headers}
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True) as client:
            r = client.get(url, headers=headers)
            if r.status_code in (401, 403):
                pol = classify_error(r.text, http_status=r.status_code)
                return {"ok": False, "http_status": r.status_code, "note": r.text[:140], "status_suggestion": pol.new_status or "broken"}
            if r.status_code == 200:
                ids = {str(m.get("id")) for m in (r.json().get("data") or []) if isinstance(m, dict)}
                found = spec.model in ids
                return {"ok": found, "http_status": 200, "model_listed": found, "note": f"models={len(ids)}, listed={found}"}
            return {"ok": False, "http_status": r.status_code, "note": r.text[:140]}
    except Exception as exc:
        return {"ok": False, "note": f"network_error: {str(exc)[:160]}"}


def _preflight_magpie(cfg: ForgeConfig, spec: ChannelSpec) -> dict[str, Any]:
    try:
        with httpx.Client(timeout=6.0) as client:
            r = client.get(f"{cfg.magpie_gateway_url}/v1/models")
            return {"ok": r.status_code == 200, "http_status": r.status_code, "note": "magpie gateway reachable" if r.status_code == 200 else f"HTTP {r.status_code}"}
    except Exception as exc:
        return {"ok": False, "note": f"magpie unreachable: {str(exc)[:140]}"}


def probe_channel(
    cfg: ForgeConfig,
    ledger: GlobalLedger,
    channel_id: str,
    *,
    mode: str = "preflight",
    cap: str | None = None,
    max_budget_cny: float = 0.5,
    save: bool = True,
    preflight_fn: Callable[[ChannelSpec], dict[str, Any]] | None = None,
    live_runner_fn: Callable[[ChannelSpec, GenerationRequest], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """L0 zero-cost preflight or L1 capability-contract live probe persisting directly into global.db."""
    spec = cfg.get_channel(channel_id)
    now_iso = utc_now_iso()

    if mode == "preflight":
        rep = dict(preflight_fn(spec)) if preflight_fn else (_preflight_magpie(cfg, spec) if spec.protocol.startswith("magpie_") else _preflight_http(spec))
        rep.update({"channel": spec.name, "relay_id": spec.effective_relay_id, "mode": "preflight", "cost_cny": 0.0})
        if save and rep.get("status_suggestion"):
            ledger.upsert_channel_state(
                spec.name, relay_id=spec.effective_relay_id, api_key_env=spec.api_key_env,
                source=spec.source, status=rep["status_suggestion"], last_probed_at=now_iso,
                cooldown_reason=str(rep.get("note") or ""),
            )
        return rep

    if mode != "live":
        raise ValueError(f"Unknown probe mode '{mode}'")
    probe_sec = 4 if spec.real_cost_per_sec_cny > 0 else 5
    est_cny = spec.estimated_cost_cny(seconds=probe_sec)
    if est_cny > max_budget_cny:
        return {"channel": spec.name, "mode": "live", "ok": False, "skipped": f"over_budget:{est_cny:.2f}>{max_budget_cny:.2f}", "cost_cny": 0.0}

    target_cap = cap or ("i2v" if spec.is_video else "t2i")
    probe_dir = cfg.home_dir / "probe_cache"
    probe_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time())
    ref_img: Path | None = None
    if target_cap in ("i2v", "edit"):
        ref_img = probe_dir / f"probe_ref_{ts}.png"
        Image.new("RGB", (1024, 576), (220, 224, 228)).save(ref_img, format="PNG")

    out_path = probe_dir / f"probe_{spec.name}_{target_cap}_{ts}.{'mp4' if spec.is_video else 'png'}"
    req = GenerationRequest(
        kind="video" if spec.is_video else "image",
        prompt="Minimalist brushed stainless steel tool on matte light slate studio workbench, soft daylight",
        out_path=out_path,
        ref_images=[ref_img] if (ref_img and not spec.is_video) else [],
        first_frame=ref_img if (ref_img and spec.is_video) else None,
        seconds=probe_sec,
        size="16:9",
        transparent=(target_cap == "transparent"),
        wait=True,
        poll_timeout_sec=240,
    )
    try:
        res = execute_generation(
            cfg, ledger, slot_or_channel=spec.name, req=req,
            allow_unverified=True, explicit_max_cny=max_budget_cny, runner_fn=live_runner_fn,
        )
        cap_updates: dict[str, Any] = {target_cap: "verified"}
        actual = Path(str(res.get("output_path") or out_path))
        if not spec.is_video and actual.exists():
            with Image.open(actual) as im:
                cap_updates["max_res"] = max(im.size)
                if target_cap == "transparent":
                    cap_updates["transparent"] = "verified" if ("A" in im.getbands()) else "no_alpha"
        if save:
            ledger.upsert_channel_state(
                spec.name, relay_id=spec.effective_relay_id, api_key_env=spec.api_key_env,
                source=spec.source, status="verified", cap_updates=cap_updates,
                cooldown_until_ts=0.0, cooldown_reason="", last_probed_at=now_iso,
            )
        return {"channel": spec.name, "mode": "live", "cap": target_cap, "ok": True, "measured": cap_updates, "cost_cny": est_cny, "output_path": str(actual)}
    except Exception as exc:
        pol = classify_error(exc)
        return {"channel": spec.name, "mode": "live", "cap": target_cap, "ok": False, "error_class": pol.error_class, "error": str(exc)[:240], "cost_cny": 0.0}


def probe_relay_balances(cfg: ForgeConfig, ledger: GlobalLedger) -> dict[str, Any]:
    """Aggregate balance & health status by relay_id (Magpie quota + NewAPI balance probe + local spend estimate)."""
    states = ledger.list_channel_states()
    by_relay: dict[str, dict[str, Any]] = {}
    for sp in cfg.all_channels():
        rid = sp.effective_relay_id
        entry = by_relay.setdefault(rid, {
            "relay_id": rid, "source": sp.source, "base_url": sp.base_url,
            "channels_total": 0, "channels_healthy": 0, "depleted": False,
            "spent_7d_cny": ledger.relay_spend_since(rid, days=7),
            "spent_30d_cny": ledger.relay_spend_since(rid, days=30),
            "balance_cny": None, "balance_source": "unknown", "est_days_left": None,
        })
        entry["channels_total"] += 1
        st = states.get(sp.name) or {}
        eff_st = str(st.get("status") or sp.status)
        cooling = float(st.get("cooldown_until_ts") or 0.0) > time.time()
        if eff_st == "depleted":
            entry["depleted"] = True
        if sp.enabled and sp.funded and eff_st not in ("broken", "depleted", "standby_unfunded") and not cooling:
            entry["channels_healthy"] += 1
        if st.get("last_balance_cny") is not None:
            entry["balance_cny"] = st["last_balance_cny"]
            entry["balance_source"] = "cached_probe"

    # Estimate from manual_topup_cny if configured in relays map
    for rid, rmeta in cfg.relays_map.items():
        if rid in by_relay and isinstance(rmeta, dict):
            if rmeta.get("balance_probe") and by_relay[rid]["base_url"]:
                bal = _try_newapi_balance(by_relay[rid]["base_url"], cfg, rid)
                if bal is not None:
                    by_relay[rid]["balance_cny"] = bal
                    by_relay[rid]["balance_source"] = "live_api"
            if by_relay[rid]["balance_cny"] is None and rmeta.get("manual_topup_cny"):
                rem = max(0.0, float(rmeta["manual_topup_cny"]) - by_relay[rid]["spent_30d_cny"])
                by_relay[rid]["balance_cny"] = round(rem, 2)
                by_relay[rid]["balance_source"] = "manual_topup_estimate"

    # Compute days-left runway
    for entry in by_relay.values():
        daily_burn = entry["spent_7d_cny"] / 7.0
        if entry["balance_cny"] is not None and daily_burn > 0.01:
            entry["est_days_left"] = round(entry["balance_cny"] / daily_burn, 1)

    return {"relays": list(by_relay.values()), "magpie_quotas": fetch_magpie_quota(cfg)}


def _try_newapi_balance(base_url: str, cfg: ForgeConfig, relay_id: str) -> float | None:
    key = next((sp.api_key for sp in cfg.all_channels() if sp.effective_relay_id == relay_id and sp.api_key), "")
    if not key:
        return None
    headers = {"Authorization": f"Bearer {key}", "User-Agent": "openai-python/1.66.0"}
    root = api_root_base(base_url)
    try:
        with httpx.Client(timeout=8.0, follow_redirects=True) as client:
            sub = client.get(f"{root}/v1/dashboard/billing/subscription", headers=headers)
            if sub.status_code != 200:
                return None
            hard = float(sub.json().get("hard_limit_usd") or 0.0)
            usg = client.get(f"{root}/v1/dashboard/billing/usage", headers=headers)
            used = (float(usg.json().get("total_usage") or 0.0) / 100.0) if usg.status_code == 200 else 0.0
            return round(max(0.0, (hard - used) * 7.2), 2)
    except Exception:
        return None

"""Autonomous 3-axis relay audit (protocol/dialect auto-probe, L1/L3 QA, Boss Review Card) & runtime drift guards."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

import yaml

from media_forge_pkg.config import ForgeConfig, _atomic_write_text
from media_forge_pkg.db import GlobalLedger, utc_now_iso
from media_forge_pkg.providers.base import ChannelSpec, GenerationRequest
from media_forge_pkg.providers.errors import SCHEMA_MISMATCH
from media_forge_pkg.providers.http_template import submit_http_template
from media_forge_pkg.providers.probe import _try_newapi_balance, probe_channel
from media_forge_pkg.providers.router import select_candidates
from media_forge_pkg.qa.critic import run_blind_critic
from media_forge_pkg.qa.l1_image import qa_image_l1
from media_forge_pkg.qa.l1_video import qa_video_l1
from media_forge_pkg.qa.sheets import make_video_contact_sheet

I2V_DIALECT_CANDIDATES: list[dict[str, Any]] = [
    {"image_field": "reference_image_urls", "image_is_list": True},
    {"image_field": "image_urls", "image_is_list": True},
    {"image_field": "image", "image_is_list": False},
    {"image_field": "first_image_url", "image_is_list": False},
]


def _load_relays_yaml(home_dir: Path) -> tuple[Path, dict[str, Any]]:
    path = home_dir / "channels.d" / "relays.yaml"
    doc = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.is_file() else {}
    doc.setdefault("relays", {})
    doc.setdefault("channels", {})
    return path, doc


def _persist_working_channel(
    cfg: ForgeConfig,
    ledger: GlobalLedger,
    channel_id: str,
    spec: ChannelSpec,
    *,
    protocol: str | None = None,
    endpoint: str | None = None,
    schema_profile: dict[str, Any] | None = None,
    cap_updates: dict[str, Any] | None = None,
) -> None:
    rpath, rdoc = _load_relays_yaml(cfg.home_dir)
    entry = dict(rdoc["channels"].get(channel_id) or cfg.channels_map.get(channel_id) or {})
    if protocol:
        entry["protocol"] = protocol
    if endpoint:
        entry["endpoint"] = endpoint
    if schema_profile is not None:
        entry["schema_profile"] = schema_profile
    rdoc["channels"][channel_id] = entry
    _atomic_write_text(rpath, yaml.safe_dump(rdoc, sort_keys=False, allow_unicode=True))

    prev_st = (ledger.get_channel_state(channel_id) or {}).get("status") or spec.status
    ledger.upsert_channel_state(
        channel_id, relay_id=spec.effective_relay_id, api_key_env=spec.api_key_env,
        source=spec.source, status=prev_st, cap_updates=cap_updates or {},
        cooldown_reason="", last_probed_at=utc_now_iso(),
    )


def _should_try_fallback(probe_res: dict[str, Any]) -> bool:
    if probe_res.get("ok"):
        return False
    err = str(probe_res.get("error") or "").lower()
    if probe_res.get("error_class") == SCHEMA_MISMATCH:
        return True
    return any(tok in err for tok in ("404", "405", "not found", "unsupported", "not supported", "invalid_request"))


def _inspect_audit_sample(
    cfg: ForgeConfig, ledger: GlobalLedger, spec: ChannelSpec, output_path: Path | None, *, run_critic: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {"sample_path": str(output_path) if output_path else None, "review_image": None, "l1_qa": None, "l3_verdict": None}
    if not output_path or not output_path.is_file() or output_path.stat().st_size < 128:
        return out
    try:
        if not spec.is_video:
            out["l1_qa"] = qa_image_l1(output_path)
            out["review_image"] = str(output_path)
        else:
            out["l1_qa"] = qa_video_l1(output_path, motion_audio="silent_bench", require_web_compat=False, check_corner_badge=True)
            sheet = output_path.with_name(f"audit_sheet_{output_path.stem}.png")
            make_video_contact_sheet(output_path, sheet)
            out["review_image"] = str(sheet)
    except Exception as exc:
        out["l1_error"] = str(exc)[:160]
        return out
    if run_critic and out.get("review_image"):
        try:
            out["l3_verdict"] = run_blind_critic(
                cfg, ledger, visual_sheet=Path(out["review_image"]),
                rubric_id="industrial-demo" if spec.is_video else "product-photo",
                author_model=spec.model, l1_report=out.get("l1_qa"),
            )
        except Exception as exc:
            out["l3_error"] = str(exc)[:160]
    return out


def relay_audit(
    cfg: ForgeConfig,
    ledger: GlobalLedger,
    *,
    channel_id: str,
    cap: str | None = None,
    max_budget_cny: float = 1.0,
    run_critic: bool = False,
    dry_run: bool = False,
    live_runner_fn: Callable[[ChannelSpec, GenerationRequest], dict[str, Any]] | None = None,
    balance_fn: Callable[[], float | None] | None = None,
) -> dict[str, Any]:
    """Autonomous 3-axis (Safety x Cost x Quality) admission audit with protocol+dialect auto-probe & Boss Review Card."""
    spec = cfg.get_channel(channel_id)
    target_cap = cap or ("i2v" if spec.is_video else "t2i")

    if dry_run:
        pre = probe_channel(cfg, ledger, channel_id, mode="preflight", save=False)
        tmpl_preview = None
        tmpl_err = None
        if spec.protocol in ("http_async_template", "http_sync_template"):
            req = GenerationRequest(kind="video" if spec.is_video else "image", prompt="audit dry run", out_path=cfg.home_dir / "probe_cache" / "dry.bin", dry_run=True)
            try:
                tmpl_preview = submit_http_template(spec, req)
            except Exception as exc:
                tmpl_err = str(exc)[:240]
        return {
            "channel_id": channel_id, "relay_id": spec.effective_relay_id, "mode": "dry_run",
            "ok": bool((pre.get("ok") or tmpl_preview is not None) and tmpl_err is None),
            "preflight": pre, "template_preview": tmpl_preview, "template_error": tmpl_err,
        }

    bal_before = balance_fn() if balance_fn else (_try_newapi_balance(spec.base_url, cfg, spec.effective_relay_id) if spec.base_url else None)
    t0 = time.time()
    detected_dialect: dict[str, Any] | None = None
    detected_protocol: str | None = None
    detected_endpoint: str | None = None

    probe_res = probe_channel(cfg, ledger, channel_id, mode="live", cap=target_cap, max_budget_cny=max_budget_cny, save=False, live_runner_fn=live_runner_fn)
    raw_entry = cfg.channels_map[channel_id]

    # 1. Auto-detect newapi_video I2V field dialect
    if _should_try_fallback(probe_res) and spec.protocol == "newapi_video" and target_cap == "i2v":
        for cand_schema in I2V_DIALECT_CANDIDATES:
            raw_entry["schema_profile"] = cand_schema
            trial = probe_channel(cfg, ledger, channel_id, mode="live", cap="i2v", max_budget_cny=max_budget_cny, save=False, live_runner_fn=live_runner_fn)
            if trial.get("ok"):
                probe_res = trial
                detected_dialect = cand_schema
                break

    # 2. Auto-probe alternate protocol (newapi_video <-> openai_video; openai_images <-> gemini_native_image)
    if _should_try_fallback(probe_res):
        alt_candidates: list[tuple[str, str]] = []
        if spec.protocol == "newapi_video":
            alt_candidates = [("openai_video", "/v1/videos")]
        elif spec.protocol == "openai_video":
            alt_candidates = [("newapi_video", "/v1/videos/generations")]
        elif spec.protocol == "openai_images":
            alt_candidates = [("gemini_native_image", "")]
        elif spec.protocol == "gemini_native_image":
            alt_candidates = [("openai_images", "")]

        orig_proto, orig_ep = raw_entry.get("protocol"), raw_entry.get("endpoint")
        for alt_proto, alt_ep in alt_candidates:
            raw_entry["protocol"] = alt_proto
            if alt_ep:
                raw_entry["endpoint"] = alt_ep
            trial = probe_channel(cfg, ledger, channel_id, mode="live", cap=target_cap, max_budget_cny=max_budget_cny, save=False, live_runner_fn=live_runner_fn)
            if trial.get("ok"):
                probe_res = trial
                detected_protocol = alt_proto
                detected_endpoint = alt_ep or None
                break
        if not detected_protocol:
            raw_entry["protocol"] = orig_proto
            if orig_ep is not None:
                raw_entry["endpoint"] = orig_ep

    elapsed_s = round(time.time() - t0, 2)
    bal_after = balance_fn() if balance_fn else (_try_newapi_balance(spec.base_url, cfg, spec.effective_relay_id) if spec.base_url else None)
    measured_cost = round(max(0.0, bal_before - bal_after), 4) if (bal_before is not None and bal_after is not None) else None

    out_path = Path(str(probe_res["output_path"])) if probe_res.get("output_path") else None
    qa_bundle = _inspect_audit_sample(cfg, ledger, cfg.get_channel(channel_id), out_path, run_critic=run_critic) if probe_res.get("ok") else {}

    measured_caps = dict(probe_res.get("measured") or {})
    l1 = qa_bundle.get("l1_qa") or {}
    if isinstance(l1, dict):
        if l1.get("width") and l1.get("height"):
            measured_caps["max_res"] = max(int(l1["width"]), int(l1["height"]))
        if "corner_badge_detected" in l1:
            measured_caps["has_corner_badge"] = bool(l1["corner_badge_detected"])
        elif "badge_detected" in l1:
            measured_caps["has_corner_badge"] = bool(l1["badge_detected"])

    if probe_res.get("ok"):
        _persist_working_channel(
            cfg, ledger, channel_id, cfg.get_channel(channel_id),
            protocol=detected_protocol, endpoint=detected_endpoint, schema_profile=detected_dialect,
            cap_updates={target_cap: "audited", **measured_caps},
        )

    slot = "vid.cinema" if spec.is_video else "img.hero"
    champs, _ = select_candidates(cfg, ledger, slot_or_channel=slot, kind="video" if spec.is_video else "image", dry_run=True)
    champ = next((c for c in champs if c.name != channel_id and not c.is_free), champs[0] if champs else None)
    eff_cost = measured_cost if measured_cost is not None else spec.estimated_cost_cny()
    champ_cost = champ.estimated_cost_cny() if champ else None
    delta_pct = round(((eff_cost - champ_cost) / champ_cost) * 100.0, 1) if (champ_cost and champ_cost > 0) else None

    recommendation = "reject_or_fix"
    if probe_res.get("ok"):
        recommendation = "promote_with_sandbox_cap" if (champ_cost is None or eff_cost <= champ_cost * 1.15) else "keep_as_standby_backup"

    approve_cmd = f"mf relay promote {channel_id} --cost-cny {eff_cost:.2f} --pricing-trust confirmed_paid --daily-cap 5.0"
    standby_cmd = f"mf relay standby {spec.effective_relay_id} --reason \"audited backup\""
    reject_cmd = f"mf relay disable {spec.effective_relay_id} --reason \"rejected after audit\""
    eff_proto = detected_protocol or spec.protocol
    l3_score = (qa_bundle.get("l3_verdict") or {}).get("total_score")
    champ_str = (
        f"`{champ.name}` (`¥{champ_cost:.2f}`" + (f", {delta_pct:+.1f}%" if delta_pct is not None else "") + ")"
        if (champ is not None and champ_cost is not None)
        else "`N/A` (尚无现役冠军)"
    )
    review_md = (
        f"### 渠道准入审核卡: `{channel_id}` ({spec.effective_relay_id})\n"
        f"- **实测状态**: `{'PASS' if probe_res.get('ok') else 'FAIL'}` · 协议 `{eff_proto}` · 耗时 `{elapsed_s}s`\n"
        f"- **实测价格 vs 冠军**: `¥{eff_cost:.2f}`"
        f"{' (实测余额扣费)' if measured_cost is not None else ' (标称估算)'}"
        f" vs {champ_str}\n"
        f"- **实测画质**: 分辨率 `{measured_caps.get('max_res', 'unknown')}` · 角标 `{measured_caps.get('has_corner_badge', False)}`"
        + (f" · L3盲审 `{l3_score}`" if l3_score is not None else "") + "\n"
        f"- **样张路径**: `{qa_bundle.get('review_image') or qa_bundle.get('sample_path') or 'none'}`\n"
        f"- **建议定位**: `{recommendation}`\n"
        f"- **拍板命令**: 转正 `{approve_cmd}` | 备胎 `{standby_cmd}` | 关停 `{reject_cmd}`"
    )

    return {
        "channel_id": channel_id, "relay_id": spec.effective_relay_id, "cap_tested": target_cap,
        "ok": bool(probe_res.get("ok")), "latency_s": elapsed_s,
        "effective_protocol": eff_proto, "detected_protocol": detected_protocol,
        "detected_schema_profile": detected_dialect, "measured_capabilities": measured_caps,
        "nominal_cost_cny": spec.estimated_cost_cny(), "measured_balance_delta_cny": measured_cost,
        "qa": qa_bundle,
        "comparison_vs_champion": {"champion_channel": champ.name if champ else None, "champion_cost_cny": champ_cost, "delta_pct": delta_pct},
        "recommendation": recommendation, "error": probe_res.get("error"),
        "next_command": approve_cmd if probe_res.get("ok") else None,
        "decision_commands": {"approve_active": approve_cmd, "keep_standby": standby_cmd, "reject_disable": reject_cmd},
        "review_markdown": review_md,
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

    if ledger.recent_quality_failures(spec.name, window=3) >= 3:
        ledger.mark_cooldown(
            spec.name, relay_id=spec.effective_relay_id, api_key_env=spec.api_key_env,
            minutes=180, reason="auto_degraded_3_consecutive_quality_failures", status="degraded",
        )
        alerts.append(f"QUALITY_DEGRADED:{spec.name} hit 3 consecutive failures -> auto-degraded for 180m")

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
        "window_days": days, "quarantined_count": len(quarantined), "quarantined_channels": quarantined[:30],
        "cost_inefficient": cost_inefficient, "quality_degraded": quality_degraded,
        "relay_controls": list(r_states.values()), "active_channels_count": len(active_summary),
        "active_channels": active_summary,
    }

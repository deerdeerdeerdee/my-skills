"""Capability-aware dual-source router, ECPA ranking, 4-tier RMB budget fuse, and failure-only alerts."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from media_forge_pkg.config import ForgeConfig
from media_forge_pkg.db import GlobalLedger
from media_forge_pkg.providers.base import ChannelSpec, GenerationRequest, GuardrailError, TIER_ORDER, enrich_result
from media_forge_pkg.providers.errors import CONTENT_POLICY, classify_error
from media_forge_pkg.providers.gemini_img import run_gemini_image
from media_forge_pkg.providers.http_template import poll_http_template, submit_http_template
from media_forge_pkg.providers.magpie import pull_magpie_video, run_magpie_image, run_magpie_video
from media_forge_pkg.providers.openai_img import run_openai_image
from media_forge_pkg.providers.video_async import poll_video_once, submit_newapi_video, submit_openai_video, wait_for_video


def _required_cap_key(kind: str, *, transparent: bool, with_audio: bool, has_refs: bool, is_i2v: bool) -> str:
    if kind == "video":
        return "i2v" if is_i2v else "t2v"
    if transparent:
        return "transparent"
    return "edit" if has_refs else "t2i"


def select_candidates(
    cfg: ForgeConfig,
    ledger: GlobalLedger,
    *,
    slot_or_channel: str,
    kind: str,
    dry_run: bool = False,
    allow_unverified: bool = False,
    min_res: int | None = None,
    no_badge: bool = False,
    transparent: bool = False,
    with_audio: bool = False,
    require_i2v: bool = False,
    require_t2v: bool = False,
    min_seconds: int | None = None,
    exclude_families: set[str] | None = None,
    exclude_channels: set[str] | None = None,
    free_only: bool = False,
) -> tuple[list[ChannelSpec], list[dict[str, Any]]]:
    is_explicit = slot_or_channel in cfg.channels_map and slot_or_channel not in (cfg.raw.get("slots") or {})
    chain = cfg.slot_chain(slot_or_channel)
    states = ledger.list_channel_states()
    relay_states = ledger.list_relay_states()
    ecpa = ledger.ecpa_stats(days=30)
    cap_key = _required_cap_key(kind, transparent=transparent, with_audio=with_audio, has_refs=False, is_i2v=require_i2v)

    eligible: list[tuple[int, ChannelSpec]] = []
    skipped: list[dict[str, Any]] = []
    now_ts = time.time()

    for idx, spec in enumerate(chain):
        if not spec.enabled:
            skipped.append({"provider": spec.name, "skipped": "disabled"})
            continue
        if exclude_channels and spec.name in exclude_channels:
            skipped.append({"provider": spec.name, "skipped": "excluded_channel"})
            continue
        if exclude_families and spec.model_family in exclude_families:
            skipped.append({"provider": spec.name, "skipped": f"excluded_family:{spec.model_family}"})
            continue
        if free_only and not spec.is_free:
            skipped.append({"provider": spec.name, "skipped": "daily_fuse_free_only"})
            continue

        db_st = states.get(spec.name) or {}
        eff_status = str(db_st.get("status") or spec.status)
        db_caps = db_st.get("cap_matrix") or {}
        rst = relay_states.get(spec.effective_relay_id) or {}
        relay_status = str(rst.get("status") or "active")

        if not is_explicit:
            if relay_status in ("disabled", "standby"):
                skipped.append({"provider": spec.name, "skipped": f"relay:{relay_status}"})
                continue
            if relay_status == "sandbox" and not allow_unverified:
                skipped.append({"provider": spec.name, "skipped": "relay:sandbox"})
                continue
            if not spec.funded or eff_status in ("standby_unfunded", "depleted"):
                skipped.append({"provider": spec.name, "skipped": f"unfunded_or_{eff_status}"})
                continue
            if eff_status in ("broken", "degraded"):
                skipped.append({"provider": spec.name, "skipped": f"status:{eff_status}"})
                continue
            if (eff_status in ("unverified", "quarantine") or spec.pricing_trust == "unconfirmed") and not allow_unverified:
                skipped.append({"provider": spec.name, "skipped": f"quarantine_or_{eff_status}"})
                continue
        elif relay_status == "disabled":
            skipped.append({"provider": spec.name, "skipped": "relay:disabled"})
            continue
        if db_caps.get(cap_key) == "schema_error" and not (is_explicit and allow_unverified):
            skipped.append({"provider": spec.name, "skipped": f"cap:{cap_key}=schema_error"})
            continue
        if not dry_run:
            if float(db_st.get("cooldown_until_ts") or 0.0) > now_ts and not (is_explicit and allow_unverified):
                skipped.append({"provider": spec.name, "skipped": f"cooldown:{str(db_st.get('cooldown_reason',''))[:80]}"})
                continue
            if spec.api_key_env and not spec.api_key:
                skipped.append({"provider": spec.name, "skipped": f"missing_secret:{spec.api_key_env}"})
                continue

        max_res = int(db_caps.get("max_res") or spec.cap("max_res", 0) or 0)
        has_badge = bool(db_caps.get("has_corner_badge", spec.cap("has_corner_badge", False)))
        if not (is_explicit and allow_unverified):
            if min_res is not None and max_res < min_res:
                skipped.append({"provider": spec.name, "skipped": f"cap:max_res={max_res}<{min_res}"})
                continue
            if no_badge and has_badge:
                skipped.append({"provider": spec.name, "skipped": "cap:has_corner_badge"})
                continue
            if transparent and not bool(spec.cap("supports_transparent", False)):
                skipped.append({"provider": spec.name, "skipped": "cap:no_transparent"})
                continue
            if with_audio and not bool(spec.cap("supports_native_audio", False)):
                skipped.append({"provider": spec.name, "skipped": "cap:no_native_audio"})
                continue
            if require_i2v and not bool(spec.cap("supports_i2v", spec.cap("i2v", True))):
                skipped.append({"provider": spec.name, "skipped": "cap:no_i2v"})
                continue
            if require_t2v and not bool(spec.cap("supports_t2v", spec.cap("t2v", True))):
                skipped.append({"provider": spec.name, "skipped": "cap:no_t2v"})
                continue
            if min_seconds is not None and int(spec.cap("max_seconds", 10) or 10) < min_seconds:
                skipped.append({"provider": spec.name, "skipped": f"cap:max_seconds<{min_seconds}"})
                continue
        eligible.append((idx, spec))

    quality_first = slot_or_channel in ("img.hero", "vid.cinema")

    def _rank_key(item: tuple[int, ChannelSpec]) -> tuple[Any, ...]:
        orig_idx, sp = item
        t_rank = TIER_ORDER.get(sp.tier, 5)
        st = ecpa.get(sp.name)
        eff_cost = (
            float(st["ecpa_cny"])
            if (st and st["total_runs"] >= 3 and st["ecpa_cny"] is not None)
            else sp.estimated_cost_cny(seconds=min_seconds or 5)
        )
        eff_q = float(st["avg_l3_score"]) if (st and st["total_runs"] >= 3 and st["avg_l3_score"] is not None) else float(sp.quality_score)
        if quality_first:
            return (t_rank, -eff_q, eff_cost, orig_idx)
        return (t_rank, eff_cost, -eff_q, orig_idx)

    eligible.sort(key=_rank_key)
    return [sp for _, sp in eligible], skipped


def check_4tier_budget(
    cfg: ForgeConfig,
    ledger: GlobalLedger,
    *,
    kind: str,
    top_candidate: ChannelSpec | None,
    seconds: int = 5,
    shot_spent_cny: float = 0.0,
    batch_spent_cny: float = 0.0,
    batch_budget_cny: float | None = None,
    explicit_max_cny: float | None = None,
) -> dict[str, Any]:
    """Enforce 4-tier RMB budget fuse using the ACTUAL Top-1 selectable candidate (fixing v0.4 min() bug)."""
    budgets = cfg.budgets_cny
    est = top_candidate.estimated_cost_cny(seconds=seconds) if top_candidate else 0.0
    daily_now = ledger.daily_spend_cny()
    monthly_now = ledger.monthly_spend_cny()
    alerts: list[str] = []

    if monthly_now + est > budgets["monthly_soft"]:
        alerts.append(f"MONTHLY_BUDGET_SOFT_ALERT: spend ¥{monthly_now:.2f} exceeds soft target ¥{budgets['monthly_soft']:.2f}")

    shot_cap = explicit_max_cny if explicit_max_cny is not None else (budgets["per_video"] if kind == "video" else budgets["per_image"])
    if est > 0 and (shot_spent_cny + est) > shot_cap + 1e-6:
        raise GuardrailError(
            f"Per-{kind} budget fuse tripped: spent=¥{shot_spent_cny:.2f} + est=¥{est:.2f} > cap=¥{shot_cap:.2f}."
        )
    bcap = batch_budget_cny if batch_budget_cny is not None else budgets["per_batch"]
    if est > 0 and (batch_spent_cny + est) > bcap + 1e-6:
        raise GuardrailError(
            f"Per-batch budget fuse tripped: spent=¥{batch_spent_cny:.2f} + est=¥{est:.2f} > cap=¥{bcap:.2f}."
        )
    if est > 0 and top_candidate is not None:
        rst = ledger.get_relay_state(top_candidate.effective_relay_id) or {}
        rmeta = cfg.relays_map.get(top_candidate.effective_relay_id) or {}
        rcap = rst.get("daily_cap_cny") if rst.get("daily_cap_cny") is not None else rmeta.get("daily_cap_cny")
        if rcap is not None:
            r_spent = ledger.relay_daily_spend_cny(top_candidate.effective_relay_id)
            if (r_spent + est) > float(rcap) + 1e-6:
                raise GuardrailError(
                    f"Per-relay daily cap tripped for '{top_candidate.effective_relay_id}': "
                    f"today=¥{r_spent:.2f} + est=¥{est:.2f} > cap=¥{float(rcap):.2f}."
                )
    if est > 0 and (daily_now + est) > budgets["daily_hard"] + 1e-6:
        raise GuardrailError(
            f"Global daily budget fuse tripped: today=¥{daily_now:.2f} + est=¥{est:.2f} > daily_hard=¥{budgets['daily_hard']:.2f}. "
            "Only T0/T1 free pools remain enabled today."
        )
    return {"est_cost_cny": est, "daily_spent_cny": daily_now, "monthly_spent_cny": monthly_now, "alerts": alerts}


def _dispatch_single(cfg: ForgeConfig, spec: ChannelSpec, req: GenerationRequest) -> dict[str, Any]:
    if spec.protocol == "magpie_image":
        return run_magpie_image(cfg, spec, req)
    if spec.protocol in ("openai_images", "openai_image"):
        return run_openai_image(spec, req)
    if spec.protocol == "gemini_native_image":
        return run_gemini_image(spec, req)
    if spec.protocol == "magpie_video":
        return run_magpie_video(cfg, spec, req)
    if spec.protocol == "newapi_video":
        return submit_newapi_video(spec, req)
    if spec.protocol == "openai_video":
        return submit_openai_video(spec, req)
    if spec.protocol in ("http_async_template", "http_sync_template"):
        return submit_http_template(spec, req)
    raise ValueError(f"Unsupported protocol '{spec.protocol}'")


def poll_channel_video(cfg: ForgeConfig, spec: ChannelSpec, remote_task_id: str, out_path: Path) -> dict[str, Any]:
    if spec.protocol == "magpie_video":
        return pull_magpie_video(cfg, remote_task_id, out_path)
    if spec.protocol in ("newapi_video", "openai_video"):
        return poll_video_once(spec, remote_task_id, out_path)
    if spec.protocol == "http_async_template":
        return poll_http_template(spec, remote_task_id, out_path)
    raise ValueError(f"Unsupported async video poll protocol '{spec.protocol}'")


def _pop_diverse(remaining: list[ChannelSpec], failed_relays: set[str]) -> ChannelSpec:
    for i, sp in enumerate(remaining):
        if sp.effective_relay_id not in failed_relays:
            return remaining.pop(i)
    return remaining.pop(0)


def execute_generation(
    cfg: ForgeConfig,
    ledger: GlobalLedger,
    *,
    slot_or_channel: str,
    req: GenerationRequest,
    min_res: int | None = None,
    no_badge: bool = False,
    allow_unverified: bool = False,
    exclude_families: set[str] | None = None,
    exclude_channels: set[str] | None = None,
    shot_spent_cny: float = 0.0,
    batch_spent_cny: float = 0.0,
    batch_budget_cny: float | None = None,
    explicit_max_cny: float | None = None,
    runner_fn: Callable[[ChannelSpec, GenerationRequest], dict[str, Any]] | None = None,
    poll_fn_override: Callable[[ChannelSpec, str, Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    daily_now = ledger.daily_spend_cny()
    free_only = daily_now >= cfg.budgets_cny["daily_hard"]
    need_i2v = bool(req.first_frame is not None) if req.kind == "video" else False
    cap_key = _required_cap_key(req.kind, transparent=req.transparent, with_audio=req.with_audio, has_refs=bool(req.ref_images), is_i2v=need_i2v)

    remaining, attempts = select_candidates(
        cfg, ledger, slot_or_channel=slot_or_channel, kind=req.kind, dry_run=req.dry_run,
        allow_unverified=allow_unverified, min_res=min_res, no_badge=no_badge,
        transparent=req.transparent, with_audio=req.with_audio,
        require_i2v=need_i2v, require_t2v=(slot_or_channel == "vid.t2v"),
        min_seconds=(req.seconds if req.kind == "video" else None),
        exclude_families=exclude_families, exclude_channels=exclude_channels, free_only=free_only,
    )
    if not remaining:
        raise RuntimeError(f"No eligible channels for '{slot_or_channel}': {json.dumps(attempts, ensure_ascii=False)}")

    budget_info = check_4tier_budget(
        cfg, ledger, kind=req.kind, top_candidate=remaining[0], seconds=req.seconds,
        shot_spent_cny=shot_spent_cny, batch_spent_cny=batch_spent_cny,
        batch_budget_cny=batch_budget_cny, explicit_max_cny=explicit_max_cny,
    )
    failed_relays: set[str] = set()
    all_specs = cfg.all_channels()

    while remaining:
        spec = _pop_diverse(remaining, failed_relays)
        # Re-check budget when failing over to a pricier channel
        check_4tier_budget(
            cfg, ledger, kind=req.kind, top_candidate=spec, seconds=req.seconds,
            shot_spent_cny=shot_spent_cny, batch_spent_cny=batch_spent_cny,
            batch_budget_cny=batch_budget_cny, explicit_max_cny=explicit_max_cny,
        )
        t0 = time.time()
        try:
            res = enrich_result(dict(runner_fn(spec, req)), spec, seconds=req.seconds) if runner_fn else _dispatch_single(cfg, spec, req)
            if not req.dry_run and req.kind == "video" and req.wait and res.get("status") == "submitted" and res.get("remote_task_id"):
                poller = poll_fn_override or (lambda sp, tid, op: poll_channel_video(cfg, sp, tid, op))
                waited = wait_for_video(
                    lambda: poller(spec, str(res["remote_task_id"]), Path(str(res.get("output_path") or req.out_path))),
                    timeout_sec=req.poll_timeout_sec,
                )
                res.update(waited)
            if not req.dry_run:
                ledger.record_usage(
                    channel_id=spec.name, relay_id=spec.effective_relay_id, kind=req.kind, status="ok",
                    est_cost_cny=float(res.get("real_cost_cny") or 0.0), project=cfg.project_name,
                    capability=cap_key, latency_s=time.time() - t0,
                )
            res["waterfall_attempts"] = attempts
            res["alerts"] = budget_info["alerts"] + compute_health_alerts(cfg, ledger, slot=slot_or_channel)
            return res
        except Exception as exc:
            policy = classify_error(exc)
            err_msg = str(exc)[:240]
            if not req.dry_run:
                ledger.record_usage(
                    channel_id=spec.name, relay_id=spec.effective_relay_id, kind=req.kind, status="failed",
                    est_cost_cny=0.0, project=cfg.project_name, capability=cap_key,
                    error_class=policy.error_class, latency_s=time.time() - t0,
                )
                if policy.link_key_group:
                    siblings = [
                        s.name for s in all_specs
                        if s.effective_relay_id == spec.effective_relay_id and s.api_key_env == spec.api_key_env
                    ]
                    ledger.mark_key_group_status(
                        relay_id=spec.effective_relay_id, api_key_env=spec.api_key_env,
                        channel_ids=siblings or [spec.name], status=policy.new_status or "depleted",
                        minutes=policy.cooldown_minutes, reason=err_msg,
                    )
                    # Prune linked siblings from remaining attempts right away
                    remaining = [r for r in remaining if r.name not in set(siblings)]
                elif policy.mark_cap_broken:
                    prev_st = (ledger.get_channel_state(spec.name) or {}).get("status") or spec.status
                    ledger.upsert_channel_state(
                        spec.name, relay_id=spec.effective_relay_id, api_key_env=spec.api_key_env,
                        source=spec.source, status=prev_st, cap_updates={cap_key: "schema_error"}, cooldown_reason=err_msg,
                    )
                elif policy.cool_channel:
                    prev_st = (ledger.get_channel_state(spec.name) or {}).get("status") or spec.status
                    ledger.mark_cooldown(
                        spec.name, relay_id=spec.effective_relay_id, api_key_env=spec.api_key_env,
                        minutes=policy.cooldown_minutes, reason=err_msg, status=policy.new_status or prev_st,
                    )
            attempts.append({
                "provider": spec.name, "relay_id": spec.effective_relay_id,
                "error_class": policy.error_class, "error": err_msg, "cooldown_min": policy.cooldown_minutes,
            })
            if policy.error_class == CONTENT_POLICY:
                raise RuntimeError(f"CONTENT_POLICY rejected by '{spec.name}' (channel not cooled): {err_msg}") from exc
            failed_relays.add(spec.effective_relay_id)

    raise RuntimeError(f"All channels failed for '{slot_or_channel}': {json.dumps(attempts, ensure_ascii=False)}")


def compute_health_alerts(cfg: ForgeConfig, ledger: GlobalLedger, *, slot: str | None = None) -> list[str]:
    """Failure-only alert detector: SPOF <=1 channel, free pool depleted with >¥10 daily paid spend, or 0 available."""
    alerts: list[str] = []
    slots_to_check = [slot] if (slot and slot in (cfg.raw.get("slots") or {})) else ["img.hero", "vid.cinema"]
    daily_paid = ledger.daily_spend_cny()
    for sl in slots_to_check:
        if sl not in (cfg.raw.get("slots") or {}):
            continue
        want_video = sl.startswith("vid.")
        elig, _ = select_candidates(
            cfg, ledger, slot_or_channel=sl, kind="video" if want_video else "image",
            min_res=(1080 if sl == "vid.cinema" else None), no_badge=(sl == "vid.cinema"),
        )
        relays = {c.effective_relay_id for c in elig}
        if len(elig) == 0:
            alerts.append(f"SLOT_EMPTY:{sl} has 0 healthy channels. Run `mf evolve recharge` for top-up advice.")
        elif len(relays) <= 1:
            alerts.append(f"SLOT_SPOF:{sl} has only {len(relays)} healthy relay left ({sorted(relays)}).")
        if daily_paid > 10.0 and not any(c.is_free for c in elig):
            alerts.append(f"FREE_POOL_DEPLETED:{sl} free pools exhausted; today paid spend ¥{daily_paid:.2f}.")
    return alerts

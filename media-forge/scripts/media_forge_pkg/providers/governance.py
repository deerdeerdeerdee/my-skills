"""Agent-first relay & secret onboarding, auto-scaffolding, lifecycle control, and Boss pending-review queue."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml

from media_forge_pkg.config import ForgeConfig, _atomic_write_text
from media_forge_pkg.db import GlobalLedger, utc_now_iso
from media_forge_pkg.providers.base import api_v1_base
from media_forge_pkg.providers.governance_audit import (  # noqa: F401 - re-exported for backward compatibility
    I2V_DIALECT_CANDIDATES,
    _load_relays_yaml,
    check_post_run_drift,
    governance_scorecard,
    relay_audit,
)

_VIDEO_PAT = re.compile(r"(video|kling|vidu|seedance|wan[-_]?[23]|sora|veo|magi|runway|luma|pika|hailuo|jimeng.*vid)", re.I)
_IMAGE_PAT = re.compile(r"(gpt-image|dall-e|flux|banana|imagen|qwen.*image|hy-image|seedream|kolors|recraft|ideogram|sdxl|image-edit|gemini.*image)", re.I)
_NON_MEDIA_PAT = re.compile(r"(embed|whisper|tts|rerank|moderation|audio|transcribe|realtime)", re.I)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:48]


def _mask_secret(secret: str) -> str:
    s = secret.strip()
    if len(s) <= 8:
        return "***"
    return f"{s[:4]}***{s[-4:]}"


def relay_set_secret(cfg: ForgeConfig, *, env_name: str, value: str) -> dict[str, Any]:
    """Atomically store a relay secret into ~/.media-forge/secrets.json with masked stdout (never leaks raw keys)."""
    clean_env = env_name.strip()
    clean_val = value.strip()
    if not clean_env or not clean_val:
        raise ValueError("Both env_name and non-empty secret value are required.")
    sec_path = cfg.home_dir / "secrets.json"
    existing: dict[str, Any] = {}
    if sec_path.is_file():
        loaded = json.loads(sec_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            existing = dict(loaded)
    existing[clean_env] = clean_val
    _atomic_write_text(sec_path, json.dumps(existing, ensure_ascii=False, indent=2))
    cfg.secrets[clean_env] = clean_val
    return {"env_name": clean_env, "masked": _mask_secret(clean_val), "secrets_path": str(sec_path), "saved": True}


def classify_discovered_model(relay_id: str, model_id: str, *, base_url: str, api_key_env: str) -> tuple[str, dict[str, Any]] | None:
    """Classify a raw /v1/models ID into a safe, quarantined candidate channel entry (zero production impact)."""
    m = model_id.strip()
    if not m or _NON_MEDIA_PAT.search(m):
        return None
    cid = f"{_slug(relay_id)}_{_slug(m)}"
    if _VIDEO_PAT.search(m):
        proto = "openai_video" if any(k in m.lower() for k in ("sora", "seedance")) else "newapi_video"
        ep = "/v1/videos" if proto == "openai_video" else "/v1/videos/generations"
        return cid, {
            "source": "direct", "relay_id": relay_id, "protocol": proto, "endpoint": ep,
            "base_url": base_url, "api_key_env": api_key_env, "model": m,
            "tier": "T3_specialist_video", "real_cost_cny": 0.80, "quality_score": 85,
            "status": "quarantine", "pricing_trust": "unconfirmed", "funded": True,
            "probe_notes": "Auto-scaffolded from /v1/models; run `mf relay audit` before promoting.",
            "capabilities": {"max_res": 1080, "i2v": True, "t2v": True, "supports_i2v": True, "supports_t2v": True, "has_corner_badge": False, "max_seconds": 10},
        }
    if _IMAGE_PAT.search(m):
        low = m.lower()
        proto = "gemini_native_image" if ("gemini" in low and "gpt-image" not in low) else "openai_images"
        return cid, {
            "source": "direct", "relay_id": relay_id, "protocol": proto,
            "base_url": base_url, "api_key_env": api_key_env, "model": m,
            "tier": "T2_paid_relay", "real_cost_cny": 0.12, "quality_score": 88,
            "status": "quarantine", "pricing_trust": "unconfirmed", "funded": True,
            "probe_notes": "Auto-scaffolded from /v1/models; run `mf relay audit` before promoting.",
            "capabilities": {"max_res": 2048, "edit": True, "supports_ref_edit": True, "supports_transparent": ("gpt-image" in low), "has_corner_badge": False},
        }
    return None


def relay_add(
    cfg: ForgeConfig,
    ledger: GlobalLedger,
    *,
    relay_id: str,
    base_url: str,
    api_key_env: str,
    api_key_value: str | None = None,
    daily_cap_cny: float = 3.0,
    manual_topup_cny: float | None = None,
    discover_models: bool = True,
    auto_scaffold: bool = True,
    max_scaffold: int = 12,
    models_fetcher: Callable[[str, str], list[str]] | None = None,
) -> dict[str, Any]:
    """Register a new direct relay in SANDBOX/QUARANTINE mode, store secret safely, and auto-scaffold candidate channels."""
    secret_info = relay_set_secret(cfg, env_name=api_key_env, value=api_key_value) if api_key_value else None
    path, doc = _load_relays_yaml(cfg.home_dir)
    clean_url = base_url.rstrip("/")
    doc["relays"][relay_id] = {
        "base_url": clean_url,
        "api_key_env": api_key_env,
        "daily_cap_cny": round(float(daily_cap_cny), 2),
        **({"manual_topup_cny": round(float(manual_topup_cny), 2)} if manual_topup_cny else {}),
    }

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

    scaffolded: list[dict[str, Any]] = []
    media_candidates: list[str] = []
    for m in discovered:
        classified = classify_discovered_model(relay_id, m, base_url=clean_url, api_key_env=api_key_env)
        if not classified:
            continue
        cid, entry = classified
        media_candidates.append(m)
        if auto_scaffold and len(scaffolded) < max_scaffold:
            if cid not in doc["channels"]:
                doc["channels"][cid] = entry
            cfg.channels_map.setdefault(cid, entry)
            scaffolded.append({"channel_id": cid, "model": m, "protocol": entry["protocol"], "tier": entry["tier"], "status": "quarantine"})

    _atomic_write_text(path, yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    cfg.relays_map[relay_id] = doc["relays"][relay_id]
    rstate = ledger.upsert_relay_state(
        relay_id, status="sandbox", daily_cap_cny=daily_cap_cny, manual_topup_cny=manual_topup_cny,
    )
    audit_cmds = [f"mf relay audit {item['channel_id']} --max-budget-cny 1.0" for item in scaffolded[:5]]
    return {
        "relay_id": relay_id, "status": "sandbox", "daily_cap_cny": daily_cap_cny,
        "secret_stored": secret_info, "relays_yaml": str(path), "relay_state": rstate,
        "total_models_visible": len(discovered), "media_model_candidates": media_candidates[:25],
        "scaffolded_channels": scaffolded,
        "next_commands": audit_cmds or [f"mf relay add-channel {relay_id} <channel_id> --model <model> --protocol <proto>"],
    }


def relay_add_channel(
    cfg: ForgeConfig,
    ledger: GlobalLedger,
    *,
    relay_id: str,
    channel_id: str,
    model: str,
    protocol: str,
    endpoint: str = "",
    tier: str | None = None,
    est_cost_cny: float = 0.50,
    template: dict[str, Any] | None = None,
    schema_profile: dict[str, Any] | None = None,
    supports_native_audio: bool = False,
) -> dict[str, Any]:
    """Zero-YAML-editing CLI for adding a custom or http_async_template channel directly into quarantine."""
    path, doc = _load_relays_yaml(cfg.home_dir)
    rmeta = doc["relays"].get(relay_id) or cfg.relays_map.get(relay_id) or {}
    is_vid = protocol in ("newapi_video", "openai_video", "magpie_video", "http_async_template")
    eff_tier = tier or ("T3_specialist_video" if is_vid else "T2_paid_relay")
    entry: dict[str, Any] = {
        "source": "direct", "relay_id": relay_id, "protocol": protocol,
        "base_url": str(rmeta.get("base_url") or ""), "api_key_env": str(rmeta.get("api_key_env") or ""),
        "model": model, "tier": eff_tier, "real_cost_cny": round(float(est_cost_cny), 4),
        "quality_score": 85, "status": "quarantine", "pricing_trust": "unconfirmed", "funded": True,
        "capabilities": (
            {"max_res": 1080, "i2v": True, "t2v": True, "supports_native_audio": supports_native_audio, "has_corner_badge": False, "max_seconds": 10}
            if is_vid else {"max_res": 2048, "edit": True, "supports_ref_edit": True, "has_corner_badge": False}
        ),
    }
    if endpoint:
        entry["endpoint"] = endpoint
    if template:
        entry["template"] = template
    if schema_profile:
        entry["schema_profile"] = schema_profile
    doc["channels"][channel_id] = entry
    _atomic_write_text(path, yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    cfg.channels_map[channel_id] = entry
    if not ledger.get_relay_state(relay_id):
        ledger.upsert_relay_state(relay_id, status="sandbox", daily_cap_cny=float(rmeta.get("daily_cap_cny") or 3.0))
    return {
        "channel_id": channel_id, "relay_id": relay_id, "status": "quarantine", "saved_to": str(path),
        "next_command": f"mf relay audit {channel_id} --max-budget-cny 1.0",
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
    entry["verified_at"] = utc_now_iso()[:10]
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


def relay_pending(cfg: ForgeConfig, ledger: GlobalLedger) -> dict[str, Any]:
    """Summarize all sandbox relays and quarantined/unconfirmed channels for rapid 15-second Boss review."""
    c_states = ledger.list_channel_states()
    r_states = ledger.list_relay_states()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for sp in cfg.all_channels():
        cst = c_states.get(sp.name) or {}
        eff_st = str(cst.get("status") or sp.status)
        rst = r_states.get(sp.effective_relay_id) or {}
        if eff_st == "quarantine" or sp.pricing_trust == "unconfirmed" or rst.get("status") == "sandbox":
            caps = cst.get("cap_matrix") or {}
            audited = any(v in ("audited", "verified") for v in caps.values())
            grouped.setdefault(sp.effective_relay_id, []).append({
                "channel_id": sp.name, "model": sp.model, "protocol": sp.protocol,
                "status": eff_st, "pricing_trust": sp.pricing_trust,
                "nominal_cost_cny": sp.estimated_cost_cny(), "audited": audited,
                "measured_caps": caps, "last_probed_at": cst.get("last_probed_at") or "",
                "approve_cmd": f"mf relay promote {sp.name} --cost-cny {sp.estimated_cost_cny():.2f} --pricing-trust confirmed_paid --daily-cap 5.0",
            })

    lines = ["| Relay | Channel | Model | Audited | Est Cost | Next Action |", "| --- | --- | --- | --- | --- | --- |"]
    for rid, items in sorted(grouped.items()):
        for it in items:
            act = f"`mf relay promote {it['channel_id']} ...`" if it["audited"] else f"`mf relay audit {it['channel_id']}`"
            lines.append(f"| `{rid}` | `{it['channel_id']}` | `{it['model']}` | `{'YES' if it['audited'] else 'NO'}` | `¥{it['nominal_cost_cny']:.2f}` | {act} |")
    return {
        "pending_relays_count": len(grouped),
        "pending_channels_count": sum(len(v) for v in grouped.values()),
        "by_relay": grouped,
        "boss_review_markdown": "\n".join(lines) if grouped else "No quarantined or sandbox channels pending review.",
    }

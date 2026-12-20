"""Scene-first Creative Director layer: Creative Brief, orthogonal blueprints, anti-homogenization guard, and L3 Blind Buyer-POV Critic protocol."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


BLUEPRINTS: dict[str, dict[str, Any]] = {
    "raw-proof": {
        "title": "Authentic Bench / QC Inspection Proof",
        "best_for": "1-to-1 buyer follow-up, RFQ detail verification, WhatsApp/email attachment",
        "recommended_channels": ["whatsapp_followup", "email_followup"],
        "visual_tone": "unpolished handheld workshop daylight, authentic factory proof",
        "default_audio_mode": "none",
        "allowed_audio_modes": ["none", "foley"],
        "forbid_tts": True,
        "default_overlay_style": "none",
        "min_motion_ratio": 0.85,
        "max_static_sec": 1.0,
        "prefer_real_footage": True,
    },
    "pain-compare": {
        "title": "3-Second Pain-Point vs Solution Contrast",
        "best_for": "Social thumb-stopper hook, functional durability or efficiency contrast",
        "recommended_channels": ["ig_reels", "tiktok", "shorts", "linkedin"],
        "visual_tone": "bright high-contrast practical test, fast decisive cuts",
        "default_audio_mode": "foley",
        "allowed_audio_modes": ["foley", "ambient", "none"],
        "forbid_tts": False,
        "default_overlay_style": "industrial",
        "min_motion_ratio": 0.80,
        "max_static_sec": 2.0,
        "prefer_real_footage": True,
    },
    "factory-hybrid": {
        "title": "AI Hero Bookends + Real Factory Floor Fast-Cut",
        "best_for": "Export credibility, OEM/factory-direct trust without generic corporate video feel",
        "recommended_channels": ["linkedin", "site_hero", "ig_reels", "email_followup"],
        "visual_tone": "crisp editorial product opening + real Chinese workshop/QC/packing cuts",
        "default_audio_mode": "ambient",
        "allowed_audio_modes": ["foley", "ambient", "none", "manager_vo"],
        "forbid_tts": False,
        "default_overlay_style": "industrial",
        "min_motion_ratio": 0.85,
        "max_static_sec": 2.0,
        "prefer_real_footage": True,
    },
    "tactile-unbox": {
        "title": "All-Motion Tactile Unboxing & Macro Detail Showcase",
        "best_for": "High-ticket B2B kits, microbrand bench sets, studio & academy bundles",
        "recommended_channels": ["site_hero", "linkedin", "ig_reels", "shorts"],
        "visual_tone": "editorial craft lighting, smooth 3-4 shot macro + hands-on unboxing, zero static slides",
        "default_audio_mode": "ambient",
        "allowed_audio_modes": ["ambient", "foley", "none"],
        "forbid_tts": True,
        "default_overlay_style": "minimal",
        "min_motion_ratio": 0.90,
        "max_static_sec": 0.5,
        "prefer_real_footage": False,
    },
    "private-label-morph": {
        "title": "Low-MOQ Private Label Customization Showcase",
        "best_for": "Winning private-label/OEM inquiries by showing 3 distinct buyer brand finishes rapidly",
        "recommended_channels": ["ig_reels", "linkedin", "site_hero"],
        "visual_tone": "clean studio transitions across laser-engraved, foil-stamped, and custom-sleeved variants",
        "default_audio_mode": "ambient",
        "allowed_audio_modes": ["ambient", "none", "foley"],
        "forbid_tts": False,
        "default_overlay_style": "minimal",
        "min_motion_ratio": 0.75,
        "max_static_sec": 2.2,
        "prefer_real_footage": False,
    },
    "explainer-kit": {
        "title": "Structured Kit / Product Explainer (20-40s)",
        "best_for": "Complex multi-part B2B bundles or software/hardware feature walkthroughs",
        "recommended_channels": ["site_hero", "linkedin", "software_demo", "youtube"],
        "visual_tone": "clear structured motion scenes paired with restrained business-manager narration",
        "default_audio_mode": "manager_vo",
        "allowed_audio_modes": ["manager_vo", "ambient", "foley"],
        "forbid_tts": False,
        "default_overlay_style": "minimal",
        "min_motion_ratio": 0.60,
        "max_static_sec": 3.5,
        "prefer_real_footage": False,
    },
}

CHANNEL_DEFAULTS: dict[str, dict[str, Any]] = {
    "whatsapp_followup": {
        "default_blueprint": "raw-proof",
        "default_ratio": "9:16",
        "min_motion_ratio": 0.80,
        "max_static_sec": 1.5,
        "forbid_tts": True,
    },
    "email_followup": {
        "default_blueprint": "raw-proof",
        "default_ratio": "16:9",
        "min_motion_ratio": 0.80,
        "max_static_sec": 2.0,
        "forbid_tts": True,
    },
    "ig_reels": {
        "default_blueprint": "pain-compare",
        "default_ratio": "9:16",
        "min_motion_ratio": 0.75,
        "max_static_sec": 2.5,
        "forbid_tts": False,
    },
    "tiktok": {
        "default_blueprint": "pain-compare",
        "default_ratio": "9:16",
        "min_motion_ratio": 0.75,
        "max_static_sec": 2.5,
        "forbid_tts": False,
    },
    "shorts": {
        "default_blueprint": "pain-compare",
        "default_ratio": "9:16",
        "min_motion_ratio": 0.75,
        "max_static_sec": 2.5,
        "forbid_tts": False,
    },
    "linkedin": {
        "default_blueprint": "factory-hybrid",
        "default_ratio": "16:9",
        "min_motion_ratio": 0.75,
        "max_static_sec": 2.5,
        "forbid_tts": False,
    },
    "site_hero": {
        "default_blueprint": "tactile-unbox",
        "default_ratio": "16:9",
        "min_motion_ratio": 0.75,
        "max_static_sec": 2.5,
        "forbid_tts": False,
    },
    "youtube": {
        "default_blueprint": "explainer-kit",
        "default_ratio": "16:9",
        "min_motion_ratio": 0.65,
        "max_static_sec": 3.5,
        "forbid_tts": False,
    },
    "software_demo": {
        "default_blueprint": "explainer-kit",
        "default_ratio": "16:9",
        "min_motion_ratio": 0.55,
        "max_static_sec": 4.0,
        "forbid_tts": False,
    },
}

CRITIC_RUBRIC = {
    "pass_threshold": 85,
    "max_auto_rewrite_loops": 2,
    "reviewer_rule": "Reviewer model MUST differ from author/generator model and evaluate blind from buyer POV without seeing author rationale.",
    "dimensions": [
        {
            "id": "anti_slideshow",
            "max_points": 25,
            "criteria": "Does it feel like living continuous footage rather than a narrated PowerPoint slideshow or static image zoom?",
        },
        {
            "id": "channel_buyer_fit",
            "max_points": 25,
            "criteria": "Does tone, pacing, and audio match the exact target buyer and channel (e.g., no luxury cinema filter on raw industrial QC clips; no broadcast TTS on WhatsApp follow-ups)?",
        },
        {
            "id": "authenticity",
            "max_points": 20,
            "criteria": "Does it feel real, physically accurate, and commercially trustworthy (no plastic AI look, fake sci-fi factory, or Western factory impersonating a Chinese plant)?",
        },
        {
            "id": "hook_offer_clarity",
            "max_points": 15,
            "criteria": "Watching muted for the first 3 seconds, is it immediately obvious what product/kit is offered and why a buyer should care?",
        },
        {
            "id": "cleanliness_sharpness",
            "max_points": 15,
            "criteria": "Sharpness, zero corner AI/platform watermarks, zero garbled text, and typography never obscures the product subject.",
        },
    ],
    "required_output_schema": {
        "verdict": "APPROVE | REJECT",
        "total_score": "0-100 integer",
        "scores": {
            "anti_slideshow": "0-25",
            "channel_buyer_fit": "0-25",
            "authenticity": "0-20",
            "hook_offer_clarity": "0-15",
            "cleanliness_sharpness": "0-15",
        },
        "failed_dims": ["list of weak dimensions"],
        "blocking_issues": ["specific concrete flaws seen in frames or L1 metrics"],
        "rewrite_actions": [
            "actionable instruction such as: switch_blueprint:factory-hybrid | drop_tts_use_foley | re_shoot_1080p | trim_blur_segment | strip_corner_badge"
        ],
    },
}


def check_channel_diversity(
    history_root: Path | None,
    *,
    channel: str,
    blueprint: str,
    visual_tone: str,
    current_workspace: Path,
    window: int = 2,
) -> dict[str, Any]:
    """Warn if the last N briefs on the same channel repeated the exact same blueprint + tone."""
    if history_root is None or not history_root.exists():
        return {"checked": False, "recent_same_channel": [], "diversity_warning": None}

    found: list[tuple[str, dict[str, Any]]] = []
    cur_resolved = current_workspace.resolve()
    for p in history_root.rglob("creative_brief.json"):
        if p.parent.resolve() == cur_resolved:
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if data.get("channel") == channel:
            found.append((str(data.get("created_at") or ""), data))

    found.sort(key=lambda x: x[0], reverse=True)
    recent = [item[1] for item in found[:window]]
    repeated = len(recent) >= window and all(r.get("blueprint") == blueprint for r in recent)
    alternatives = [
        name
        for name, spec in BLUEPRINTS.items()
        if name != blueprint and channel in spec.get("recommended_channels", [])
    ]
    if not alternatives:
        alternatives = [name for name in BLUEPRINTS if name != blueprint][:3]

    warning = None
    if repeated:
        warning = (
            f"Anti-homogenization guard: last {window} briefs on channel '{channel}' already used "
            f"blueprint '{blueprint}'. Consider rotating to one of: {alternatives}."
        )

    return {
        "checked": True,
        "recent_same_channel": [
            {"workspace": r.get("workspace"), "blueprint": r.get("blueprint"), "audio_mode": r.get("audio_mode")}
            for r in recent
        ],
        "diversity_warning": warning,
        "suggested_alternatives": alternatives if repeated else [],
    }


def create_creative_brief(
    workspace_dir: Path,
    *,
    audience: str,
    channel: str,
    goal: str,
    product_type: str = "",
    blueprint: str | None = None,
    visual_tone: str | None = None,
    audio_mode: str | None = None,
    overlay_style: str | None = None,
    history_root: Path | None = None,
) -> dict[str, Any]:
    if channel not in CHANNEL_DEFAULTS:
        raise ValueError(f"Unknown channel '{channel}'. Choices: {sorted(CHANNEL_DEFAULTS)}")
    ch_spec = CHANNEL_DEFAULTS[channel]
    bp_id = blueprint or ch_spec["default_blueprint"]
    if bp_id not in BLUEPRINTS:
        raise ValueError(f"Unknown blueprint '{bp_id}'. Choices: {sorted(BLUEPRINTS)}")
    bp = BLUEPRINTS[bp_id]

    eff_audio = audio_mode or bp["default_audio_mode"]
    eff_tone = visual_tone or bp["visual_tone"]
    eff_overlay = overlay_style or bp["default_overlay_style"]
    forbid_tts = bool(bp["forbid_tts"] or ch_spec["forbid_tts"])
    min_motion = max(float(bp["min_motion_ratio"]), float(ch_spec["min_motion_ratio"]))
    max_static = min(float(bp["max_static_sec"]), float(ch_spec["max_static_sec"]))

    warnings: list[str] = []
    if forbid_tts and eff_audio in {"tts_vo", "manager_vo"}:
        warnings.append(
            f"audio_mode='{eff_audio}' conflicts with forbid_tts on channel='{channel}'/blueprint='{bp_id}'; "
            f"prefer {bp['allowed_audio_modes']}."
        )

    diversity = check_channel_diversity(
        history_root,
        channel=channel,
        blueprint=bp_id,
        visual_tone=eff_tone,
        current_workspace=workspace_dir,
    )
    if diversity.get("diversity_warning"):
        warnings.append(diversity["diversity_warning"])

    brief = {
        "schema_version": 1,
        "workspace": workspace_dir.resolve().name,
        "created_at": _utc_now(),
        "audience": audience,
        "channel": channel,
        "goal": goal,
        "product_type": product_type,
        "blueprint": bp_id,
        "blueprint_title": bp["title"],
        "ratio": ch_spec["default_ratio"],
        "visual_tone": eff_tone,
        "audio_mode": eff_audio,
        "overlay_style": eff_overlay,
        "guardrails": {
            "min_motion_ratio": min_motion,
            "max_static_sec": max_static,
            "forbid_tts": forbid_tts,
            "prefer_real_footage": bool(bp["prefer_real_footage"]),
            "pass_threshold": CRITIC_RUBRIC["pass_threshold"],
            "max_auto_rewrite_loops": CRITIC_RUBRIC["max_auto_rewrite_loops"],
        },
        "diversity_check": diversity,
        "warnings": warnings,
    }
    workspace_dir.mkdir(parents=True, exist_ok=True)
    brief_path = workspace_dir / "creative_brief.json"
    brief_path.write_text(json.dumps(brief, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"brief_path": str(brief_path), "brief": brief}


def load_brief(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def prepare_critic_packet(
    workspace_dir: Path,
    *,
    video_path: Path,
    l1_report: dict[str, Any],
    brief_path: Path | None = None,
    loop_index: int = 1,
) -> dict[str, Any]:
    ws = workspace_dir.resolve()
    bp = brief_path or (ws / "creative_brief.json")
    brief = load_brief(bp) if bp.exists() else None
    packet = {
        "schema_version": 1,
        "created_at": _utc_now(),
        "workspace": ws.name,
        "video_path": str(video_path.resolve()),
        "contact_sheet_path": l1_report.get("contact_sheet_path"),
        "loop_index": loop_index,
        "max_auto_rewrite_loops": CRITIC_RUBRIC["max_auto_rewrite_loops"],
        "creative_brief": brief,
        "l1_deterministic_audit": l1_report,
        "critic_rubric": CRITIC_RUBRIC,
        "blind_review_prompt": (
            "You are a skeptical overseas B2B buyer and creative director conducting a BLIND audit. "
            "Inspect the contact sheet image and the L1 metrics strictly against the creative_brief. "
            "Do NOT reward technical polish if the video looks like a PowerPoint slideshow, feels AI-plastic, "
            "or mismatches the buyer/channel tone. Return ONLY valid JSON matching critic_rubric.required_output_schema."
        ),
    }
    out_path = ws / "candidates" / f"critic_packet_{video_path.stem}_r{loop_index}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(packet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"packet_path": str(out_path), "packet": packet}


def record_critic_verdict(
    workspace_dir: Path,
    *,
    video_path: Path,
    reviewer_model: str,
    total_score: int,
    verdict: str | None = None,
    scores: dict[str, int] | None = None,
    failed_dims: list[str] | None = None,
    blocking_issues: list[str] | None = None,
    rewrite_actions: list[str] | None = None,
    loop_index: int = 1,
) -> dict[str, Any]:
    ws = workspace_dir.resolve()
    threshold = CRITIC_RUBRIC["pass_threshold"]
    max_loops = CRITIC_RUBRIC["max_auto_rewrite_loops"]
    eff_verdict = (verdict or ("APPROVE" if total_score >= threshold else "REJECT")).upper()
    if total_score < threshold:
        eff_verdict = "REJECT"

    if eff_verdict == "APPROVE":
        next_step = "release_to_deliverables"
    elif loop_index < max_loops:
        next_step = "auto_rewrite_required"
    else:
        next_step = "escalate_to_owner_handoff"

    record = {
        "recorded_at": _utc_now(),
        "video_path": str(video_path.resolve()),
        "reviewer_model": reviewer_model,
        "loop_index": loop_index,
        "total_score": total_score,
        "pass_threshold": threshold,
        "verdict": eff_verdict,
        "scores": scores or {},
        "failed_dims": failed_dims or [],
        "blocking_issues": blocking_issues or [],
        "rewrite_actions": rewrite_actions or [],
        "next_step": next_step,
    }
    log_path = ws / "candidates" / "critic_reviews.json"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    history = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
    history.append(record)
    log_path.write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"review_log_path": str(log_path), "review": record}

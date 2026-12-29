"""Layer-3 automated cross-model Blind Vision Critic calling Magpie HTTP Gateway with strict JSON Schema validation."""

from __future__ import annotations

import base64
import io
import json
import re
from pathlib import Path
from typing import Any, Callable

import httpx
from PIL import Image

from media_forge_pkg.config import ForgeConfig
from media_forge_pkg.db import GlobalLedger

RUBRICS: dict[str, dict[str, Any]] = {
    "product-photo": {
        "pass_threshold": 85,
        "dims": {
            "geometry_fidelity": 30,
            "brand_clean_no_garble": 25,
            "material_lighting_realism": 20,
            "composition_restraint": 15,
            "origin_authenticity": 10,
        },
        "instruction": "Evaluate as a skeptical B2B industrial buyer. Check exact hole/part counts, zero counterfeit/3M/WUTA logos or garbled text, realistic daylight material finish, clean catalog framing, and authentic Chinese supply context.",
    },
    "catalog-white-bg": {
        "pass_threshold": 85,
        "dims": {
            "geometry_fidelity": 30,
            "brand_clean_no_garble": 25,
            "material_lighting_realism": 20,
            "composition_restraint": 15,
            "origin_authenticity": 10,
        },
        "instruction": "Evaluate as a clean B2B studio/white-background catalog shot. Require crisp isolated geometry, pure bright background without clutter, zero watermarks or garbled text, accurate metal/polymer finish, and professional B2B product presentation.",
    },
    "workshop-real": {
        "pass_threshold": 85,
        "dims": {
            "geometry_fidelity": 30,
            "brand_clean_no_garble": 25,
            "material_lighting_realism": 20,
            "workshop_authenticity": 15,
            "inspection_clarity": 10,
        },
        "instruction": "Evaluate as an authentic Chinese factory workshop or QC bench reference photo for a B2B buyer. Do NOT penalize authentic factory racks, workbenches, calipers, cartons, or workshop lighting as clutter; reward real industrial texture, clear visibility of the key component/shaft/finish, and zero watermarks, promo banners, or garbled text.",
    },
    "buyer-visual-fit": {
        "pass_threshold": 85,
        "dims": {
            "visual_appearance_match": 30,
            "geometry_structure_fit": 30,
            "use_case_plausibility": 20,
            "cleanliness_and_b2b_trust": 20,
        },
        "instruction": (
            "Evaluate side-by-side visual and structural fitment for B2B sourcing: LEFT tiles show the BUYER'S actual equipment/product; "
            "RIGHT tiles show OUR CANDIDATE reference photo to send to that buyer. "
            "Strictly REJECT (score < 70) if the color/density/class visibly clashes (e.g., sending a white sparse brush for a black high-density brush machine, or wrong form factor/material), "
            "or if the candidate has watermarks, third-party competitor logos, or amateur collage flaws. "
            "Note: authentic factory workshop/bench photos showing real parts are acceptable B2B proof—do NOT reject a visually matching component solely because it sits on a real factory bench or rack without studio backdrop. "
            "APPROVE (>= 85) when a skeptical buyer engineer would recognize the candidate as a plausible, clean OEM-grade match for their equipment."
        ),
    },
    "industrial-demo": {
        "pass_threshold": 85,
        "dims": {
            "physical_rigidity_hands": 30,
            "functional_clarity_no_drift": 30,
            "first_frame_sharpness": 20,
            "clean_no_badge_or_garble": 20,
        },
        "instruction": "Evaluate this industrial product demonstration contact sheet. Penalize morphing tools, wobbling ruler markings, extra pedals/parts, plastic AI lighting, or corner watermarks.",
    },
    "social-clip": {
        "pass_threshold": 85,
        "dims": {
            "anti_slideshow": 25,
            "channel_buyer_fit": 25,
            "authenticity": 20,
            "hook_offer_clarity": 15,
            "cleanliness_sharpness": 15,
        },
        "instruction": "Evaluate as an overseas buyer scrolling muted. Reject static PowerPoint feel, robotic tone mismatch, plastic AI sheen, or unclear first-3-second product hook.",
    },
}

VALID_ROOT_CAUSES = {
    "NONE",
    "PROMPT_OR_COMPOSITION",
    "MODEL_WEAKNESS",
    "WEAK_ANCHOR",
    "AI_PHYSICS_BOUNDARY",
}


def _model_family(model_id: str) -> str:
    low = model_id.lower()
    for fam, keys in (
        ("gemini", ("gemini", "nano-banana", "banana")),
        ("openai", ("gpt", "dall-e", "sora")),
        ("claude", ("claude",)),
        ("deepseek", ("deepseek",)),
        ("grok", ("grok",)),
        ("kling", ("kling",)),
        ("seedance", ("seedance",)),
    ):
        if any(k in low for k in keys):
            return fam
    return low.split("/", 1)[0]


def pick_reviewer_models(configured_models: list[str], *, author_model: str = "") -> list[str]:
    """Enforce cross-model independence: prioritize reviewer models from a different family than the generator."""
    author_fam = _model_family(author_model) if author_model else ""
    different = [m for m in configured_models if not author_fam or _model_family(m) != author_fam]
    return different or list(configured_models)


def _encode_jpeg_data_uri(path: Path, max_edge: int = 1280) -> str:
    with Image.open(path) as im:
        rgb = im.convert("RGB")
        if max(rgb.size) > max_edge:
            rgb.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=84, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _parse_json_strict(text: str) -> dict[str, Any]:
    s = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, flags=re.S)
    if m:
        s = m.group(1)
    else:
        start, end = s.find("{"), s.rfind("}")
        if start != -1 and end > start:
            s = s[start : end + 1]
    obj = json.loads(s)
    if not isinstance(obj, dict):
        raise ValueError("Critic output must be a JSON object")
    return obj


def validate_critic_verdict(raw: dict[str, Any], *, rubric_id: str) -> dict[str, Any]:
    rubric = RUBRICS.get(rubric_id, RUBRICS["product-photo"])
    expected_dims = rubric["dims"]
    scores = raw.get("scores")
    if not isinstance(scores, dict) or not scores:
        raise ValueError("Critic rejected: empty or missing per-dimension 'scores' dict")
    clean_scores: dict[str, int] = {}
    for dim, max_pt in expected_dims.items():
        if dim not in scores:
            raise ValueError(f"Critic missing required dimension '{dim}'")
        val = int(scores[dim])
        clean_scores[dim] = max(0, min(max_pt, val))

    total = int(raw.get("total_score") if raw.get("total_score") is not None else sum(clean_scores.values()))
    total = max(0, min(100, total))
    threshold = int(rubric["pass_threshold"])
    verdict = "APPROVE" if total >= threshold else "REJECT"
    rc = str(raw.get("root_cause") or ("NONE" if verdict == "APPROVE" else "PROMPT_OR_COMPOSITION")).upper()
    if rc not in VALID_ROOT_CAUSES or (verdict == "REJECT" and rc == "NONE"):
        rc = "PROMPT_OR_COMPOSITION" if verdict == "REJECT" else "NONE"
    rec_act = str(raw.get("recommended_action") or "").strip()
    if verdict == "REJECT" and (not rec_act or rec_act.lower() == "approve"):
        rec_act = "rewrite_prompt"
    elif verdict == "APPROVE" and not rec_act:
        rec_act = "approve"

    return {
        "rubric": rubric_id,
        "total_score": total,
        "pass_threshold": threshold,
        "verdict": verdict,
        "scores": clean_scores,
        "root_cause": rc,
        "blocking_issues": [str(x) for x in (raw.get("blocking_issues") or [])][:6],
        "prompt_patch": str(raw.get("prompt_patch") or "").strip(),
        "recommended_action": rec_act,
    }


def _call_gateway_vision(gateway_url: str, model: str, prompt: str, images: list[Path], timeout_sec: float = 90.0) -> str:
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for img in images:
        if img.exists():
            content.append({"type": "image_url", "image_url": {"url": _encode_jpeg_data_uri(img)}})
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.1,
        "stream": False,
    }
    with httpx.Client(timeout=timeout_sec) as client:
        r = client.post(f"{gateway_url.rstrip('/')}/v1/chat/completions", json=payload)
        if r.status_code >= 400:
            raise RuntimeError(f"Gateway critic HTTP {r.status_code} ({model}): {r.text[:220]}")
        body = r.json()
    msg = ((body.get("choices") or [{}])[0].get("message") or {})
    return str(msg.get("content") or "")


def run_blind_critic(
    cfg: ForgeConfig,
    ledger: GlobalLedger | None,
    *,
    visual_sheet: Path,
    rubric_id: str = "product-photo",
    author_model: str = "",
    context_summary: str = "",
    style_emphasis: str = "",
    golden_refs: list[Path] | None = None,
    l1_report: dict[str, Any] | None = None,
    critic_fn: Callable[[str, str, list[Path]], str] | None = None,
) -> dict[str, Any]:
    """Execute automated cross-model Blind Vision Critic over Magpie HTTP Gateway with strict schema checks."""
    ccfg = cfg.critic_config
    rubric = RUBRICS.get(rubric_id, RUBRICS["product-photo"])
    models = pick_reviewer_models(list(ccfg.get("models") or ["group/deepseek-v4.1-flash"]), author_model=author_model)
    images = [visual_sheet] + [p for p in (golden_refs or [])[:2] if p.exists()]

    prompt = (
        f"You are an independent blind visual QA critic. {rubric['instruction']}\n"
        f"Context: {context_summary or 'B2B commercial visual asset'}\n"
        + (f"Brand Style Anchor: {style_emphasis}\n" if style_emphasis else "")
        + (f"L1 Technical Metrics: {json.dumps(l1_report, ensure_ascii=False)[:600]}\n" if l1_report else "")
        + "Return ONLY a valid JSON object matching this exact schema (no markdown commentary):\n"
        + json.dumps({
            "total_score": "0-100 int",
            "verdict": "APPROVE or REJECT",
            "scores": {k: f"0-{v} int" for k, v in rubric["dims"].items()},
            "root_cause": "NONE | PROMPT_OR_COMPOSITION | MODEL_WEAKNESS | WEAK_ANCHOR | AI_PHYSICS_BOUNDARY",
            "blocking_issues": ["specific concrete flaws seen"],
            "prompt_patch": "concrete prompt fix if REJECT else empty string",
            "recommended_action": "approve | rewrite_prompt | switch_model | re_anchor | escalate_real_shoot",
        }, ensure_ascii=False)
    )

    errors: list[str] = []
    for model in models:
        try:
            raw_text = critic_fn(model, prompt, images) if critic_fn else _call_gateway_vision(str(ccfg["gateway_url"]), model, prompt, images)
            parsed = _parse_json_strict(raw_text)
            validated = validate_critic_verdict(parsed, rubric_id=rubric_id)
            validated["reviewer_model"] = model
            if ledger is not None:
                ledger.record_usage(
                    channel_id=f"critic:{model}", relay_id="magpie-critic", kind="critic", status="ok",
                    est_cost_cny=0.0, project=cfg.project_name, l3_score=validated["total_score"],
                )
            return validated
        except Exception as exc:
            errors.append(f"{model}: {str(exc)[:160]}")

    raise RuntimeError(f"All blind critic models failed schema validation: {errors}")


def run_tournament_pick(
    cfg: ForgeConfig,
    *,
    tournament_sheet: Path,
    candidate_labels: list[str],
    goal: str = "",
    style_emphasis: str = "",
    critic_fn: Callable[[str, str, list[Path]], str] | None = None,
) -> dict[str, Any]:
    """Compare 2-3 flagship candidates side-by-side and pick the winner."""
    ccfg = cfg.critic_config
    models = list(ccfg.get("models") or ["group/deepseek-v4.1-flash"])
    prompt = (
        f"Compare the candidates labeled {candidate_labels} side-by-side for: {goal or 'commercial hero shot'}.\n"
        + (f"Style baseline: {style_emphasis}\n" if style_emphasis else "")
        + "Pick the single highest-fidelity, cleanest, most realistic candidate. Return ONLY JSON: "
        + '{"winner": "<exact label>", "ranking": ["best", ...], "reason": "<1 sentence>"}'
    )
    for model in models:
        try:
            raw = critic_fn(model, prompt, [tournament_sheet]) if critic_fn else _call_gateway_vision(str(ccfg["gateway_url"]), model, prompt, [tournament_sheet])
            parsed = _parse_json_strict(raw)
            winner = str(parsed.get("winner") or "")
            if winner in candidate_labels:
                return {"winner": winner, "ranking": parsed.get("ranking") or candidate_labels, "reason": str(parsed.get("reason") or ""), "reviewer_model": model}
        except Exception:
            continue
    return {"winner": candidate_labels[0], "ranking": candidate_labels, "reason": "fallback_first_candidate", "reviewer_model": "fallback"}

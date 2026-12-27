"""Root-cause autonomous recovery ladder (Prompt patch -> Model family switch -> Re-anchor -> Physics stop-loss)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class RecoveryPlan:
    should_retry: bool
    strategy: str  # "approved" | "rewrite_prompt" | "switch_model_family" | "re_anchor" | "escalate_real_or_cad"
    next_prompt: str
    exclude_families: set[str] = field(default_factory=set)
    escalation_card: dict[str, Any] | None = None
    lesson_to_record: dict[str, str] | None = None


def plan_recovery(
    *,
    prompt: str,
    verdict: dict[str, Any],
    author_family: str,
    loop_idx: int,
    max_auto_fix: int = 2,
    prior_excluded_families: set[str] | None = None,
) -> RecoveryPlan:
    """Translate an L3 blind critic verdict into a concrete autonomous next action."""
    excluded = set(prior_excluded_families or set())
    if verdict.get("verdict") == "APPROVE":
        return RecoveryPlan(should_retry=False, strategy="approved", next_prompt=prompt, exclude_families=excluded)

    root_cause = str(verdict.get("root_cause") or "PROMPT_OR_COMPOSITION").upper()
    issues = verdict.get("blocking_issues") or []
    patch = str(verdict.get("prompt_patch") or "").strip()

    # 1. Immediate stop-loss on AI physics boundary (never burn money retrying what AI cannot physically render)
    if root_cause == "AI_PHYSICS_BOUNDARY":
        return RecoveryPlan(
            should_retry=False,
            strategy="escalate_real_or_cad",
            next_prompt=prompt,
            exclude_families=excluded,
            escalation_card={
                "reason": "AI_PHYSICS_BOUNDARY",
                "blocking_issues": issues,
                "deterministic_alternative": "Use `cad-forge` (3D/dimensioned drawing) or `mf render-html` for precise measurements/tables.",
                "real_shoot_card": [
                    "1. Place the physical sample on a clean matte daylight workbench with fixed phone tripod.",
                    f"2. Record one steady 6-8 second clip directly showing the detail AI failed on: {'; '.join(issues[:2]) or 'exact physical fitment'}.",
                    "3. Run `mf real-prep <clip> --silent --poster` to package and auto-sync into the asset ledger.",
                ],
            },
            lesson_to_record={
                "category": "ai_boundary",
                "model_family": author_family,
                "symptom": "; ".join(issues[:2]) or "physics boundary hit",
                "fix_rule": "Route directly to real-prep / cad-forge / render-html instead of AI generation.",
            },
        )

    # 2. Loop ceiling reached -> escalate cleanly
    if loop_idx > max_auto_fix:
        return RecoveryPlan(
            should_retry=False,
            strategy="escalate_real_or_cad",
            next_prompt=prompt,
            exclude_families=excluded,
            escalation_card={
                "reason": f"max_auto_fix_reached ({max_auto_fix})",
                "last_score": verdict.get("total_score"),
                "blocking_issues": issues,
                "real_shoot_card": [
                    "Review the side-by-side comparison sheet to either approve the best candidate, supply a cleaner reference photo, or film a 6-second real sample clip.",
                ],
            },
        )

    patched_prompt = f"{prompt.rstrip('.')}. Mandatory fix: {patch}" if patch else (
        f"{prompt.rstrip('.')}. Strictly avoid: {'; '.join(issues[:3])}" if issues else prompt
    )

    # 3. Model weakness -> force switch to a DIFFERENT model family!
    if root_cause == "MODEL_WEAKNESS":
        if author_family:
            excluded.add(author_family)
        return RecoveryPlan(
            should_retry=True,
            strategy="switch_model_family",
            next_prompt=patched_prompt,
            exclude_families=excluded,
            lesson_to_record={
                "category": "model_weakness",
                "model_family": author_family,
                "symptom": "; ".join(issues[:2]) or "geometry or hand weakness",
                "fix_rule": f"Switch away from {author_family}; {patch or 'enforce rigid geometry'}",
            },
        )

    # 4. Weak anchor -> signal pipeline to re-anchor reference frame first
    if root_cause == "WEAK_ANCHOR":
        return RecoveryPlan(
            should_retry=True,
            strategy="re_anchor",
            next_prompt=patched_prompt,
            exclude_families=excluded,
        )

    # 5. Default: prompt/composition rewrite on same or next best model
    return RecoveryPlan(
        should_retry=True,
        strategy="rewrite_prompt",
        next_prompt=patched_prompt,
        exclude_families=excluded,
        lesson_to_record={
            "category": "prompt_fix",
            "model_family": author_family,
            "symptom": "; ".join(issues[:2]) or "composition/lighting mismatch",
            "fix_rule": patch or "tighten visual brief",
        } if patch else None,
    )

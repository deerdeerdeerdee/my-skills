"""5-axis composable traits (fidelity, style, motion_audio, consistency, delivery) + optional recipe shortcuts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VALID_FIDELITY = {"real_only", "real_clean", "grounded_edit", "concept", "deterministic"}
VALID_MOTION_AUDIO = {"none", "silent_bench", "raw_handheld", "dynamic_social", "narrated"}
VALID_CONSISTENCY = {"standalone", "anchor_chain", "multi_ref"}

BUILTIN_RECIPES: dict[str, dict[str, Any]] = {
    "site.product_kit": {
        "fidelity": "grounded_edit",
        "style": "clean-white-catalog",
        "motion_audio": "none",
        "consistency": "anchor_chain",
        "tier": "flagship",
        "delivery": {"ratio": "1:1", "pack_preset": "webp-1500kb", "poster": False, "origin_type": "ai_derived"},
    },
    "site.bench_demo": {
        "fidelity": "grounded_edit",
        "style": "raw-workshop",
        "motion_audio": "silent_bench",
        "consistency": "anchor_chain",
        "tier": "flagship",
        "delivery": {"ratio": "16:9", "pack_preset": "web-mp4-silent", "poster": True, "origin_type": "ai_derived"},
    },
    "spec.technical": {
        "fidelity": "deterministic",
        "style": "clean-white-catalog",
        "motion_audio": "none",
        "consistency": "standalone",
        "tier": "standard",
        "delivery": {"ratio": "16:9", "pack_preset": "webp-1500kb", "poster": False, "origin_type": "ai_concept"},
    },
    "rfq.one_pager": {
        "fidelity": "real_clean",
        "style": "raw-workshop",
        "motion_audio": "none",
        "consistency": "standalone",
        "tier": "standard",
        "delivery": {"ratio": "original", "pack_preset": "webp-1500kb", "poster": False, "origin_type": "ai_cleaned"},
    },
    "outreach.raw_proof": {
        "fidelity": "real_only",
        "style": "raw-workshop",
        "motion_audio": "raw_handheld",
        "consistency": "standalone",
        "tier": "standard",
        "delivery": {"ratio": "9:16", "pack_preset": "web-mp4-social", "poster": True, "origin_type": "real_cropped"},
    },
    "social.card_carousel": {
        "fidelity": "grounded_edit",
        "style": "clean-white-catalog",
        "motion_audio": "none",
        "consistency": "anchor_chain",
        "tier": "standard",
        "delivery": {"ratio": "3:4", "pack_preset": "ig-3x4", "poster": False, "origin_type": "ai_derived"},
    },
    "social.short_video": {
        "fidelity": "grounded_edit",
        "style": "raw-workshop",
        "motion_audio": "dynamic_social",
        "consistency": "anchor_chain",
        "tier": "flagship",
        "delivery": {"ratio": "9:16", "pack_preset": "web-mp4-social", "poster": True, "origin_type": "ai_derived"},
    },
    "oem.private_label": {
        "fidelity": "grounded_edit",
        "style": "clean-white-catalog",
        "motion_audio": "none",
        "consistency": "multi_ref",
        "tier": "flagship",
        "delivery": {"ratio": "4:3", "pack_preset": "webp-1500kb", "poster": False, "origin_type": "ai_derived"},
    },
    "dev.hero": {
        "fidelity": "concept",
        "style": "saas-dark-glass",
        "motion_audio": "none",
        "consistency": "standalone",
        "tier": "flagship",
        "delivery": {"ratio": "16:9", "pack_preset": "hero-16x9", "poster": False, "origin_type": "ai_concept"},
    },
    "dev.demo": {
        "fidelity": "concept",
        "style": "saas-dark-glass",
        "motion_audio": "narrated",
        "consistency": "anchor_chain",
        "tier": "standard",
        "delivery": {"ratio": "16:9", "pack_preset": "web-mp4-social", "poster": True, "origin_type": "ai_concept"},
    },
}


@dataclass
class ResolvedTraits:
    fidelity: str = "grounded_edit"
    style: str = ""
    motion_audio: str = "none"
    consistency: str = "standalone"
    tier: str = "standard"  # "standard" | "flagship"
    delivery: dict[str, Any] = field(default_factory=lambda: {"ratio": "original", "pack_preset": "webp-1500kb", "poster": False, "origin_type": "ai_concept"})
    recipe_id: str | None = None

    def default_slot(self, kind: str) -> str:
        if kind == "video":
            return "vid.cinema" if self.tier == "flagship" else "vid.i2v"
        return "img.hero" if self.tier == "flagship" or self.fidelity in ("real_clean", "grounded_edit") else "img.batch"

    def default_rubric(self, kind: str) -> str:
        if kind == "image":
            return "product-photo"
        if self.motion_audio in ("dynamic_social", "narrated"):
            return "social-clip"
        return "industrial-demo"

    def default_origin_type(self) -> str:
        explicit = self.delivery.get("origin_type")
        if explicit:
            return str(explicit)
        return {
            "real_only": "real_cropped",
            "real_clean": "ai_cleaned",
            "grounded_edit": "ai_derived",
            "concept": "ai_concept",
            "deterministic": "ai_concept",
        }.get(self.fidelity, "ai_concept")

    def to_dict(self) -> dict[str, Any]:
        return {
            "recipe_id": self.recipe_id,
            "fidelity": self.fidelity,
            "style": self.style,
            "motion_audio": self.motion_audio,
            "consistency": self.consistency,
            "tier": self.tier,
            "delivery": dict(self.delivery),
        }


def resolve_traits(
    *,
    kind: str,
    recipe: str | None = None,
    project_recipes: dict[str, dict[str, Any]] | None = None,
    default_style: str = "",
    fidelity: str | None = None,
    style: str | None = None,
    motion_audio: str | None = None,
    consistency: str | None = None,
    tier: str | None = None,
    ratio: str | None = None,
    pack_preset: str | None = None,
    poster: bool | None = None,
    origin_type: str | None = None,
) -> ResolvedTraits:
    """Resolve optional recipe shortcut + arbitrary per-axis overrides into 5 orthogonal traits."""
    all_recipes = {**BUILTIN_RECIPES, **(project_recipes or {})}
    base = dict(all_recipes.get(recipe, {})) if recipe else {}
    deliv = dict(base.get("delivery") or {})

    eff_fid = fidelity or str(base.get("fidelity") or "grounded_edit")
    if eff_fid not in VALID_FIDELITY:
        raise ValueError(f"Invalid fidelity '{eff_fid}'. Choices: {sorted(VALID_FIDELITY)}")

    eff_ma = motion_audio or str(base.get("motion_audio") or ("silent_bench" if kind == "video" else "none"))
    if eff_ma not in VALID_MOTION_AUDIO:
        raise ValueError(f"Invalid motion_audio '{eff_ma}'. Choices: {sorted(VALID_MOTION_AUDIO)}")

    eff_cons = consistency or str(base.get("consistency") or "standalone")
    if eff_cons not in VALID_CONSISTENCY:
        raise ValueError(f"Invalid consistency '{eff_cons}'. Choices: {sorted(VALID_CONSISTENCY)}")

    eff_style = style if style is not None else str(base.get("style") or default_style or "")
    eff_tier = tier or str(base.get("tier") or "standard")

    if ratio is not None:
        deliv["ratio"] = ratio
    else:
        deliv.setdefault("ratio", "16:9" if kind == "video" else "original")
    if pack_preset is not None:
        deliv["pack_preset"] = pack_preset
    else:
        deliv.setdefault("pack_preset", "web-mp4-silent" if kind == "video" else "webp-1500kb")
    if poster is not None:
        deliv["poster"] = poster
    else:
        deliv.setdefault("poster", kind == "video")
    if origin_type is not None:
        deliv["origin_type"] = origin_type

    return ResolvedTraits(
        fidelity=eff_fid, style=eff_style, motion_audio=eff_ma,
        consistency=eff_cons, tier=eff_tier, delivery=deliv, recipe_id=recipe,
    )

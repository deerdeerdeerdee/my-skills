"""Capability-aware dynamic router, profile policies, and wall-clock deadline budgets."""
from __future__ import annotations

import time
from typing import Any

from .query_analyzer import QueryFeatures, VALID_PROFILES
from .registry import COST_POOL_ORDER, ChannelRegistry, ChannelSpec


class DeadlineBudget:
    """Enforces a strict total wall-clock ceiling across multi-layer fallback cascades."""

    def __init__(self, max_wait_s: float) -> None:
        self.max_wait_s = max(1.0, float(max_wait_s))
        self._start = time.monotonic()
        self._deadline = self._start + self.max_wait_s

    def elapsed_s(self) -> float:
        return max(0.0, time.monotonic() - self._start)

    def remaining_s(self) -> float:
        return max(0.0, self._deadline - time.monotonic())

    def expired(self, *, min_usable_s: float = 0.5) -> bool:
        return self.remaining_s() < min_usable_s

    def layer_timeout(self, default_timeout_s: float, *, cap_s: float | None = None) -> float:
        rem = self.remaining_s()
        target = float(default_timeout_s)
        if cap_s is not None:
            target = min(target, float(cap_s))
        return max(1.0, min(target, rem))


def resolve_profile(config: dict[str, Any], profile: str = "balanced") -> tuple[str, dict[str, Any]]:
    safe_prof = str(profile or "balanced").strip().lower()
    if safe_prof not in VALID_PROFILES:
        safe_prof = "balanced"
    profiles = config.get("profiles") or {}
    prof_cfg = dict(profiles.get(safe_prof) or profiles.get("balanced") or {})
    return safe_prof, prof_cfg


def _has_usable_credentials(spec: ChannelSpec, creds: dict[str, str]) -> bool:
    if not spec.auth_env or spec.auth_optional:
        return True
    return bool(str(creds.get(spec.auth_env) or "").strip())


def plan_search_route(
    features: QueryFeatures,
    *,
    config: dict[str, Any],
    registry: ChannelRegistry,
    creds: dict[str, str],
    profile: str = "balanced",
) -> tuple[list[str], list[dict[str, Any]]]:
    """Build capability-filtered, lifecycle-aware search route plus transparent skip reasons."""
    safe_prof, prof_cfg = resolve_profile(config, profile)
    allow_metered = bool(prof_cfg.get("allow_metered_fallback", True))

    routes_cfg = config.get("search_routes") or {}
    base_route = list(routes_cfg.get(features.intent) or routes_cfg.get("general") or ["keenable", "tavily", "firecrawl_search", "deepseek"])

    # Automatically append any user-configured active/probation search channel matching this category
    extra_candidates: list[ChannelSpec] = []
    for spec in registry.all_channels(kind="search", include_retired=False):
        if spec.id in base_route:
            continue
        if spec.status not in ("active", "probation"):
            continue
        cats = spec.capabilities.get("categories") or []
        if features.intent in cats or "general" in cats:
            extra_candidates.append(spec)
    extra_candidates.sort(key=lambda c: (COST_POOL_ORDER.get(c.cost_pool, 9), -c.priority_weight, c.id))
    candidate_ids = base_route + [c.id for c in extra_candidates]

    selected: list[str] = []
    skipped: list[dict[str, Any]] = []

    for cid in candidate_ids:
        spec = registry.get(cid)
        if spec is None:
            # Allow unknown custom provider ids if explicitly placed in config
            selected.append(cid)
            continue
        if spec.status in ("retired", "drained"):
            skipped.append({"provider": cid, "skipped": f"status_{spec.status}"})
            continue
        if not _has_usable_credentials(spec, creds):
            skipped.append({"provider": cid, "skipped": "missing_key"})
            continue
        # Hard capability checks
        if features.is_dork and spec.capabilities.get("supports_dork") is False:
            skipped.append({"provider": cid, "skipped": "capability_no_dork"})
            continue
        if features.intent == "zh_supply" and spec.capabilities.get("supports_zh") is False:
            skipped.append({"provider": cid, "skipped": "capability_no_zh"})
            continue
        if features.intent == "lookalike" and cid.startswith("exa") and spec.capabilities.get("supports_semantic") is False:
            skipped.append({"provider": cid, "skipped": "capability_no_semantic"})
            continue
        if safe_prof == "fast" and (not allow_metered) and spec.is_metered and features.intent != "zh_supply":
            skipped.append({"provider": cid, "skipped": "profile_fast_skip_metered"})
            continue
        selected.append(cid)

    # When caller requests an explicit market for company_verify/google_serp and a market-capable free channel is ready,
    # keep cost-pool discipline while surfacing market support cleanly (no surprise paid burn).
    return selected, skipped


def plan_fetch_route(
    mode: str,
    *,
    config: dict[str, Any],
    registry: ChannelRegistry,
    creds: dict[str, str],
    profile: str = "balanced",
) -> tuple[list[str], list[dict[str, Any]]]:
    """Build profile-governed fetch route filtering out retired/drained/unconfigured channels."""
    _, prof_cfg = resolve_profile(config, profile)
    prof_routes = prof_cfg.get("fetch_routes") if isinstance(prof_cfg.get("fetch_routes"), dict) else {}
    default_routes = config.get("fetch_routes") or {}
    base_route = list(
        prof_routes.get(mode)
        or default_routes.get(mode)
        or prof_routes.get("auto")
        or default_routes.get("auto")
        or ["python_l1", "jina_l2", "keenable_fetch", "brightdata_fetch", "firecrawl_scrape"]
    )

    selected: list[str] = []
    skipped: list[dict[str, Any]] = []
    for cid in base_route:
        spec = registry.get(cid)
        if spec is None:
            selected.append(cid)
            continue
        if spec.status in ("retired", "drained"):
            skipped.append({"provider": cid, "skipped": f"status_{spec.status}"})
            continue
        if not _has_usable_credentials(spec, creds):
            skipped.append({"provider": cid, "skipped": "missing_key"})
            continue
        selected.append(cid)
    return selected, skipped

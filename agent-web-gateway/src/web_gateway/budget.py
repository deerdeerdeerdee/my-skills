"""Unified provider budgets (5 reset policies + delta-safe calibration) and 4-class error attribution."""
from __future__ import annotations

from typing import Any

from .registry import ChannelRegistry

# Legacy static maps retained for backwards compatibility when callers omit registry
PROVIDER_FAMILY: dict[str, str] = {
    "keenable": "keenable",
    "keenable_fetch": "keenable",
    "langsearch": "langsearch",
    "serper": "serper",
    "jina_search": "jina_search",
    "bocha": "bocha",
    "tavily": "tavily",
    "exa": "exa",
    "exa_similar": "exa",
    "brightdata_fetch": "brightdata",
    "deepseek": "deepseek",
    "deepseek_fetch": "deepseek",
    "firecrawl_search": "firecrawl",
    "firecrawl_scrape": "firecrawl",
    "firecrawl_map": "firecrawl",
    "firecrawl_branding": "firecrawl",
}

FAMILY_PROVIDERS: dict[str, tuple[str, ...]] = {
    "keenable": ("keenable", "keenable_fetch"),
    "langsearch": ("langsearch",),
    "serper": ("serper",),
    "jina_search": ("jina_search",),
    "bocha": ("bocha",),
    "tavily": ("tavily",),
    "exa": ("exa", "exa_similar"),
    "brightdata": ("brightdata_fetch",),
    "deepseek": ("deepseek", "deepseek_fetch"),
    "firecrawl": ("firecrawl_search", "firecrawl_scrape", "firecrawl_map", "firecrawl_branding"),
}

_QUOTA_ERROR_MARKERS = (
    "quota",
    "credit",
    "insufficient balance",
    "insufficient_quota",
    "insufficient_credits",
    "usage limit",
    "plan limit",
    "exceeded your",
    "monthly limit",
    "daily limit",
    "payment required",
    "out of credits",
)

_DNS_DEAD_MARKERS = (
    "getaddrinfo failed",
    "name or service not known",
    "nodename nor servname",
    "no address associated with hostname",
    "could not be resolved",
    "doesn't resolve",
    "err_name_not_resolved",
    "could not resolve host",
    "nxdomain",
)

_TARGET_FETCH_ERROR_MARKERS = (
    "binary_content_skipped",
    "pdf_content_not_allowed",
    "ssrf_blocked",
    "redirect blocked",
    "quality_rejected",
    "garbled_binary",
    "page timed out",
    "did not load within",
    "the page is likely blocked",
    "empty markdown",
    "empty content",
    "empty branding payload",
    "empty links from firecrawl",
    "no_content",
    "not_stored",
    "target_blocked",
    "invalid_url",
)

_LOW_FIDELITY_MARKERS = (
    "empty results",
    "empty_results",
    "all_urls_invalid",
    "site_constraint_violated",
    "filetype_constraint_violated",
    "fidelity_failed",
    "searxng_empty",
    "searxng_thin_results",
)


def is_dns_dead_error(error_msg: str) -> bool:
    low = str(error_msg or "").lower()
    return any(m in low for m in _DNS_DEAD_MARKERS)


def classify_error(status: int, error_msg: str, *, provider: str = "", is_fetch: bool = False) -> str:
    """4-class error attribution:
    - 'quota_exhausted': 401/402/432 or explicit quota/balance exhaustion -> disable per reset_policy.
    - 'target_error': target page 400/403/404/410/422, DNS dead, page timeout on BrightData, empty markdown/body -> NEVER trip breaker.
    - 'low_fidelity_or_empty': search returned 0 results or failed site:/filetype: gate -> NEVER trip breaker, escalate cleanly.
    - 'provider_transient': upstream 429/5xx/API timeout/invalid JSON -> short-term cooldown after threshold.
    """
    low = str(error_msg or "").lower()
    st = int(status or 0)

    if st in (401, 402, 432) or any(tok in low for tok in _QUOTA_ERROR_MARKERS):
        if provider != "python_l1":
            return "quota_exhausted"

    if st == 410 and "firecrawl" in provider and "deprecated" in low:
        return "provider_transient"

    if not is_fetch and any(tok in low for tok in _LOW_FIDELITY_MARKERS):
        return "low_fidelity_or_empty"

    if is_fetch:
        if is_dns_dead_error(low):
            return "target_error"
        if any(tok in low for tok in _TARGET_FETCH_ERROR_MARKERS):
            return "target_error"
        if st in (400, 403, 404, 410, 422):
            return "target_error"
        if provider == "python_l1" and (
            st in (429,) or "ssleoferror" in low or "unexpected_eof_while_reading" in low
        ):
            return "target_error"

    return "provider_transient"


def _resolve_family_specs(
    family: str,
    *,
    registry: ChannelRegistry | None,
    config: dict[str, Any],
) -> tuple[tuple[str, ...], str, str, float, float, float, bool]:
    """Return (member_ids, reset_policy, unit, allowance, reserve_floor, warn_ratio, allow_paid_overage)."""
    budgets = config.get("budgets") or {}
    allow_paid_map = budgets.get("allow_paid_overage") or {}

    if registry is not None:
        members = registry.family_providers(family)
        if members:
            primary = registry.get(members[0])
            q = primary.quota if primary else {}
            reset_policy = str(q.get("reset_policy") or "monthly_utc")
            unit = str(q.get("unit") or ("rmb" if reset_policy == "metered_monthly_cap" else "credits"))
            allowance = float(q.get("allowance", 1000.0))
            reserve_floor = float(q.get("reserve_floor", 0.0))
            warn_ratio = float(q.get("warn_ratio", 0.85))
            allow_paid = bool(allow_paid_map.get(family, q.get("allow_paid_overage", False)))
            # Honor config.budgets overrides when explicitly set
            if family == "deepseek":
                allowance = float(budgets.get("deepseek_monthly_rmb_cap", allowance))
                warn_ratio = float(budgets.get("deepseek_warn_ratio", warn_ratio))
            elif family == "firecrawl":
                allowance = float(budgets.get("firecrawl_monthly_allowance", allowance))
                reserve_floor = float(budgets.get("firecrawl_reserve_floor_credits", reserve_floor))
            else:
                for cfg_k in (f"{family}_monthly_allowance", f"{family}_daily_allowance", f"{family}_onetime_allowance"):
                    if cfg_k in budgets:
                        allowance = float(budgets[cfg_k])
                        break
            return members, reset_policy, unit, allowance, reserve_floor, warn_ratio, allow_paid

    members = FAMILY_PROVIDERS.get(family, (family,))
    allow_paid = bool(allow_paid_map.get(family, False))
    if family == "deepseek":
        return (
            members,
            "metered_monthly_cap",
            "rmb",
            float(budgets.get("deepseek_monthly_rmb_cap", 20.0)),
            0.0,
            float(budgets.get("deepseek_warn_ratio", 0.8)),
            False,
        )
    if family == "firecrawl":
        return (
            members,
            "monthly_utc",
            "credits",
            float(budgets.get("firecrawl_monthly_allowance", 1000)),
            float(budgets.get("firecrawl_reserve_floor_credits", 200)),
            0.85,
            allow_paid,
        )
    default_allowances = {
        "keenable": float(budgets.get("keenable_monthly_allowance", 100000)),
        "tavily": float(budgets.get("tavily_monthly_allowance", 1000)),
        "brightdata": float(budgets.get("brightdata_monthly_allowance", 5000)),
        "exa": float(budgets.get("exa_monthly_allowance", 1000)),
        "langsearch": float(budgets.get("langsearch_daily_allowance", 1000)),
        "serper": float(budgets.get("serper_onetime_allowance", 2500)),
        "bocha": float(budgets.get("bocha_onetime_allowance", 1000)),
        "jina_search": float(budgets.get("jina_search_onetime_allowance", 1000)),
    }
    reset_pol = "daily_utc" if family == "langsearch" else ("one_time" if family in ("exa", "serper", "bocha", "jina_search") else "monthly_utc")
    return members, reset_pol, "credits", default_allowances.get(family, 1000.0), 0.0, 0.85, allow_paid


def _apply_delta_override(
    override_entry: Any,
    *,
    current_used: float,
) -> float | None:
    """Compute delta-safe remaining from either float (legacy) or {'remaining': R, 'baseline_used': B}."""
    if override_entry is None:
        return None
    if isinstance(override_entry, dict):
        rem_at_cal = float(override_entry.get("remaining", 0.0))
        base_used = float(override_entry.get("baseline_used", 0.0))
        delta = max(0.0, current_used - base_used)
        return max(0.0, round(rem_at_cal - delta, 4))
    return max(0.0, round(float(override_entry), 4))


def compute_family_remaining(
    family: str,
    *,
    config: dict[str, Any],
    usage_map: dict[str, dict[str, Any]],
    overrides: dict[str, Any],
    creds: dict[str, str],
    registry: ChannelRegistry | None = None,
    daily_usage_map: dict[str, dict[str, Any]] | None = None,
    lifetime_usage_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute unified remaining allowance and cap status across all 5 reset policies."""
    members, reset_policy, unit, allowance, floor, warn_ratio, allow_paid = _resolve_family_specs(
        family, registry=registry, config=config
    )

    if reset_policy == "daily_utc" and daily_usage_map is not None:
        active_usage = daily_usage_map
    elif reset_policy == "one_time" and lifetime_usage_map is not None:
        active_usage = lifetime_usage_map
    else:
        active_usage = usage_map

    metric_key = "rmb_used" if unit == "rmb" else "credits_used"
    used = round(sum(float((active_usage.get(m) or {}).get(metric_key, 0.0)) for m in members), 4)

    cal_remaining = _apply_delta_override(overrides.get(family), current_used=used)
    if cal_remaining is not None:
        remaining = cal_remaining
    elif family == "firecrawl":
        baseline = str(creds.get("FIRECRAWL_CREDITS_REMAINING") or "").strip()
        try:
            base_val = float(baseline) if baseline else allowance
        except ValueError:
            base_val = allowance
        remaining = max(0.0, round(base_val - used, 4))
    else:
        remaining = max(0.0, round(allowance - used, 4))

    if family == "deepseek":
        blocked = remaining <= 0.0
        warn = (used >= allowance * warn_ratio) or (remaining <= allowance * (1.0 - warn_ratio))
        reason = "deepseek_rmb_cap_reached" if blocked else ""
    elif family == "firecrawl":
        blocked = (not allow_paid) and (remaining <= floor)
        warn = remaining <= (floor + 100.0)
        reason = "firecrawl_reserve_floor" if blocked else ""
    else:
        blocked = (not allow_paid) and (remaining <= floor)
        warn = remaining <= max(10.0, allowance * 0.15)
        reason = (f"{family}_onetime_drained" if reset_policy == "one_time" else f"{family}_free_cap_reached") if blocked else ""

    return {
        "family": family,
        "reset_policy": reset_policy,
        "unit": unit,
        "allowance": allowance,
        "used": used,
        "remaining": remaining,
        "reserve_floor": floor,
        "warn": warn,
        "blocked": blocked,
        "block_reason": reason,
        "allow_paid_overage": bool(allow_paid),
    }


def check_budget_before_call(
    provider: str,
    *,
    config: dict[str, Any],
    usage_map: dict[str, dict[str, Any]],
    overrides: dict[str, Any],
    creds: dict[str, str],
    estimated_credits: float = 1.0,
    registry: ChannelRegistry | None = None,
    daily_usage_map: dict[str, dict[str, Any]] | None = None,
    lifetime_usage_map: dict[str, dict[str, Any]] | None = None,
) -> tuple[bool, str, str]:
    """Return (allowed, block_code, error_msg) before invoking a metered or free-capped provider."""
    family = registry.provider_family(provider) if registry is not None else PROVIDER_FAMILY.get(provider)
    if not family:
        return True, "", ""
    st = compute_family_remaining(
        family,
        config=config,
        usage_map=usage_map,
        overrides=overrides,
        creds=creds,
        registry=registry,
        daily_usage_map=daily_usage_map,
        lifetime_usage_map=lifetime_usage_map,
    )
    if st["blocked"]:
        if family == "deepseek":
            return False, st["block_reason"], f"DeepSeek monthly cap ¥{st['allowance']:.2f} reached"
        if family == "firecrawl":
            return (
                False,
                st["block_reason"],
                f"Firecrawl remaining ({st['remaining']:.0f}) <= reserve floor ({st['reserve_floor']:.0f})",
            )
        return (
            False,
            st["block_reason"],
            f"{family} cap reached ({st['used']:.0f}/{st['allowance']:.0f}, policy={st['reset_policy']}); paid overage disabled",
        )
    if st["reserve_floor"] > 0 and (not st["allow_paid_overage"]) and (st["remaining"] - estimated_credits < st["reserve_floor"]):
        return (
            False,
            f"{family}_reserve_floor",
            f"{family} remaining ({st['remaining']:.0f}) insufficient for {estimated_credits:.0f}-credit call above reserve floor ({st['reserve_floor']:.0f})",
        )
    return True, "", ""

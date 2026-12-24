"""Unified provider budget guardrails and 3-class error attribution."""
from __future__ import annotations

from typing import Any

# Provider family mapping so sibling adapters share one account-level quota pool
PROVIDER_FAMILY: dict[str, str] = {
    "keenable": "keenable",
    "keenable_fetch": "keenable",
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
    "usage limit",
    "plan limit",
    "exceeded your",
    "monthly limit",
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


def is_dns_dead_error(error_msg: str) -> bool:
    low = str(error_msg or "").lower()
    return any(m in low for m in _DNS_DEAD_MARKERS)


def classify_error(status: int, error_msg: str, *, provider: str = "", is_fetch: bool = False) -> str:
    """Classify provider failure into:
    - 'quota_exhausted': 401/402/432 or explicit quota/balance exhaustion -> disable until next reset cycle.
    - 'target_error': target page 400/403/404/410/422, DNS dead, binary/SSRF, or challenge -> do NOT trip provider breaker.
    - 'provider_transient': 429/5xx/timeout/network -> short-term 10-minute circuit breaker after 3 failures.
    """
    low = str(error_msg or "").lower()
    st = int(status or 0)

    if st in (401, 402, 432) or any(tok in low for tok in _QUOTA_ERROR_MARKERS):
        if provider != "python_l1":
            return "quota_exhausted"

    if st == 410 and "firecrawl" in provider and "deprecated" in low:
        return "provider_transient"

    if is_fetch:
        if is_dns_dead_error(low):
            return "target_error"
        if any(
            tok in low
            for tok in (
                "binary_content_skipped",
                "pdf_content_not_allowed",
                "ssrf_blocked",
                "redirect blocked",
                "quality_rejected",
                "garbled_binary",
            )
        ):
            return "target_error"
        if st in (400, 403, 404, 410, 422):
            return "target_error"
        if provider == "python_l1" and (
            st in (429,) or "ssleoferror" in low or "unexpected_eof_while_reading" in low
        ):
            return "target_error"

    return "provider_transient"


def compute_family_remaining(
    family: str,
    *,
    config: dict[str, Any],
    usage_map: dict[str, dict[str, Any]],
    overrides: dict[str, float],
    creds: dict[str, str],
) -> dict[str, Any]:
    """Compute unified remaining allowance and cap status for a provider family."""
    budgets = config.get("budgets") or {}
    allow_paid = (budgets.get("allow_paid_overage") or {}).get(family, False)
    members = FAMILY_PROVIDERS.get(family, (family,))

    if family == "deepseek":
        cap = float(budgets.get("deepseek_monthly_rmb_cap", 20.0))
        warn_ratio = float(budgets.get("deepseek_warn_ratio", 0.8))
        used_rmb = round(sum(float((usage_map.get(m) or {}).get("rmb_used", 0.0)) for m in members), 4)
        remaining = max(0.0, round(cap - used_rmb, 4))
        if family in overrides:
            remaining = max(0.0, float(overrides[family]))
        return {
            "family": "deepseek",
            "unit": "rmb",
            "allowance": cap,
            "used": used_rmb,
            "remaining": remaining,
            "reserve_floor": 0.0,
            "warn": used_rmb >= cap * warn_ratio,
            "blocked": remaining <= 0.0,
            "block_reason": "deepseek_rmb_cap_reached" if remaining <= 0.0 else "",
            "allow_paid_overage": False,
        }

    if family == "firecrawl":
        allowance = float(budgets.get("firecrawl_monthly_allowance", 1000))
        floor = float(budgets.get("firecrawl_reserve_floor_credits", 200))
        used = round(sum(float((usage_map.get(m) or {}).get("credits_used", 0.0)) for m in members), 4)
        if family in overrides:
            remaining = max(0.0, float(overrides[family]))
        else:
            baseline = str(creds.get("FIRECRAWL_CREDITS_REMAINING") or "").strip()
            try:
                base_val = float(baseline) if baseline else allowance
            except ValueError:
                base_val = allowance
            remaining = max(0.0, round(base_val - used, 4))
        blocked = (not allow_paid) and (remaining <= floor)
        return {
            "family": "firecrawl",
            "unit": "credits",
            "allowance": allowance,
            "used": used,
            "remaining": remaining,
            "reserve_floor": floor,
            "warn": remaining <= (floor + 100.0),
            "blocked": blocked,
            "block_reason": "firecrawl_reserve_floor" if blocked else "",
            "allow_paid_overage": bool(allow_paid),
        }

    default_allowances = {
        "keenable": float(budgets.get("keenable_monthly_allowance", 100000)),
        "tavily": float(budgets.get("tavily_monthly_allowance", 1000)),
        "brightdata": float(budgets.get("brightdata_monthly_allowance", 5000)),
        "exa": float(budgets.get("exa_monthly_allowance", 500)),
    }
    allowance = default_allowances.get(family, 1000.0)
    used = round(sum(float((usage_map.get(m) or {}).get("credits_used", 0.0)) for m in members), 4)
    if family in overrides:
        remaining = max(0.0, float(overrides[family]))
    else:
        remaining = max(0.0, round(allowance - used, 4))
    blocked = (not allow_paid) and (remaining <= 0.0)
    return {
        "family": family,
        "unit": "credits",
        "allowance": allowance,
        "used": used,
        "remaining": remaining,
        "reserve_floor": 0.0,
        "warn": remaining <= max(10.0, allowance * 0.15),
        "blocked": blocked,
        "block_reason": f"{family}_free_cap_reached" if blocked else "",
        "allow_paid_overage": bool(allow_paid),
    }


def check_budget_before_call(
    provider: str,
    *,
    config: dict[str, Any],
    usage_map: dict[str, dict[str, Any]],
    overrides: dict[str, float],
    creds: dict[str, str],
    estimated_credits: float = 1.0,
) -> tuple[bool, str, str]:
    """Return (allowed, block_code, error_msg) before invoking a metered or free-capped provider."""
    family = PROVIDER_FAMILY.get(provider)
    if not family:
        return True, "", ""
    st = compute_family_remaining(family, config=config, usage_map=usage_map, overrides=overrides, creds=creds)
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
            f"{family} monthly free cap reached ({st['used']:.0f}/{st['allowance']:.0f}); paid overage disabled",
        )
    if family == "firecrawl" and (not st["allow_paid_overage"]) and (st["remaining"] - estimated_credits < st["reserve_floor"]):
        return (
            False,
            "firecrawl_reserve_floor",
            f"Firecrawl remaining ({st['remaining']:.0f}) insufficient for {estimated_credits:.0f}-credit call above reserve floor ({st['reserve_floor']:.0f})",
        )
    return True, "", ""

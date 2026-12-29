"""Post-search fidelity gate: filters broken URLs and enforces site:/filetype: operator adherence."""
from __future__ import annotations

from typing import Any
import urllib.parse

from .query_analyzer import QueryFeatures, is_valid_result_url


def _url_matches_site_target(url: str, target: str) -> bool:
    """Check whether result URL satisfies a `site:<host>[/<path>]` operator."""
    clean_target = target.strip().lower().lstrip(".")
    if not clean_target:
        return True
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = (parsed.path or "").lower()

    if "/" in clean_target:
        t_host, t_path = clean_target.split("/", 1)
        t_host = t_host[4:] if t_host.startswith("www.") else t_host
        host_ok = host == t_host or host.endswith("." + t_host)
        return host_ok and (f"/{t_path}" in path or path.startswith(f"/{t_path}"))

    t_host = clean_target[4:] if clean_target.startswith("www.") else clean_target
    # Support TLD-only operators like `site:.co.uk` or `site:gov.uk`
    if target.startswith("."):
        return host.endswith(target.lower())
    return host == t_host or host.endswith("." + t_host)


def evaluate_search_fidelity(
    items: list[dict[str, Any]],
    features: QueryFeatures,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Sanitize URLs and verify query-operator constraints.

    Returns (fidelity_ok, cleaned_items, reason).
    Rejected responses are never cached and trigger transparent escalation to the next provider.
    """
    valid_items: list[dict[str, Any]] = []
    dropped_invalid = 0
    for it in items or []:
        if not isinstance(it, dict):
            continue
        url = str(it.get("url") or "").strip()
        if not is_valid_result_url(url):
            dropped_invalid += 1
            continue
        copied = dict(it)
        copied["rank"] = len(valid_items) + 1
        valid_items.append(copied)

    if not valid_items:
        reason = "all_urls_invalid" if dropped_invalid > 0 else "empty_results"
        return False, [], reason

    # Enforce site: constraint when explicitly requested in query
    if features.site_targets:
        matched_site = [
            it
            for it in valid_items
            if any(_url_matches_site_target(str(it.get("url") or ""), tgt) for tgt in features.site_targets)
        ]
        if not matched_site:
            return False, [], f"site_constraint_violated:{','.join(features.site_targets[:2])}"

    # Enforce filetype:pdf constraint when explicitly requested
    if "pdf" in features.filetypes:
        matched_pdf = [
            it
            for it in valid_items
            if ".pdf" in str(it.get("url") or "").lower()
            or "[pdf]" in str(it.get("title") or "").lower()
            or "pdf" in str(it.get("url") or "").lower()
        ]
        if not matched_pdf:
            return False, [], "filetype_constraint_violated:pdf"

    return True, valid_items, ""

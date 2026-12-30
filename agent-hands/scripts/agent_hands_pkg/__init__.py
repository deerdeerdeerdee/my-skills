"""Zero-dependency cross-agent browser, desktop, state-lease, commit-gate, and notification kernel."""
from __future__ import annotations

__version__ = "2.1.1"

CAPABILITIES: tuple[str, ...] = (
    "cap:web-public-batch",
    "cap:web-trusted-warm",
    "cap:web-account-im",
    "cap:desktop-background-observe",
    "cap:desktop-active-assist",
    "cap:human-gate-ondemand",
)

MODES: tuple[str, ...] = ("interactive", "headless")

V2_MODES: tuple[str, ...] = ("unattended", "interactive", "explicit_assist")

EFFECTS: tuple[str, ...] = ("read", "prefill", "write")

SURFACE_STATES: tuple[str, ...] = (
    "ready",
    "active",
    "draining_fencing",
    "quarantined",
    "handed_off_to_human",
)

ACTION_STATES: tuple[str, ...] = (
    "prepared",
    "dispatching",
    "confirmed",
    "not_performed",
    "unknown",
    "reconciling",
    "unresolved",
)

CUTOVER_STATES: tuple[str, ...] = ("active", "draining_for_switch", "disabled")

ACCOUNT_HEALTH_STATES: tuple[str, ...] = ("healthy", "quarantined", "needs_login")

IDENTITY_CONFIDENCE_LEVELS: tuple[str, ...] = ("verified", "inferred", "unverified")

RESOURCE_KINDS: tuple[str, ...] = (
    "browser_window",
    "ego_temp_tab",
    "chrome_temp_tab",
    "headless_session",
)

RESOURCE_OWNERSHIP: tuple[str, ...] = (
    "hands_ephemeral",
    "hands_work_window",
    "handed_off_to_human",
)

RESOURCE_STATES: tuple[str, ...] = (
    "open",
    "closing",
    "closed_verified",
    "orphan_pending_reap",
)

_EGO_WORK_SURFACE_ALIASES: frozenset[str] = frozenset(
    {
        "surface:ego:work",
        "surface:ego:space1",
        "surface:ego:space:1",
        "surface:ego-lite:work",
        "surface:ego-lite:space1",
        "surface:ego-lite:space:1",
        "surface:ego-lite:default",
        "surface:ego:default",
    }
)


def normalize_surface_key(surface_key: str) -> str:
    """Canonicalize legacy Ego non-Space-0 aliases (`surface:ego:space1`, `surface:ego-lite:work`, etc.) to `surface:ego:work`."""
    raw = str(surface_key or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low in _EGO_WORK_SURFACE_ALIASES:
        return "surface:ego:work"
    if low.startswith(("surface:ego:", "surface:ego-lite:")):
        suffix = low.split(":", 2)[2]
        if suffix in ("work", "default") or suffix.startswith("space"):
            return "surface:ego:work"
    return raw

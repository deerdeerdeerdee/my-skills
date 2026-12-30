"""Zero-dependency cross-agent browser, desktop, state-lease, commit-gate, and notification kernel."""
from __future__ import annotations

__version__ = "2.1.0a1"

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

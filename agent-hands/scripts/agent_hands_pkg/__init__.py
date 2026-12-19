"""Zero-dependency cross-agent browser and desktop capability router."""
from __future__ import annotations

__version__ = "0.1.0"

CAPABILITIES: tuple[str, ...] = (
    "cap:web-public-batch",
    "cap:web-trusted-warm",
    "cap:web-account-im",
    "cap:desktop-active-assist",
    "cap:human-gate-ondemand",
)

MODES: tuple[str, ...] = ("interactive", "headless")

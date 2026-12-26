"""Registry for the 4 native agent adapters (agy, claude, codex, dsh)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .agy import AgyAdapter
from .base import AgentAdapter, ModelOption, RunRequest, RunResult
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .dsh import DshAdapter

__all__ = [
    "AgentAdapter",
    "ModelOption",
    "RunRequest",
    "RunResult",
    "build_adapters",
]


def build_adapters(
    machine_cfg: dict[str, Any] | None = None,
    *,
    user_home: Path | None = None,
) -> dict[str, AgentAdapter]:
    dsh_profile = str((((machine_cfg or {}).get("agents") or {}).get("dsh") or {}).get("profile") or "headless")
    return {
        "agy": AgyAdapter(user_home=user_home),
        "claude": ClaudeAdapter(user_home=user_home),
        "codex": CodexAdapter(user_home=user_home),
        "dsh": DshAdapter(user_home=user_home, profile=dsh_profile),
    }

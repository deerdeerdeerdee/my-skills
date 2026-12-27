"""Common protocol, capability self-description, and noise-filtered error extraction."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from ..monitor import StreamEvent
from ..process import run_process_tree, terminate_process_tree

__all__ = [
    "AgentAdapter",
    "AgentCapabilities",
    "ModelOption",
    "RunRequest",
    "RunResult",
    "StreamEvent",
    "classify_error",
    "first_meaningful_error",
    "probe_cli_version",
    "run_process_tree",
    "terminate_process_tree",
]


@dataclass(frozen=True)
class AgentCapabilities:
    supports_stream_events: bool = True
    skills_dir: str = ".agents/skills"
    extra_settings: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "supports_stream_events": self.supports_stream_events,
            "skills_dir": self.skills_dir,
            "extra_settings": list(self.extra_settings),
        }


@dataclass(frozen=True)
class ModelOption:
    id: str
    label: str
    efforts: tuple[str, ...] = ()
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "efforts": list(self.efforts),
            "description": self.description,
        }


@dataclass(frozen=True)
class RunRequest:
    model: str
    effort: str
    prompt: str
    cwd: Path
    timeout_seconds: int
    output_dir: Path
    idle_timeout_seconds: int = 240
    loop_repeat_threshold: int = 4
    loop_error_threshold: int = 6
    on_progress: Callable[[int, str], None] | None = field(default=None, compare=False)


@dataclass(frozen=True)
class RunResult:
    ok: bool
    output_text: str
    session_id: str
    exit_code: int
    elapsed_seconds: float
    error_kind: str = ""
    raw_error: str = ""


class AgentAdapter(Protocol):
    name: str

    def resolve_binary(self, override: str = "") -> str: ...
    def probe(self, binary_override: str = "") -> dict[str, Any]: ...
    def capabilities(self) -> AgentCapabilities: ...
    def version(self, binary_override: str = "") -> str: ...
    def contract_check(self, binary_override: str = "") -> dict[str, Any]: ...
    def list_models(self, binary_override: str = "") -> list[ModelOption]: ...
    def list_mcps(self, binary_override: str = "") -> list[str]: ...
    def parse_stream_line(self, line: str) -> StreamEvent | None: ...
    def run(self, req: RunRequest, binary_override: str = "") -> RunResult: ...


_AUTH_OR_QUOTA_RE = re.compile(
    r"(insufficient_quota|quota\s+exceeded|rate\s*limit|429|unauthorized|401|402|403|额度不足|余额不足|credits?\s+exhausted)",
    re.IGNORECASE,
)
_MODEL_INVALID_RE = re.compile(
    r"(invalid\s+model|model\s+not\s+found|unknown\s+model|not\s+supported|unsupported_reasoning_effort)",
    re.IGNORECASE,
)
_PROTOCOL_BROKEN_RE = re.compile(
    r"(unknown\s+option|unrecognized\s+arguments?|unexpected\s+argument|flag\s+provided\s+but\s+not\s+defined|invalid\s+option)",
    re.IGNORECASE,
)
_NOISE_LINE_RE = re.compile(
    r"(is available \(you have|update with:|release notes:|is deprecated\.|^\s*at\s+\S+\s+\(|warning:\s+1 entry did not activate"
    r"|skipping profile bundle|is incompatible with dsh|TypeError:\s*Cannot convert undefined or null to object)",
    re.IGNORECASE,
)
_ERROR_SIGNAL_RE = re.compile(r"(error|exception|failed|fatal|refused|timed\s*out|unknown option|401|402|403|429|50[0234])", re.IGNORECASE)


def classify_error(text: str, *, timed_out: bool = False, stop_reason: str = "") -> str:
    if stop_reason in ("stalled", "loop_detected"):
        return stop_reason
    if timed_out:
        return "timeout"
    if _MODEL_INVALID_RE.search(text or ""):
        return "model_invalid"
    if _PROTOCOL_BROKEN_RE.search(text or ""):
        return "protocol_broken"
    if _AUTH_OR_QUOTA_RE.search(text or ""):
        return "auth_or_quota"
    return "cli_error"


def first_meaningful_error(stderr: str, stdout: str, fallback: str) -> str:
    """Extract the highest-signal error line while skipping update banners and deprecation noise."""
    for blob in (stderr, stdout):
        cleaned = [ln.strip() for ln in (blob or "").splitlines() if ln.strip() and not _NOISE_LINE_RE.search(ln)]
        for ln in reversed(cleaned):
            if _ERROR_SIGNAL_RE.search(ln):
                return ln[:500]
        if cleaned:
            return cleaned[-1][:500]
    return fallback[:500]


def probe_cli_version(binary: str, *, cwd: Path, args: tuple[str, ...] = ("--version",)) -> str:
    """Best-effort fast CLI version fingerprint."""
    if not binary:
        return ""
    rc, stdout, stderr, timed_out, _ = run_process_tree([binary, *args], cwd=cwd, timeout_seconds=8)
    if timed_out or rc != 0:
        return ""
    for line in (stdout or stderr or "").splitlines():
        s = line.strip()
        if s:
            return s[:120]
    return ""

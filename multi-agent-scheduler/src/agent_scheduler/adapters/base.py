"""Common protocol, capability self-description, and noise-filtered error extraction."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from ..monitor import StreamEvent, StreamMonitor
from ..process import run_process_tree, terminate_process_tree

__all__ = [
    "AgentAdapter", "AgentCapabilities", "ModelOption", "RunRequest", "RunResult", "StreamEvent",
    "build_stream_monitor", "classify_error", "estimate_cost_usd", "first_meaningful_error",
    "monitor_process_kwargs", "probe_cli_version", "run_process_tree", "terminate_process_tree",
]


@dataclass(frozen=True)
class AgentCapabilities:
    supports_stream_events: bool = True
    skills_dir: str = ".agents/skills"
    extra_settings: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"supports_stream_events": self.supports_stream_events, "skills_dir": self.skills_dir, "extra_settings": list(self.extra_settings)}


@dataclass(frozen=True)
class ModelOption:
    id: str
    label: str
    efforts: tuple[str, ...] = ()
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "label": self.label, "efforts": list(self.efforts), "description": self.description}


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
    allowed_mcps: tuple[str, ...] | None = None
    on_progress: Callable[[int, str], None] | None = field(default=None, compare=False)
    first_event_grace_seconds: int = 0
    soft_lease_seconds: int = 0
    lease_extend_seconds: int = 0
    hard_ceiling_seconds: int = 0
    window_size: int = 10
    consecutive_error_limit: int = 0
    max_steps_without_output: int = 0
    max_cost_usd: float = 0.0
    watch_paths: tuple[Path, ...] = ()
    on_heartbeat_tick: Callable[[float], None] | None = field(default=None, compare=False)
    on_monitor_ready: Callable[[StreamMonitor], None] | None = field(default=None, compare=False)
    heartbeat_tick_interval: float = 60.0


def build_stream_monitor(req: RunRequest) -> StreamMonitor:
    mon = StreamMonitor(
        idle_timeout_seconds=req.idle_timeout_seconds, first_event_grace_seconds=req.first_event_grace_seconds,
        loop_repeat_threshold=req.loop_repeat_threshold, loop_error_threshold=req.loop_error_threshold,
        window_size=req.window_size, consecutive_error_limit=req.consecutive_error_limit,
        max_steps_without_output=req.max_steps_without_output, max_cost_usd=req.max_cost_usd,
        watch_paths=req.watch_paths, on_progress=req.on_progress,
    )
    if callable(req.on_monitor_ready):
        try:
            req.on_monitor_ready(mon)
        except Exception:
            pass
    return mon


def monitor_process_kwargs(req: RunRequest, mon: StreamMonitor, parse_line: Callable[[str], StreamEvent | None]) -> dict[str, Any]:
    kw: dict[str, Any] = {
        "on_stdout_line": lambda ln: mon.feed(parse_line(ln)) if ln.strip().startswith("{") else mon.touch("stdout"),
        "on_stderr_line": lambda ln: mon.touch("stderr") if ln.strip() else None,
        "abort_check": mon.check_abort,
    }
    if req.on_heartbeat_tick is not None:
        kw["on_heartbeat_tick"] = req.on_heartbeat_tick
        if req.heartbeat_tick_interval > 0:
            kw["heartbeat_tick_interval"] = float(req.heartbeat_tick_interval)
    if req.soft_lease_seconds > 0:
        ext_s = req.lease_extend_seconds if req.lease_extend_seconds > 0 else 300
        kw.update(
            soft_lease_seconds=req.soft_lease_seconds, lease_extend_seconds=ext_s,
            hard_ceiling_seconds=max(req.hard_ceiling_seconds, req.timeout_seconds, req.soft_lease_seconds),
            can_extend_lease=lambda: mon.consume_lease_progress(window_seconds=max(120.0, float(ext_s))),
        )
    return kw


@dataclass(frozen=True)
class RunResult:
    ok: bool
    output_text: str
    session_id: str
    exit_code: int
    elapsed_seconds: float
    error_kind: str = ""
    raw_error: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    est_cost_usd: float = 0.0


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
    if stop_reason in ("stalled", "loop_detected", "zero_yield_drift", "cost_fuse", "lease_expired", "lease_lost"):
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


_MODEL_USD_PER_M: tuple[tuple[tuple[str, ...], tuple[float, float, float]], ...] = (
    (("deepseek",), (0.28, 0.028, 0.42)), (("glm", "qwen", "kimi", "minimax", "mimo"), (0.30, 0.03, 0.90)),
    (("opus",), (15.0, 1.50, 75.0)), (("haiku",), (0.80, 0.08, 4.00)), (("sonnet", "claude"), (3.00, 0.30, 15.0)),
    (("gemini", "flash"), (0.15, 0.0375, 0.60)), (("gemini",), (1.25, 0.3125, 10.0)),
    (("mini", "nano", "sol"), (0.40, 0.04, 1.60)), (("gpt", "codex", "o3", "o4", "astra"), (2.50, 0.25, 10.0)),
)


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0, reported_cost_usd: float = 0.0) -> float:
    """Estimate USD cost from token counts (prefers CLI-reported total_cost_usd when > 0)."""
    if reported_cost_usd and reported_cost_usd > 0:
        return round(float(reported_cost_usd), 6)
    in_t, out_t, ca_t = max(0, int(input_tokens)), max(0, int(output_tokens)), max(0, int(cache_read_tokens))
    if not (in_t or out_t or ca_t):
        return 0.0
    low, (in_r, ca_r, out_r) = (model or "").lower(), (1.00, 0.10, 4.00)
    for keys, rates in _MODEL_USD_PER_M:
        if (keys == ("gemini", "flash") and "gemini" in low and "flash" in low) or (keys != ("gemini", "flash") and any(k in low for k in keys)):
            in_r, ca_r, out_r = rates
            break
    return round((in_t * in_r + ca_t * ca_r + out_t * out_r) / 1_000_000.0, 6)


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

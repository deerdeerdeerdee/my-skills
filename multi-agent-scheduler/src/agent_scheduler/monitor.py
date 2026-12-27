"""Real-time 3-signal stream monitor: liveness (stall detection), loop guard, and live progress."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class StreamEvent:
    kind: str  # "heartbeat" | "tool_call" | "tool_result" | "error" | "final"
    step: int = 0
    tool: str = ""
    args_hash: str = ""
    is_error: bool = False
    detail: str = ""


def short_args_hash(payload: Any) -> str:
    try:
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        raw = str(payload)
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:12]


class StreamMonitor:
    """Thread-safe observer for a running Agent CLI stream.

    Distinguishes healthy slow tasks from two deterministic failure modes:
      1. Stall (liveness): zero stream bytes/events for `idle_timeout_seconds`.
      2. Livelock (loop_guard): identical (tool, args_hash) repeated >= repeat_threshold
         times consecutively, or >= error_threshold consecutive tool_result errors.
    """

    def __init__(
        self,
        *,
        idle_timeout_seconds: float = 240.0,
        loop_repeat_threshold: int = 4,
        loop_error_threshold: int = 6,
        on_progress: Callable[[int, str], None] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._idle_s = max(0.0, float(idle_timeout_seconds))
        self._rep_lim = max(2, int(loop_repeat_threshold)) if loop_repeat_threshold > 0 else 0
        self._err_lim = max(2, int(loop_error_threshold)) if loop_error_threshold > 0 else 0
        self._on_progress = on_progress
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._started = self._clock()
        self._last_activity = self._started
        self.last_step = 0
        self.last_tool = ""
        self._last_sig = ""
        self._prev_err_sig = ""
        self._repeat_streak = 0
        self._same_err_streak = 0
        self._total_err_streak = 0
        self.stop_reason = ""  # "" | "stalled" | "loop_detected"
        self.stop_detail = ""

    def touch(self) -> None:
        """Record raw byte/line activity even when a line is non-JSON."""
        with self._lock:
            self._last_activity = self._clock()

    def feed(self, ev: StreamEvent | None) -> None:
        notify: tuple[int, str] | None = None
        with self._lock:
            self._last_activity = self._clock()
            if ev is None or self.stop_reason:
                return
            if ev.step > self.last_step:
                self.last_step = ev.step
                notify = (self.last_step, self.last_tool)
            if ev.kind == "tool_call":
                tname = (ev.tool or "tool").strip()
                self.last_tool = tname
                notify = (self.last_step, self.last_tool)
                if self._rep_lim and ev.args_hash:
                    sig = f"{tname}:{ev.args_hash}"
                    if sig == self._last_sig:
                        self._repeat_streak += 1
                    else:
                        self._last_sig = sig
                        self._repeat_streak = 1
                    if self._repeat_streak >= self._rep_lim:
                        self.stop_reason = "loop_detected"
                        self.stop_detail = f"loop detected: repeated '{tname}' with identical args {self._repeat_streak}x (step {self.last_step})"
            elif ev.kind == "tool_result":
                if ev.is_error:
                    self._total_err_streak += 1
                    cur_sig = self._last_sig or self.last_tool or "tool"
                    if cur_sig == self._prev_err_sig:
                        self._same_err_streak += 1
                    else:
                        self._prev_err_sig = cur_sig
                        self._same_err_streak = 1
                    if self._err_lim and self._same_err_streak >= self._err_lim:
                        self.stop_reason = "loop_detected"
                        self.stop_detail = f"loop detected: {self._same_err_streak} consecutive identical-target tool errors (tool={self.last_tool or 'tool'}, step {self.last_step})"
                    elif self._err_lim and self._total_err_streak >= (self._err_lim * 3):
                        self.stop_reason = "loop_detected"
                        self.stop_detail = f"loop detected: {self._total_err_streak} consecutive tool errors with zero successes (last={self.last_tool or 'tool'}, step {self.last_step})"
                else:
                    self._same_err_streak = 0
                    self._total_err_streak = 0
                    self._prev_err_sig = ""
            elif ev.kind == "final":
                self._same_err_streak = 0
                self._total_err_streak = 0
                self._repeat_streak = 0
        if notify and self._on_progress:
            try:
                self._on_progress(notify[0], notify[1])
            except Exception:
                pass

    def check_abort(self) -> tuple[str, str]:
        with self._lock:
            if self.stop_reason:
                return self.stop_reason, self.stop_detail
            if self._idle_s > 0.0:
                idle = self._clock() - self._last_activity
                if idle >= self._idle_s:
                    self.stop_reason = "stalled"
                    step_s = f" at step {self.last_step}" if self.last_step > 0 else ""
                    tool_s = f" ({self.last_tool})" if self.last_tool else ""
                    self.stop_detail = f"stalled: zero output for {idle:.0f}s{step_s}{tool_s}"
                    return self.stop_reason, self.stop_detail
            return "", ""

"""Real-time 4-signal stream monitor v3: WorkUnitProgressVerifier, drift guard, lease-lost abort, and loop defense."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterable


@dataclass(frozen=True)
class StreamEvent:
    kind: str  # "handshake" | "heartbeat" | "tool_call" | "tool_result" | "error" | "final"
    step: int = 0
    tool: str = ""
    args_hash: str = ""
    is_error: bool = False
    detail: str = ""
    cost_usd: float = 0.0


def short_args_hash(payload: Any) -> str:
    try:
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        raw = str(payload)
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:12]


_COLLECTION_KEYS: tuple[str, ...] = (
    "prospects", "ratings", "candidates", "items", "results", "reviews", "findings",
    "records", "leads", "companies", "cards", "decisions", "raw_items", "reprocessed_items",
)
_UNIT_ID_KEYS: tuple[str, ...] = (
    "prospect_id", "lead_id", "cell_id", "sku_id", "triage_key", "job_id",
    "post_id", "id", "domain", "website", "url", "email", "company", "name",
)
_CURSOR_KEYS: tuple[str, ...] = ("cursor", "cursor_json", "page", "next_page_token", "offset")


class WorkUnitProgressVerifier:
    """Universal 3-criteria verifier for forward progress across JSON work units, cursors, and artifacts."""

    def __init__(self) -> None:
        self._seen_unit_ids: set[str] = set()
        self._seen_cursors: set[str] = set()
        self._seen_artifact_hashes: set[str] = set()
        self._file_mtimes: dict[Path, tuple[int, int]] = {}

    @property
    def seen_unit_ids(self) -> set[str]:
        return set(self._seen_unit_ids)

    @property
    def seen_cursors(self) -> set[str]:
        return set(self._seen_cursors)

    @property
    def seen_artifact_hashes(self) -> set[str]:
        return set(self._seen_artifact_hashes)

    def _extract_item_key(self, item: Any, coll_name: str) -> str:
        if isinstance(item, dict):
            if not item:
                return ""
            for k in _UNIT_ID_KEYS:
                val = str(item.get(k) or "").strip()
                if val:
                    return f"{coll_name}:{k}:{val.lower()}"
            non_empty = {k: v for k, v in item.items() if v not in (None, "", [], {})}
            if not non_empty:
                return ""
            return f"{coll_name}:hash:{short_args_hash(non_empty)}"
        if isinstance(item, str) and item.strip():
            return f"{coll_name}:str:{item.strip().lower()}"
        return ""

    def _inspect_json_payload(self, path: Path, raw_bytes: bytes, obj: Any) -> bool:
        if isinstance(obj, dict):
            has_structured = False
            grew = False
            for ck in _COLLECTION_KEYS:
                vals = obj.get(ck)
                if isinstance(vals, list):
                    has_structured = True
                    for item in vals:
                        ukey = self._extract_item_key(item, ck)
                        if ukey and ukey not in self._seen_unit_ids:
                            self._seen_unit_ids.add(ukey)
                            grew = True
            for ck in ("completed_cells",):
                vals = obj.get(ck)
                if isinstance(vals, list):
                    has_structured = True
                    for cid in vals:
                        s = str(cid or "").strip()
                        if s:
                            key = f"completed:{s}"
                            if key not in self._seen_cursors:
                                self._seen_cursors.add(key)
                                grew = True
            in_prog = obj.get("in_progress_cells")
            if isinstance(in_prog, list):
                has_structured = True
                for cp in in_prog:
                    if isinstance(cp, dict):
                        cid = str(cp.get("cell_id") or "").strip()
                        cur_val = cp.get("cursor") if "cursor" in cp else cp.get("cursor_json")
                        if cid and cur_val not in (None, "", {}):
                            csig = f"cell:{cid}:{short_args_hash(cur_val)}"
                            if csig not in self._seen_cursors:
                                self._seen_cursors.add(csig)
                                grew = True
            for cur_k in _CURSOR_KEYS:
                if cur_k in obj:
                    has_structured = True
                    cur_v = obj.get(cur_k)
                    if cur_v not in (None, "", {}):
                        csig = f"top:{path.name}:{cur_k}:{short_args_hash(cur_v)}"
                        if csig not in self._seen_cursors:
                            self._seen_cursors.add(csig)
                            grew = True
            if has_structured:
                return grew
            if not obj:
                return False
        elif isinstance(obj, list):
            if not obj:
                return False
            grew = False
            for item in obj:
                ukey = self._extract_item_key(item, path.name)
                if ukey and ukey not in self._seen_unit_ids:
                    self._seen_unit_ids.add(ukey)
                    grew = True
            return grew

        digest = hashlib.sha256(raw_bytes).hexdigest()
        key = f"{path.name}:{digest}"
        if key not in self._seen_artifact_hashes:
            self._seen_artifact_hashes.add(key)
            return True
        return False

    def inspect_file(self, path: Path) -> bool:
        try:
            if not path.is_file():
                return False
            st = path.stat()
            sig = (int(st.st_mtime_ns), int(st.st_size))
            if self._file_mtimes.get(path) == sig:
                return False
            self._file_mtimes[path] = sig
            raw = path.read_bytes()
        except OSError:
            return False
        if not raw or not raw.strip():
            return False
        if path.suffix.lower() == ".json":
            try:
                parsed = json.loads(raw.decode("utf-8-sig"))
                return self._inspect_json_payload(path, raw, parsed)
            except (UnicodeDecodeError, json.JSONDecodeError):
                return False
        digest = hashlib.sha256(raw).hexdigest()
        key = f"{path.name}:{digest}"
        if key not in self._seen_artifact_hashes:
            self._seen_artifact_hashes.add(key)
            return True
        return False

    def seed_paths(self, paths: Iterable[Path]) -> None:
        """Record initial file state without counting pre-existing files as new progress."""
        for p in paths:
            if p.is_file():
                self.inspect_file(p)
            elif p.is_dir():
                try:
                    for ch in p.iterdir():
                        if ch.is_file():
                            self.inspect_file(ch)
                except OSError:
                    pass

    def check_paths(self, paths: Iterable[Path]) -> bool:
        grew = False
        for p in paths:
            try:
                if p.is_file():
                    if self.inspect_file(p):
                        grew = True
                elif p.is_dir():
                    for ch in p.iterdir():
                        if ch.is_file() and self.inspect_file(ch):
                            grew = True
            except OSError:
                continue
        return grew


class StreamMonitor:
    """Thread-safe 4-signal observer with WorkUnitProgressVerifier and lease-lost hard abort."""

    def __init__(
        self,
        *,
        idle_timeout_seconds: float = 240.0,
        first_event_grace_seconds: float = 0.0,
        loop_repeat_threshold: int = 4,
        loop_error_threshold: int = 6,
        window_size: int = 10,
        window_repeat_limit: int | None = None,
        consecutive_error_limit: int = 0,
        error_rate_window: int = 12,
        error_rate_threshold: float = 0.75,
        max_steps_without_output: int = 0,
        max_cost_usd: float = 0.0,
        watch_paths: Iterable[str | Path] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._idle_s = max(0.0, float(idle_timeout_seconds))
        self._first_grace_s = max(0.0, float(first_event_grace_seconds))
        rep_base = loop_repeat_threshold if window_repeat_limit is None else window_repeat_limit
        self._rep_lim = max(2, int(rep_base)) if rep_base and rep_base > 0 else 0
        self._err_lim = max(2, int(loop_error_threshold)) if loop_error_threshold > 0 else 0
        self._consec_err_lim = max(2, int(consecutive_error_limit)) if consecutive_error_limit > 0 else 0
        self._err_rate_win, self._err_rate_thresh = max(4, int(error_rate_window)), float(error_rate_threshold)
        self._max_no_out, self._max_cost_usd = max(0, int(max_steps_without_output)), max(0.0, float(max_cost_usd))
        self._on_progress, self._clock, self._lock = on_progress, clock or time.monotonic, threading.Lock()
        self._started = self._last_activity = self._last_progress_at = self._clock()
        self._received_any_event, self._progress_count, self._last_lease_grant_count = False, 0, 0
        self._steps_without_output, self._est_cost_usd = 0, 0.0
        self.last_step, self.last_tool, self._last_sig, self._prev_err_sig = 0, "", "", ""
        self._call_window: deque[str] = deque(maxlen=max(4, int(window_size)))
        self._err_window: deque[bool] = deque(maxlen=self._err_rate_win)
        self._same_err_streak = self._total_err_streak = 0
        self._watch_paths: tuple[Path, ...] = tuple(Path(p) for p in (watch_paths or ()))
        self._verifier = WorkUnitProgressVerifier()
        self._verifier.seed_paths(self._watch_paths)
        self.stop_reason = self.stop_detail = ""

    def abort(self, reason: str, detail: str = "") -> None:
        """Immediately latch an abort reason (e.g. `lease_lost`) so run_process_tree kills the child tree."""
        with self._lock:
            if not self.stop_reason:
                self.stop_reason = str(reason or "aborted")
                self.stop_detail = str(detail or reason or "aborted")

    def _poll_watch_paths_locked(self, now: float) -> bool:
        if not self._watch_paths:
            return False
        if self._verifier.check_paths(self._watch_paths):
            self._last_activity = self._last_progress_at = now
            self._received_any_event = True
            self._steps_without_output = 0
            self._progress_count += 1
            return True
        return False

    def poll_watch_paths(self) -> bool:
        with self._lock:
            return self._poll_watch_paths_locked(self._clock())

    def touch(self, source: str = "stdout") -> None:
        with self._lock:
            now = self._clock()
            self._last_activity = now
            if source == "disk":
                self._received_any_event = True
                self._last_progress_at, self._steps_without_output = now, 0
                self._progress_count += 1

    def record_cost(self, delta_or_total_usd: float, *, is_total: bool = False) -> None:
        with self._lock:
            val = float(delta_or_total_usd or 0.0)
            self._est_cost_usd = max(self._est_cost_usd, val) if is_total else (self._est_cost_usd + max(0.0, val))

    def has_forward_progress(self, window_seconds: float = 300.0) -> bool:
        with self._lock:
            now = self._clock()
            self._poll_watch_paths_locked(now)
            return (
                (not self.stop_reason)
                and self._progress_count > 0
                and (now - self._last_progress_at) <= max(1.0, float(window_seconds))
            )

    def consume_lease_progress(self, window_seconds: float = 300.0) -> bool:
        """Require fresh verified work-unit/cursor/artifact progress since the previous lease grant."""
        with self._lock:
            now = self._clock()
            self._poll_watch_paths_locked(now)
            if self.stop_reason:
                return False
            fresh = (
                self._progress_count > self._last_lease_grant_count
                and (now - self._last_progress_at) <= max(1.0, float(window_seconds))
            )
            if fresh:
                self._last_lease_grant_count = self._progress_count
                return True
            self.stop_reason = "lease_expired"
            self.stop_detail = "lease_expired: no new verified work units, cursor advance, or unseen artifact hash during lease window"
            return False

    def feed(self, ev: StreamEvent | None) -> None:
        notify: tuple[int, str] | None = None
        with self._lock:
            now = self._clock()
            self._last_activity = now
            if ev is None or self.stop_reason:
                return
            if ev.kind == "handshake":
                return
            self._received_any_event = True
            if ev.cost_usd > 0:
                self._est_cost_usd += float(ev.cost_usd)
                if self._max_cost_usd > 0.0 and self._est_cost_usd >= self._max_cost_usd:
                    self.stop_reason, self.stop_detail = "cost_fuse", f"cost_fuse: estimated cost ${self._est_cost_usd:.4f} >= limit ${self._max_cost_usd:.4f}"
                    return
            if ev.step > self.last_step:
                self.last_step, notify = ev.step, (ev.step, self.last_tool)
            if ev.kind == "tool_call":
                self._poll_watch_paths_locked(now)
                tname = (ev.tool or "tool").strip()
                self.last_tool, notify = tname, (self.last_step, tname)
                self._steps_without_output += 1
                if ev.args_hash:
                    sig = f"{tname}:{ev.args_hash}"
                    self._last_sig = sig
                    self._call_window.append(sig)
                    win_cnt = sum(1 for s in self._call_window if s == sig)
                    if self._rep_lim and win_cnt >= self._rep_lim:
                        self.stop_reason = "loop_detected"
                        self.stop_detail = f"loop detected: repeated '{tname}' with identical args {win_cnt}x in last {len(self._call_window)} calls (step {self.last_step})"
                        return
                if self._max_no_out > 0 and self._steps_without_output > self._max_no_out:
                    self.stop_reason, self.stop_detail = "zero_yield_drift", f"zero_yield_drift: {self._steps_without_output} tool steps with zero output growth (last={tname})"
            elif ev.kind == "tool_result":
                self._poll_watch_paths_locked(now)
                self._err_window.append(bool(ev.is_error))
                if ev.is_error:
                    self._total_err_streak += 1
                    cur_sig = self._last_sig or self.last_tool or "tool"
                    self._same_err_streak = (self._same_err_streak + 1) if cur_sig == self._prev_err_sig else 1
                    self._prev_err_sig = cur_sig
                    if self._err_lim and self._same_err_streak >= self._err_lim:
                        self.stop_reason, self.stop_detail = "loop_detected", f"loop detected: {self._same_err_streak} consecutive identical-target tool errors (tool={self.last_tool or 'tool'}, step {self.last_step})"
                    elif self._consec_err_lim and self._total_err_streak >= self._consec_err_lim:
                        self.stop_reason, self.stop_detail = "loop_detected", f"loop detected: {self._total_err_streak} consecutive tool errors (limit={self._consec_err_lim}, step {self.last_step})"
                    elif self._err_lim and self._total_err_streak >= (self._err_lim * 3):
                        self.stop_reason, self.stop_detail = "loop_detected", f"loop detected: {self._total_err_streak} consecutive tool errors with zero successes (last={self.last_tool or 'tool'}, step {self.last_step})"
                    elif self._err_lim and len(self._err_window) >= self._err_rate_win and (sum(self._err_window) / len(self._err_window)) >= self._err_rate_thresh:
                        pct = int(round(100 * sum(self._err_window) / len(self._err_window)))
                        self.stop_reason, self.stop_detail = "loop_detected", f"loop detected: {pct}% tool error rate over last {len(self._err_window)} results (step {self.last_step})"
                else:
                    # F03 fix: read-only unique tool successes NEVER zero _steps_without_output or forge lease progress!
                    self._same_err_streak = self._total_err_streak = 0
                    self._prev_err_sig = ""
            elif ev.kind == "final":
                self._same_err_streak = self._total_err_streak = 0
                self._call_window.clear()
                self._last_progress_at = now
                self._progress_count += 1
        if notify and self._on_progress:
            try:
                self._on_progress(notify[0], notify[1])
            except Exception:
                pass

    def check_abort(self) -> tuple[str, str]:
        with self._lock:
            now = self._clock()
            self._poll_watch_paths_locked(now)
            if self.stop_reason:
                return self.stop_reason, self.stop_detail
            if self._max_cost_usd > 0.0 and self._est_cost_usd >= self._max_cost_usd:
                self.stop_reason, self.stop_detail = "cost_fuse", f"cost_fuse: estimated cost ${self._est_cost_usd:.4f} >= limit ${self._max_cost_usd:.4f}"
                return self.stop_reason, self.stop_detail
            eff_idle = max(self._idle_s, self._first_grace_s) if (not self._received_any_event and self._first_grace_s > 0.0) else self._idle_s
            if eff_idle > 0.0 and (now - self._last_activity) >= eff_idle:
                idle = now - self._last_activity
                self.stop_reason = "stalled"
                self.stop_detail = f"stalled: zero output for {idle:.0f}s" + (f" at step {self.last_step}" if self.last_step > 0 else "") + (f" ({self.last_tool})" if self.last_tool else "")
                return self.stop_reason, self.stop_detail
            return "", ""

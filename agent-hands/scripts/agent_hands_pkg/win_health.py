"""Win32 CommitFree watermarks, process epoch verification, Windows Job Objects, and managed HWND checks."""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any, Callable

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_BYTES_PER_GIB = 1024 ** 3


def utc_now(now_utc: dt.datetime | None = None) -> dt.datetime:
    if now_utc is None:
        return dt.datetime.now(dt.timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=dt.timezone.utc)
    return now_utc.astimezone(dt.timezone.utc)


def to_iso_utc(ts: dt.datetime | None = None) -> str:
    return utc_now(ts).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso_utc(raw: str | None) -> dt.datetime | None:
    txt = (raw or "").strip()
    if not txt:
        return None
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(txt)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _probe_memory_native() -> dict[str, Any]:
    """Query OS virtual commit headroom (Win32 GlobalMemoryStatusEx: ~0.01ms)."""
    if sys.platform == "win32":
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
        if ok:
            total_commit = int(st.ullTotalPageFile)
            avail_commit = int(st.ullAvailPageFile)
            used_commit = max(0, total_commit - avail_commit)
            return {
                "supported": True,
                "source": "win32_GlobalMemoryStatusEx",
                "commit_limit_bytes": total_commit,
                "commit_free_bytes": avail_commit,
                "commit_used_bytes": used_commit,
                "phys_total_bytes": int(st.ullTotalPhys),
                "phys_avail_bytes": int(st.ullAvailPhys),
            }

    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        vals: dict[str, int] = {}
        try:
            for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
                if ":" not in line:
                    continue
                k, rest = line.split(":", 1)
                parts = rest.strip().split()
                if parts and parts[0].isdigit():
                    vals[k.strip()] = int(parts[0]) * 1024
            limit = vals.get("CommitLimit") or vals.get("MemTotal") or 0
            used = vals.get("Committed_AS") or max(0, limit - vals.get("MemAvailable", 0))
            free = max(0, limit - used) if limit else vals.get("MemAvailable", 0)
            return {
                "supported": True,
                "source": "linux_proc_meminfo",
                "commit_limit_bytes": limit,
                "commit_free_bytes": free,
                "commit_used_bytes": used,
                "phys_total_bytes": vals.get("MemTotal", 0),
                "phys_avail_bytes": vals.get("MemAvailable", 0),
            }
        except OSError:
            pass

    return {
        "supported": False,
        "source": "fallback_unknown",
        "commit_limit_bytes": 16 * _BYTES_PER_GIB,
        "commit_free_bytes": 8 * _BYTES_PER_GIB,
        "commit_used_bytes": 8 * _BYTES_PER_GIB,
        "phys_total_bytes": 16 * _BYTES_PER_GIB,
        "phys_avail_bytes": 8 * _BYTES_PER_GIB,
    }


def get_commit_free_info(
    *,
    green_gib: float = 6.0,
    yellow_gib: float = 2.0,
    memory_probe_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate 3-tier CommitFree admission watermark (green >= 6 GiB, yellow 2-6 GiB, red < 2 GiB)."""
    raw = (memory_probe_fn or _probe_memory_native)()
    free_b = int(raw.get("commit_free_bytes") or 0)
    limit_b = int(raw.get("commit_limit_bytes") or 0)
    used_b = int(raw.get("commit_used_bytes") or max(0, limit_b - free_b))
    phys_total_b = int(raw.get("phys_total_bytes") or 0)
    phys_avail_b = int(raw.get("phys_avail_bytes") or 0)

    free_gib = round(free_b / _BYTES_PER_GIB, 3)
    limit_gib = round(limit_b / _BYTES_PER_GIB, 3)
    used_gib = round(used_b / _BYTES_PER_GIB, 3)
    ratio_pct = round((used_b / limit_b) * 100.0, 2) if limit_b > 0 else 0.0

    if free_gib >= float(green_gib):
        level = "green"
    elif free_gib >= float(yellow_gib):
        level = "yellow"
    else:
        level = "red"

    return {
        "supported": bool(raw.get("supported", True)),
        "source": str(raw.get("source") or "custom"),
        "level": level,
        "commit_free_gib": free_gib,
        "commit_limit_gib": limit_gib,
        "commit_used_gib": used_gib,
        "commit_ratio_pct": ratio_pct,
        "phys_total_gib": round(phys_total_b / _BYTES_PER_GIB, 3),
        "phys_avail_gib": round(phys_avail_b / _BYTES_PER_GIB, 3),
        "green_threshold_gib": float(green_gib),
        "yellow_threshold_gib": float(yellow_gib),
        "allow_new_chromium": level != "red",
        "serialize_headless": level == "yellow",
        "reap_orphans_first": level in ("yellow", "red"),
    }


def get_system_boot_epoch_seconds() -> int:
    """Return an approximate system boot timestamp (epoch seconds, bucketed to 60s to avoid drift)."""
    now_s = time.time()
    if sys.platform == "win32":
        import ctypes

        try:
            ctypes.windll.kernel32.GetTickCount64.restype = ctypes.c_ulonglong
            uptime_s = float(ctypes.windll.kernel32.GetTickCount64()) / 1000.0
            boot_s = max(0.0, now_s - uptime_s)
            return int(round(boot_s / 60.0) * 60)
        except Exception:
            return 0
    uptime_file = Path("/proc/uptime")
    if uptime_file.is_file():
        try:
            uptime_s = float(uptime_file.read_text(encoding="utf-8").split()[0])
            boot_s = max(0.0, now_s - uptime_s)
            return int(round(boot_s / 60.0) * 60)
        except Exception:
            return 0
    return 0


def get_process_create_time_100ns(pid: int) -> int | None:
    """Return exact Win32 FILETIME creation epoch (100ns ticks) for a live process, or None if dead."""
    pid_i = int(pid or 0)
    if pid_i <= 0:
        return None
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_i)
        if not handle:
            return None
        try:
            exit_code = wintypes.DWORD(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                if int(exit_code.value) != STILL_ACTIVE:
                    return None
            creation = wintypes.FILETIME()
            exit_ft = wintypes.FILETIME()
            kernel_ft = wintypes.FILETIME()
            user_ft = wintypes.FILETIME()
            if not kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_ft),
                ctypes.byref(kernel_ft),
                ctypes.byref(user_ft),
            ):
                return None
            return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid_i, 0)
    except OSError:
        return None
    stat_path = Path(f"/proc/{pid_i}/stat")
    if stat_path.is_file():
        try:
            txt = stat_path.read_text(encoding="utf-8", errors="replace")
            rp = txt.rfind(")")
            if rp != -1:
                fields = txt[rp + 2 :].split()
                if len(fields) > 19:
                    return int(fields[19])
        except Exception:
            pass
    return 1


def is_process_alive(
    pid: int,
    expected_create_time_100ns: int | None = None,
    *,
    create_time_fn: Callable[[int], int | None] | None = None,
) -> bool:
    """Verify process is running AND (when provided) matches expected creation time (guards PID reuse)."""
    pid_i = int(pid or 0)
    if pid_i <= 0:
        return False
    probe = create_time_fn or get_process_create_time_100ns
    actual = probe(pid_i)
    if actual is None:
        return False
    if expected_create_time_100ns is not None and int(expected_create_time_100ns) > 0:
        return int(actual) == int(expected_create_time_100ns)
    return True


def _setup_win32_job_structs() -> dict[str, Any]:
    import ctypes
    from ctypes import wintypes

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_longlong),
            ("TotalKernelTime", ctypes.c_longlong),
            ("ThisPeriodTotalUserTime", ctypes.c_longlong),
            ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    return {
        "EXTENDED": JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        "ACCOUNTING": JOBOBJECT_BASIC_ACCOUNTING_INFORMATION,
    }


class WindowsJobObject:
    """Real Win32 Job Object handle for deterministic process-tree containment & termination."""

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JOB_OBJECT_EXTENDED_LIMIT_CLASS = 9
    JOB_OBJECT_BASIC_ACCOUNTING_CLASS = 1

    def __init__(self, name: str | None = None, *, kill_on_close: bool = True) -> None:
        self.name = name or ""
        self.handle: int = 0
        self._closed = False
        if sys.platform != "win32":
            return
        import ctypes

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        h = kernel32.CreateJobObjectW(None, self.name or None)
        if not h:
            raise OSError(f"CreateJobObjectW failed for {self.name!r}: err={ctypes.get_last_error()}")
        self.handle = int(h)
        if kill_on_close:
            structs = _setup_win32_job_structs()
            info = structs["EXTENDED"]()
            info.BasicLimitInformation.LimitFlags = self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                ctypes.c_void_p(self.handle),
                self.JOB_OBJECT_EXTENDED_LIMIT_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                self.close()
                raise OSError(f"SetInformationJobObject failed for {self.name!r}")

    def assign_pid(self, pid: int) -> bool:
        if sys.platform != "win32" or not self.handle or self._closed:
            return False
        import ctypes

        kernel32 = ctypes.windll.kernel32
        PROCESS_SET_QUOTA = 0x0100
        PROCESS_TERMINATE = 0x0001
        ph = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, int(pid))
        if not ph:
            return False
        try:
            return bool(kernel32.AssignProcessToJobObject(ctypes.c_void_p(self.handle), ctypes.c_void_p(ph)))
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(ph))

    def active_process_count(self) -> int:
        if sys.platform != "win32" or not self.handle or self._closed:
            return 0
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        structs = _setup_win32_job_structs()
        acct = structs["ACCOUNTING"]()
        ret_len = wintypes.DWORD(0)
        ok = kernel32.QueryInformationJobObject(
            ctypes.c_void_p(self.handle),
            self.JOB_OBJECT_BASIC_ACCOUNTING_CLASS,
            ctypes.byref(acct),
            ctypes.sizeof(acct),
            ctypes.byref(ret_len),
        )
        return int(acct.ActiveProcesses) if ok else 0

    def terminate_and_wait(self, *, exit_code: int = 1, timeout_s: float = 5.0) -> dict[str, Any]:
        if sys.platform != "win32" or not self.handle or self._closed:
            return {"ok": True, "terminated": False, "active_processes_remaining": 0}
        import ctypes

        kernel32 = ctypes.windll.kernel32
        terminated = bool(kernel32.TerminateJobObject(ctypes.c_void_p(self.handle), int(exit_code)))
        deadline = time.monotonic() + max(0.2, float(timeout_s))
        remaining = self.active_process_count()
        while remaining > 0 and time.monotonic() < deadline:
            time.sleep(0.05)
            remaining = self.active_process_count()
        return {
            "ok": remaining == 0,
            "terminated": terminated,
            "active_processes_remaining": remaining,
        }

    def close(self) -> None:
        if sys.platform == "win32" and self.handle and not self._closed:
            import ctypes

            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self.handle))
        self._closed = True
        self.handle = 0


def terminate_job_and_worker_tree(
    job_object_name: str,
    worker_pids: list[int],
    *,
    timeout_s: float = 5.0,
    create_time_fn: Callable[[int], int | None] | None = None,
    runner_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Terminate named Win32 Job Object and fallback-kill all registered worker PID trees until count == 0."""
    job_terminated = False
    job_remaining = 0

    if sys.platform == "win32" and job_object_name:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        JOB_OBJECT_TERMINATE = 0x0008
        JOB_OBJECT_QUERY = 0x0004
        kernel32.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, ctypes.c_wchar_p]
        kernel32.OpenJobObjectW.restype = ctypes.c_void_p
        jh = kernel32.OpenJobObjectW(JOB_OBJECT_TERMINATE | JOB_OBJECT_QUERY, False, job_object_name)
        if jh:
            try:
                job_terminated = bool(kernel32.TerminateJobObject(ctypes.c_void_p(jh), 1))
                structs = _setup_win32_job_structs()
                acct = structs["ACCOUNTING"]()
                ret_len = wintypes.DWORD(0)
                deadline = time.monotonic() + max(0.2, float(timeout_s))
                while True:
                    ok_q = kernel32.QueryInformationJobObject(
                        ctypes.c_void_p(jh),
                        WindowsJobObject.JOB_OBJECT_BASIC_ACCOUNTING_CLASS,
                        ctypes.byref(acct),
                        ctypes.sizeof(acct),
                        ctypes.byref(ret_len),
                    )
                    job_remaining = int(acct.ActiveProcesses) if ok_q else 0
                    if job_remaining == 0 or time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
            finally:
                kernel32.CloseHandle(ctypes.c_void_p(jh))

    killed_pids: list[int] = []
    remaining_pids: list[int] = []
    run = runner_fn or subprocess.run
    clean_pids = sorted({int(p) for p in (worker_pids or []) if int(p or 0) > 0})

    for pid in clean_pids:
        if not is_process_alive(pid, create_time_fn=create_time_fn):
            continue
        if sys.platform == "win32":
            try:
                run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    stdin=subprocess.DEVNULL,
                    creationflags=_CREATE_NO_WINDOW,
                    timeout=max(2.0, float(timeout_s)),
                )
                killed_pids.append(pid)
            except Exception:
                pass
        else:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
                killed_pids.append(pid)
            except Exception:
                try:
                    os.kill(pid, signal.SIGKILL)
                    killed_pids.append(pid)
                except Exception:
                    pass

    deadline = time.monotonic() + max(0.2, float(timeout_s))
    while True:
        remaining_pids = [p for p in clean_pids if is_process_alive(p, create_time_fn=create_time_fn)]
        if not remaining_pids or time.monotonic() >= deadline:
            break
        time.sleep(0.05)

    ok_all = (job_remaining == 0) and (len(remaining_pids) == 0)
    return {
        "ok": ok_all,
        "job_object_name": job_object_name,
        "job_terminated": job_terminated,
        "job_active_remaining": job_remaining,
        "killed_pids": killed_pids,
        "remaining_pids": remaining_pids,
    }


def is_window_open(hwnd: int) -> bool:
    if sys.platform != "win32" or int(hwnd or 0) <= 0:
        return False
    import ctypes

    return bool(ctypes.windll.user32.IsWindow(int(hwnd)))


def get_window_class(hwnd: int) -> str:
    if sys.platform != "win32" or int(hwnd or 0) <= 0:
        return ""
    import ctypes

    buf = ctypes.create_unicode_buffer(256)
    ctypes.windll.user32.GetClassNameW(int(hwnd), buf, 256)
    return str(buf.value or "")


def post_close_and_verify_window(
    hwnd: int,
    *,
    timeout_s: float = 3.0,
    is_open_fn: Callable[[int], bool] | None = None,
    get_class_fn: Callable[[int], str] | None = None,
    post_close_fn: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Post WM_CLOSE to a verified window and confirm it actually disappeared."""
    h = int(hwnd)
    check_open = is_open_fn or is_window_open
    check_cls = get_class_fn or get_window_class

    if not check_open(h):
        return {"ok": True, "closed_verified": True, "already_closed": True, "hwnd": h}

    cls_name = check_cls(h)
    if post_close_fn is not None:
        posted = bool(post_close_fn(h))
    elif sys.platform == "win32":
        import ctypes

        WM_CLOSE = 0x0010
        posted = bool(ctypes.windll.user32.PostMessageW(h, WM_CLOSE, 0, 0))
    else:
        return {"ok": False, "closed_verified": False, "hwnd": h, "error": "unsupported_os"}

    if not posted:
        return {"ok": False, "closed_verified": False, "hwnd": h, "class_name": cls_name, "error": "post_close_failed"}

    deadline = time.monotonic() + max(0.1, float(timeout_s))
    still_open = check_open(h)
    while still_open and time.monotonic() < deadline:
        time.sleep(0.05)
        still_open = check_open(h)

    return {
        "ok": not still_open,
        "closed_verified": not still_open,
        "already_closed": False,
        "hwnd": h,
        "class_name": cls_name,
    }


def get_cursor_pos() -> tuple[int, int] | None:
    """Return current screen cursor coordinates (x, y) via Win32 GetCursorPos."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    pt = wintypes.POINT()
    if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        return (int(pt.x), int(pt.y))
    return None


def get_last_input_tick_ms() -> int | None:
    """Return Win32 GetLastInputInfo dwTime tick (ms) for real user mouse/keyboard input."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
        return int(lii.dwTime)
    return None


def get_foreground_hwnd() -> int:
    if sys.platform != "win32":
        return 0
    import ctypes

    return int(ctypes.windll.user32.GetForegroundWindow() or 0)


class ExplicitAssistTakeoverGuard:
    """Detect real human mouse/keyboard takeover during explicit_assist and halt dispatch immediately."""

    def __init__(
        self,
        *,
        target_hwnd: int = 0,
        tolerance_px: int = 12,
        cursor_fn: Callable[[], tuple[int, int] | None] | None = None,
        last_input_fn: Callable[[], int | None] | None = None,
        foreground_fn: Callable[[], int] | None = None,
    ) -> None:
        self.target_hwnd = int(target_hwnd or 0)
        self.tolerance_px = max(1, int(tolerance_px))
        self.cursor_fn = cursor_fn or get_cursor_pos
        self.last_input_fn = last_input_fn or get_last_input_tick_ms
        self.foreground_fn = foreground_fn or get_foreground_hwnd
        self.baseline_cursor: tuple[int, int] | None = None
        self.baseline_input_tick: int | None = None
        self.halted: bool = False
        self.halt_reason: str = ""
        self.capture_baseline()

    def capture_baseline(self) -> dict[str, Any]:
        """Record baseline cursor position and OS input tick before an agent dispatch step."""
        self.baseline_cursor = self.cursor_fn()
        self.baseline_input_tick = self.last_input_fn()
        return {
            "baseline_cursor": list(self.baseline_cursor) if self.baseline_cursor else None,
            "baseline_input_tick": self.baseline_input_tick,
        }

    def check_takeover(self) -> dict[str, Any]:
        """Check whether the user moved the mouse or pressed a key since the baseline."""
        if self.halted:
            return {
                "takeover_detected": True,
                "error_code": "human_mouse_takeover_detected",
                "reason": self.halt_reason or "already_halted",
            }
        cur_pos = self.cursor_fn()
        cur_tick = self.last_input_fn()
        fg = int(self.foreground_fn() or 0)

        delta_px = 0
        cursor_moved = False
        if self.baseline_cursor is not None and cur_pos is not None:
            dx = abs(int(cur_pos[0]) - int(self.baseline_cursor[0]))
            dy = abs(int(cur_pos[1]) - int(self.baseline_cursor[1]))
            delta_px = max(dx, dy)
            if delta_px >= self.tolerance_px:
                cursor_moved = True

        input_advanced = False
        if self.baseline_input_tick is not None and cur_tick is not None:
            if int(cur_tick) != int(self.baseline_input_tick):
                input_advanced = True

        if cursor_moved or input_advanced:
            self.halted = True
            reason_parts: list[str] = []
            if cursor_moved:
                reason_parts.append(f"cursor_moved_{delta_px}px")
            if input_advanced:
                reason_parts.append(f"last_input_tick_advanced:{self.baseline_input_tick}->{cur_tick}")
            self.halt_reason = "+".join(reason_parts)
            return {
                "takeover_detected": True,
                "error_code": "human_mouse_takeover_detected",
                "reason": self.halt_reason,
                "baseline_cursor": list(self.baseline_cursor) if self.baseline_cursor else None,
                "current_cursor": list(cur_pos) if cur_pos else None,
                "delta_px": delta_px,
                "baseline_input_tick": self.baseline_input_tick,
                "current_input_tick": cur_tick,
                "foreground_hwnd": fg,
                "target_hwnd": self.target_hwnd,
            }

        return {
            "takeover_detected": False,
            "delta_px": delta_px,
            "current_cursor": list(cur_pos) if cur_pos else None,
            "current_input_tick": cur_tick,
            "foreground_hwnd": fg,
        }

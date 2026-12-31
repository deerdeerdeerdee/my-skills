"""Cross-platform process lifecycle supervisor: boot ID, PID liveness, tree kill, and signal cleanup."""
from __future__ import annotations

import atexit
import ctypes
import datetime as dt
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_PROCS: set[subprocess.Popen[Any]] = set()
_HOOKS_INSTALLED = False


def host_boot_id() -> str:
    """Return a stable identifier for the current OS boot (survives across processes, changes on reboot)."""
    if sys.platform == "win32":
        try:
            uptime_ms = int(ctypes.windll.kernel32.GetTickCount64())
            boot_epoch = int(time.time() - (uptime_ms / 1000.0))
            # Bucket to 120s so minor clock/monotonic drift never looks like a reboot
            return f"win-{boot_epoch // 120}"
        except Exception:
            pass
    else:
        stat_p = Path("/proc/stat")
        if stat_p.is_file():
            try:
                for line in stat_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("btime "):
                        return f"posix-{line.split()[1]}"
            except OSError:
                pass
    return f"boot-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d')}"


def is_pid_alive(pid: int) -> bool:
    """Return True iff an OS process with `pid` is currently running."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return int(code.value) == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def terminate_process_tree(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


def _cleanup_all_active() -> None:
    with _ACTIVE_LOCK:
        procs = list(_ACTIVE_PROCS)
        _ACTIVE_PROCS.clear()
    for p in procs:
        terminate_process_tree(p)


def _install_cleanup_hooks() -> None:
    global _HOOKS_INSTALLED
    if _HOOKS_INSTALLED:
        return
    _HOOKS_INSTALLED = True
    atexit.register(_cleanup_all_active)
    if threading.current_thread() is threading.main_thread():
        for sig_name in ("SIGTERM", "SIGINT"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            prev = signal.getsignal(sig)

            def _handler(signum: int, frame: Any, _prev: Any = prev) -> None:
                _cleanup_all_active()
                if callable(_prev):
                    _prev(signum, frame)
                else:
                    raise SystemExit(128 + signum)

            try:
                signal.signal(sig, _handler)
            except (ValueError, OSError):
                pass


def run_process_tree(
    cmd: list[str] | str,
    *,
    cwd: Path,
    timeout_seconds: float,
    stdin_text: str | None = None,
    shell: bool = False,
    env_extra: dict[str, str] | None = None,
    log_path: Path | None = None,
    on_stdout_line: Any = None,
    on_stderr_line: Any = None,
    abort_check: Any = None,
    soft_lease_seconds: float | None = None,
    lease_extend_seconds: float = 0.0,
    hard_ceiling_seconds: float | None = None,
    can_extend_lease: Any = None,
    on_lease_extend: Any = None,
    on_heartbeat_tick: Any = None,
    heartbeat_tick_interval: float = 60.0,
    poll_interval_seconds: float = 0.2,
) -> tuple[int, str, str, bool, float]:
    """Run a child command (agent or shell), enforce adaptive lease + live stream monitor, and guarantee tree cleanup."""
    _install_cleanup_hooks()
    t0 = time.monotonic()
    env = ({**os.environ, **env_extra}) if env_extra else None
    kwargs: dict[str, Any] = {
        "shell": shell, "cwd": str(cwd), "env": env,
        "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
        "text": True, "encoding": "utf-8", "errors": "replace",
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **kwargs)
    with _ACTIVE_LOCK:
        _ACTIVE_PROCS.add(proc)
    try:
        if not any(x is not None for x in (on_stdout_line, on_stderr_line, abort_check, soft_lease_seconds, on_heartbeat_tick)):
            try:
                stdout, stderr = proc.communicate(input=stdin_text, timeout=max(1.0, float(timeout_seconds)))
                rc, timed_out = proc.returncode, False
            except subprocess.TimeoutExpired:
                terminate_process_tree(proc)
                try:
                    stdout, stderr = proc.communicate(timeout=5)
                except Exception:
                    stdout, stderr = "", ""
                rc, timed_out = -1, True
                if not stderr.strip():
                    stderr = f"timed out after {int(timeout_seconds)}s"
        else:
            out_chunks: list[str] = []
            err_chunks: list[str] = []

            def _feed_stdin() -> None:
                try:
                    if proc.stdin is not None:
                        if stdin_text is not None:
                            proc.stdin.write(stdin_text)
                        proc.stdin.close()
                except OSError:
                    pass

            def _drain(stream: Any, bucket: list[str], cb: Any) -> None:
                if stream is None:
                    return
                try:
                    for line in iter(stream.readline, ""):
                        bucket.append(line)
                        if cb is not None:
                            try:
                                cb(line)
                            except Exception:
                                pass
                except Exception:
                    pass
                finally:
                    try:
                        stream.close()
                    except OSError:
                        pass

            if stdin_text is not None:
                threading.Thread(target=_feed_stdin, daemon=True).start()
            t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks, on_stdout_line), daemon=True)
            t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks, on_stderr_line), daemon=True)
            t_out.start()
            t_err.start()

            init_lease = float(soft_lease_seconds) if (soft_lease_seconds is not None and soft_lease_seconds > 0) else float(timeout_seconds)
            deadline = t0 + max(0.2, init_lease)
            hard_deadline = t0 + max(0.2, max(init_lease, float(hard_ceiling_seconds or timeout_seconds)))
            last_hb, hb_iv, poll_iv = t0, max(0.02, float(heartbeat_tick_interval)), max(0.02, min(0.5, float(poll_interval_seconds)))
            timed_out = aborted = False
            while proc.poll() is None:
                now = time.monotonic()
                if on_heartbeat_tick is not None and (now - last_hb) >= hb_iv:
                    last_hb = now
                    try:
                        on_heartbeat_tick(now - t0)
                    except Exception:
                        pass
                if abort_check is not None and abort_check()[0]:
                    aborted = True
                    terminate_process_tree(proc)
                    break
                if now >= deadline:
                    if soft_lease_seconds is not None and lease_extend_seconds > 0 and deadline < hard_deadline and callable(can_extend_lease) and can_extend_lease():
                        deadline = min(hard_deadline, now + float(lease_extend_seconds))
                        if callable(on_lease_extend):
                            try:
                                on_lease_extend(deadline - t0)
                            except Exception:
                                pass
                    else:
                        timed_out = True
                        terminate_process_tree(proc)
                        break
                time.sleep(poll_iv)
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            stdout, stderr = "".join(out_chunks), "".join(err_chunks)
            rc = -1 if (timed_out or aborted) else int(proc.returncode or 0)
            if timed_out and not stderr.strip():
                stderr = f"timed out after {int(time.monotonic() - t0)}s"
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_PROCS.discard(proc)

    elapsed = time.monotonic() - t0
    if log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(
                f"exit_code={rc} timed_out={timed_out} elapsed={elapsed:.3f}s\n"
                f"=== STDERR ===\n{stderr or ''}\n=== STDOUT ===\n{stdout or ''}\n",
                encoding="utf-8",
            )
        except OSError:
            pass
    return rc, stdout or "", stderr or "", timed_out, elapsed


def spawn_detached_cli(argv: list[str]) -> int:
    """Spawn `python -m agent_scheduler.cli ...` detached without console flash."""
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen([sys.executable, "-m", "agent_scheduler.cli", *argv], **kwargs).pid

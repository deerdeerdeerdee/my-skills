"""Detached warm Chrome window launcher (escapes caller Job Object on Windows)."""
from __future__ import annotations

from pathlib import Path
import subprocess
import time
from typing import Any, Callable
from urllib.parse import urlparse
import uuid

from .config import detect_os_name, hands_home_dir
from .detect import detect_system_browsers
from .profiles import validate_profile_allowed

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _validate_urls(urls: list[str], max_tabs: int) -> list[str]:
    clean: list[str] = []
    for raw in urls or []:
        u = str(raw or "").strip()
        if not u:
            continue
        parsed = urlparse(u)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"Only valid http:// or https:// URLs are allowed, got: {u!r}")
        clean.append(u)
    if not clean:
        raise ValueError("At least one valid http/https URL is required.")
    if len(clean) > max_tabs:
        raise ValueError(f"Requested {len(clean)} tabs exceeds max_tabs_per_gate_window={max_tabs}.")
    return clean


def _win_cmd_quote(val: str) -> str:
    return '"' + str(val).replace('"', '""') + '"'


def open_warm_window(
    urls: list[str],
    *,
    profile_dir: str = "",
    config: dict[str, Any] | None = None,
    home_dir: Path | None = None,
    dry_run: bool = False,
    os_name: str | None = None,
    runner_fn: Callable[..., Any] | None = None,
    popen_fn: Callable[..., Any] | None = None,
    path_exists: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Open URLs in a new detached window of an allowlisted warm Chrome profile."""
    cfg = config or {}
    norm_os = detect_os_name(os_name or cfg.get("os"))
    wp = cfg.get("warm_profiles") or {}
    max_tabs = int(wp.get("max_tabs_per_gate_window") or 5)

    chosen_profile = validate_profile_allowed(profile_dir, cfg)
    clean_urls = _validate_urls(urls, max_tabs)

    cfg_chrome = str((cfg.get("system_browsers") or {}).get("chrome") or "").strip()
    if cfg_chrome and (path_exists(cfg_chrome) if path_exists else Path(cfg_chrome).is_file()):
        chrome_bin = cfg_chrome
    else:
        detected = detect_system_browsers(os_name=norm_os, path_exists=path_exists)
        chrome_bin = detected.get("chrome") or cfg_chrome
    if not chrome_bin:
        raise FileNotFoundError("System Google Chrome executable not found. Run `agent-hands doctor`.")

    chrome_args = [chrome_bin, f"--profile-directory={chosen_profile}", "--new-window", *clean_urls]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "os": norm_os,
            "profile_dir": chosen_profile,
            "executable": chrome_bin,
            "urls": clean_urls,
            "command": chrome_args,
            "detached": True,
            "note": "Dry-run only; no window launched.",
        }

    if norm_os == "windows":
        tmp_dir = hands_home_dir(home_dir) / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        task_name = f"AgentHandsWarm_{uuid.uuid4().hex[:8]}"
        cmd_file = tmp_dir / f"{task_name}.cmd"
        url_str = " ".join(_win_cmd_quote(u) for u in clean_urls)
        script = (
            "@echo off\n"
            f'start "" {_win_cmd_quote(chrome_bin)} '
            f'--profile-directory={_win_cmd_quote(chosen_profile)} --new-window {url_str}\n'
        )
        cmd_file.write_text(script, encoding="utf-8", newline="\r\n")
        run = runner_fn or subprocess.run
        kwargs = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "stdin": subprocess.DEVNULL,
            "creationflags": _CREATE_NO_WINDOW,
        }
        r_create = run(
            ["schtasks", "/Create", "/TN", task_name, "/TR", str(cmd_file), "/SC", "ONCE", "/ST", "23:59", "/F"],
            **kwargs,
        )
        if getattr(r_create, "returncode", 1) != 0:
            err = (getattr(r_create, "stderr", "") or getattr(r_create, "stdout", "")).strip()
            raise RuntimeError(f"schtasks /Create failed: {err}")
        r_run = run(["schtasks", "/Run", "/TN", task_name], **kwargs)
        if runner_fn is None:
            time.sleep(2.5)
        run(["schtasks", "/Delete", "/TN", task_name, "/F"], **kwargs)
        if getattr(r_run, "returncode", 1) != 0:
            err = (getattr(r_run, "stderr", "") or getattr(r_run, "stdout", "")).strip()
            raise RuntimeError(f"schtasks /Run failed: {err}")
        return {
            "ok": True,
            "dry_run": False,
            "os": norm_os,
            "profile_dir": chosen_profile,
            "executable": chrome_bin,
            "urls": clean_urls,
            "detached": True,
            "launcher": "schtasks_escape",
            "task_name": task_name,
            "note": "Detached warm Chrome window launched via one-shot schtasks; will not auto-close on idle. Bind via cua-driver list_windows.",
        }

    popen = popen_fn or subprocess.Popen
    proc = popen(
        chrome_args,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    return {
        "ok": True,
        "dry_run": False,
        "os": norm_os,
        "profile_dir": chosen_profile,
        "executable": chrome_bin,
        "urls": clean_urls,
        "pid": getattr(proc, "pid", None),
        "detached": True,
        "launcher": "posix_setsid",
        "note": "Detached warm Chrome window launched; will not auto-close on idle.",
    }


def _win_post_close_chromium_hwnd(window_id: int) -> dict[str, Any]:
    """Send WM_CLOSE only to a verified Chromium top-level HWND (never touches other windows)."""
    import ctypes

    user32 = ctypes.windll.user32
    hwnd = int(window_id)
    if not user32.IsWindow(hwnd):
        raise ValueError(f"Window handle {hwnd} does not exist or is already closed.")
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    cls_name = buf.value or ""
    if not cls_name.startswith("Chrome_WidgetWin_"):
        raise PermissionError(
            f"Refusing to close non-Chromium window {hwnd} (class={cls_name!r})."
        )
    wm_close = 0x0010
    posted = bool(user32.PostMessageW(hwnd, wm_close, 0, 0))
    if not posted:
        raise RuntimeError(f"PostMessageW(WM_CLOSE) failed for window_id={hwnd}.")
    return {"posted": True, "class_name": cls_name}


def close_warm_window(
    window_id: int,
    *,
    dry_run: bool = False,
    os_name: str | None = None,
    win_close_fn: Callable[[int], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Gracefully close ONLY one exact browser window_id (never terminates the browser process)."""
    hwnd = int(window_id)
    if hwnd <= 0:
        raise ValueError(f"window_id must be a positive integer, got: {window_id!r}")
    norm_os = detect_os_name(os_name)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "os": norm_os,
            "window_id": hwnd,
            "action": "wm_close" if norm_os == "windows" else "close_window",
            "note": "Dry-run only; window not closed.",
        }
    if norm_os == "windows":
        fn = win_close_fn or _win_post_close_chromium_hwnd
        res = fn(hwnd)
        return {
            "ok": True,
            "dry_run": False,
            "os": norm_os,
            "window_id": hwnd,
            "action": "wm_close",
            **res,
            "note": "Sent WM_CLOSE strictly to this single Chromium window_id; sibling windows remain untouched.",
        }
    raise RuntimeError(
        f"close-window via native HWND is currently implemented on Windows; on {norm_os}, close via cua-driver."
    )

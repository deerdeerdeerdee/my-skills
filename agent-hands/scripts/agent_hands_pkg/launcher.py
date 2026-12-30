"""Detached warm Chrome window launcher & managed-window-only closer."""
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
from .state_store import HandsStateStore
from .win_health import get_commit_free_info, post_close_and_verify_window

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


def _win_list_chromium_hwnds() -> list[int]:
    """List visible top-level Chromium window HWNDs (excluding invisible helper windows)."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    found: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        if user32.GetWindowTextLengthW(hwnd) <= 0:
            return True
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, buf, 256)
        if (buf.value or "").startswith("Chrome_WidgetWin_"):
            found.append(int(hwnd))
        return True

    user32.EnumWindows(_enum_cb, 0)
    return found


def _win_get_foreground_hwnd() -> int:
    import ctypes

    return int(ctypes.windll.user32.GetForegroundWindow() or 0)


def _win_send_to_bottom_and_restore(new_hwnds: list[int], prev_foreground_hwnd: int) -> dict[str, Any]:
    """Push newly created Chromium HWNDs to HWND_BOTTOM (non-minimized) and restore previous foreground."""
    import ctypes

    user32 = ctypes.windll.user32
    hwnd_bottom = 1
    swp_nosize = 0x0001
    swp_nomove = 0x0002
    swp_noactivate = 0x0010
    flags = swp_nosize | swp_nomove | swp_noactivate

    lowered: list[int] = []
    for hwnd in new_hwnds:
        if user32.IsWindow(hwnd):
            if user32.SetWindowPos(hwnd, hwnd_bottom, 0, 0, 0, 0, flags):
                lowered.append(int(hwnd))

    restored_fg = False
    if prev_foreground_hwnd and prev_foreground_hwnd not in new_hwnds and user32.IsWindow(prev_foreground_hwnd):
        try:
            restored_fg = bool(user32.SetForegroundWindow(prev_foreground_hwnd))
        except Exception:
            restored_fg = False

    return {
        "lowered_window_ids": lowered,
        "restored_foreground": restored_fg,
        "previous_foreground_hwnd": int(prev_foreground_hwnd or 0),
    }


def open_warm_window(
    urls: list[str],
    *,
    profile_dir: str = "",
    config: dict[str, Any] | None = None,
    home_dir: Path | None = None,
    dry_run: bool = False,
    background: bool = False,
    os_name: str | None = None,
    runner_fn: Callable[..., Any] | None = None,
    popen_fn: Callable[..., Any] | None = None,
    path_exists: Callable[[str], bool] | None = None,
    win_list_fn: Callable[[], list[int]] | None = None,
    win_fg_fn: Callable[[], int] | None = None,
    win_lower_fn: Callable[[list[int], int], dict[str, Any]] | None = None,
    store: HandsStateStore | None = None,
    lease_id: str = "",
    generation: int = 0,
    ownership: str = "hands_work_window",
    memory_probe_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Open URLs in a new detached window of an allowlisted warm Chrome profile & register managed HWNDs."""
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
            "background": bool(background),
            "note": "Dry-run only; no window launched.",
        }

    thresholds = cfg.get("commit_free_thresholds") or {}
    mem = get_commit_free_info(
        green_gib=float(thresholds.get("green_gib", 6.0)),
        yellow_gib=float(thresholds.get("yellow_gib", 2.0)),
        memory_probe_fn=memory_probe_fn,
    )
    active_store: HandsStateStore | None = store
    if active_store is None and (home_dir is not None or (runner_fn is None and popen_fn is None)):
        active_store = HandsStateStore(home_dir=home_dir)
    if mem["reap_orphans_first"] and active_store is not None:
        from .fencing import create_production_fencer

        create_production_fencer(active_store, home_dir=home_dir, memory_probe_fn=memory_probe_fn).reap_ephemeral_resources(
            only_orphans=True
        )
    if not mem["allow_new_chromium"]:
        raise RuntimeError(
            f"deferred_low_commit: CommitFree={mem['commit_free_gib']} GiB < {mem['yellow_threshold_gib']} GiB red line; refusing to launch new warm Chrome window."
        )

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
        before_hwnds: set[int] = set()
        prev_fg = 0
        should_track_hwnds = bool(background or win_list_fn is not None or runner_fn is None)
        if should_track_hwnds:
            list_fn = win_list_fn or _win_list_chromium_hwnds
            fg_fn = win_fg_fn or _win_get_foreground_hwnd
            try:
                before_hwnds = set(list_fn())
                prev_fg = int(fg_fn() or 0)
            except Exception:
                before_hwnds = set()
                prev_fg = 0

        r_create = run(
            ["schtasks", "/Create", "/TN", task_name, "/TR", str(cmd_file), "/SC", "ONCE", "/ST", "23:59", "/F"],
            **kwargs,
        )
        if getattr(r_create, "returncode", 1) != 0:
            err = (getattr(r_create, "stderr", "") or getattr(r_create, "stdout", "")).strip()
            raise RuntimeError(f"schtasks /Create failed: {err}")
        r_run = run(["schtasks", "/Run", "/TN", task_name], **kwargs)

        new_hwnds: list[int] = []
        lower_info: dict[str, Any] = {}
        if getattr(r_run, "returncode", 1) == 0 and should_track_hwnds:
            list_fn = win_list_fn or _win_list_chromium_hwnds
            lower_fn = win_lower_fn or _win_send_to_bottom_and_restore
            max_polls = 30 if runner_fn is None else 2
            for _ in range(max_polls):
                if runner_fn is None:
                    time.sleep(0.15)
                try:
                    cur = list_fn()
                except Exception:
                    cur = []
                diff = [h for h in cur if h not in before_hwnds]
                if diff:
                    new_hwnds = diff
                    if background:
                        try:
                            lower_info = lower_fn(new_hwnds, prev_fg)
                        except Exception as exc:
                            lower_info = {"error": str(exc)}
                    break
        elif runner_fn is None:
            time.sleep(2.5)

        run(["schtasks", "/Delete", "/TN", task_name, "/F"], **kwargs)
        if getattr(r_run, "returncode", 1) != 0:
            err = (getattr(r_run, "stderr", "") or getattr(r_run, "stdout", "")).strip()
            raise RuntimeError(f"schtasks /Run failed: {err}")

        registered_resources: list[str] = []
        if active_store is not None and new_hwnds:
            for h in new_hwnds:
                rec = active_store.register_managed_resource(
                    resource_kind="browser_window",
                    provider=f"chrome:{chosen_profile}",
                    hwnd=int(h),
                    lease_id=lease_id,
                    generation=generation,
                    ownership=ownership,
                )
                registered_resources.append(rec["resource_id"])

        out: dict[str, Any] = {
            "ok": True,
            "dry_run": False,
            "os": norm_os,
            "profile_dir": chosen_profile,
            "executable": chrome_bin,
            "urls": clean_urls,
            "detached": True,
            "background": bool(background),
            "launcher": "schtasks_escape",
            "task_name": task_name,
            "commit_free": mem,
            "note": (
                "Detached warm Chrome window launched and pushed to HWND_BOTTOM (non-minimized) with foreground restored."
                if background
                else "Detached warm Chrome window launched via one-shot schtasks; will not auto-close on idle. Bind strictly by exact (pid, window_id) via the host's mounted Computer-Use MCP."
            ),
        }
        if new_hwnds:
            out["new_window_ids"] = new_hwnds
        if registered_resources:
            out["managed_resource_ids"] = registered_resources
        if lower_info:
            out["background_result"] = lower_info
        return out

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
    """Send WM_CLOSE only to a verified Chromium top-level HWND and verify it disappeared."""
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
    res = post_close_and_verify_window(hwnd)
    if not res.get("ok"):
        raise RuntimeError(f"WM_CLOSE failed or window {hwnd} remained open.")
    return {"posted": True, "class_name": cls_name, "closed_verified": bool(res.get("closed_verified"))}


def close_warm_window(
    window_id: int,
    *,
    dry_run: bool = False,
    os_name: str | None = None,
    win_close_fn: Callable[[int], dict[str, Any]] | None = None,
    store: HandsStateStore | None = None,
    require_managed: bool = True,
) -> dict[str, Any]:
    """Gracefully close ONLY one exact browser window_id; hard-blocks unmanaged windows when store/require_managed is active."""
    hwnd = int(window_id)
    if hwnd <= 0:
        raise ValueError(f"window_id must be a positive integer, got: {window_id!r}")
    norm_os = detect_os_name(os_name)

    if store is not None or require_managed:
        if store is None:
            raise PermissionError(f"Refusing to close unmanaged window {hwnd}: managed resource ledger unavailable.")

        def _wrapped_close(h: int) -> dict[str, Any]:
            if win_close_fn is not None:
                raw = win_close_fn(h)
                return {"closed_verified": bool(raw.get("closed_verified", raw.get("posted", True))), **raw}
            return _win_post_close_chromium_hwnd(h)

        mres = store.close_managed_window(hwnd, dry_run=dry_run, close_fn=_wrapped_close)
        return {
            "ok": bool(mres.get("ok")),
            "dry_run": bool(dry_run),
            "os": norm_os,
            "window_id": hwnd,
            "action": "wm_close" if norm_os == "windows" else "close_window",
            "managed_resource_id": mres.get("resource_id", ""),
            "state": mres.get("state", ""),
            "closed_verified": bool(mres.get("closed_verified", False)),
            "note": "Closed managed Hands window and verified disappearance; personal windows remain untouched.",
        }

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
        f"close-window via native HWND is currently implemented on Windows; on {norm_os}, close ONLY that window via the host's mounted Computer-Use / Desktop GUI MCP."
    )

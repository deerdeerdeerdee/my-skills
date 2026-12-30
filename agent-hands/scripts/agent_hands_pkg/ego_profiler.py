"""Read-only local Ego Lite / Chrome memory attribution profiler & driver version capability probe."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any

from .detect import detect_cli_tools, detect_system_browsers
from .win_health import get_commit_free_info, to_iso_utc

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _classify_chromium_role(cmd_line: str) -> str:
    low = (cmd_line or "").lower()
    m = re.search(r"--type=([a-z0-9_-]+)", low)
    if not m:
        return "browser_main"
    ptype = m.group(1)
    if ptype == "renderer":
        if "--extension-process" in low:
            return "renderer_extension"
        return "renderer_tab"
    if ptype == "utility":
        sub = re.search(r"--utility-sub-type=([a-z0-9_.-]+)", low)
        return f"utility:{sub.group(1)}" if sub else "utility"
    return ptype


def sample_process_memory(process_names: tuple[str, ...] = ("ego.exe", "chrome.exe")) -> dict[str, Any]:
    """Collect read-only per-process Private Commit (PageFile), Working Set, Handles & role on Windows."""
    commit = get_commit_free_info()
    if sys.platform != "win32":
        return {"ok": True, "os": sys.platform, "commit_free": commit, "groups": {}}

    names_ps = ",".join(f"'{n.lower()}'" for n in process_names)
    ps_script = (
        "$targets = @(" + names_ps + "); "
        "$procs = Get-CimInstance Win32_Process | Where-Object { $targets -contains $_.Name.ToLower() }; "
        "$gp = @{}; Get-Process | ForEach-Object { $gp[$_.Id] = $_ }; "
        "$out = foreach ($p in $procs) { "
        "  $g = $gp[$p.ProcessId]; "
        "  [PSCustomObject]@{ "
        "    name = $p.Name; pid = [int]$p.ProcessId; ppid = [int]$p.ParentProcessId; "
        "    private_mb = if ($g) { [math]::Round($g.PrivateMemorySize64 / 1MB, 2) } else { [math]::Round($p.PrivatePageCount / 1MB, 2) }; "
        "    ws_mb = if ($g) { [math]::Round($g.WorkingSet64 / 1MB, 2) } else { [math]::Round($p.WorkingSetSize / 1MB, 2) }; "
        "    handles = if ($g) { [int]$g.HandleCount } else { [int]$p.HandleCount }; "
        "    created_utc = if ($p.CreationDate) { $p.CreationDate.ToUniversalTime().ToString('o') } else { '' }; "
        "    cmd = [string]$p.CommandLine "
        "  } "
        "}; "
        "$out | ConvertTo-Json -Depth 4 -Compress"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=_CREATE_NO_WINDOW,
        timeout=30,
    )
    raw_txt = (proc.stdout or "").strip()
    rows: list[dict[str, Any]] = []
    if raw_txt:
        parsed = json.loads(raw_txt)
        rows = parsed if isinstance(parsed, list) else [parsed]

    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = str(row.get("name") or "").lower()
        cmd = str(row.get("cmd") or "")
        role = _classify_chromium_role(cmd)
        item = {
            "pid": int(row.get("pid") or 0),
            "ppid": int(row.get("ppid") or 0),
            "role": role,
            "private_mb": float(row.get("private_mb") or 0.0),
            "ws_mb": float(row.get("ws_mb") or 0.0),
            "handles": int(row.get("handles") or 0),
            "created_utc": str(row.get("created_utc") or ""),
            "has_site_per_process": "--site-per-process" in cmd.lower(),
            "origin_hint": "",
        }
        g = groups.setdefault(
            name,
            {
                "process_count": 0,
                "total_private_mb": 0.0,
                "total_ws_mb": 0.0,
                "total_handles": 0,
                "by_role": {},
                "top_processes": [],
            },
        )
        g["process_count"] += 1
        g["total_private_mb"] = round(g["total_private_mb"] + item["private_mb"], 2)
        g["total_ws_mb"] = round(g["total_ws_mb"] + item["ws_mb"], 2)
        g["total_handles"] += item["handles"]
        br = g["by_role"].setdefault(role, {"count": 0, "private_mb": 0.0, "ws_mb": 0.0})
        br["count"] += 1
        br["private_mb"] = round(br["private_mb"] + item["private_mb"], 2)
        br["ws_mb"] = round(br["ws_mb"] + item["ws_mb"], 2)
        g["top_processes"].append(item)

    for g in groups.values():
        g["top_processes"].sort(key=lambda x: x["private_mb"], reverse=True)
        g["top_processes"] = g["top_processes"][:15]

    return {
        "ok": True,
        "sampled_at_utc": to_iso_utc(),
        "commit_free": commit,
        "groups": groups,
    }


def probe_ego_readonly_spaces(*, timeout_s: float = 15.0) -> dict[str, Any]:
    """Read-only probe of Ego Lite spaces via `ego-browser nodejs` (never opens/closes tabs or touches Space 0)."""
    ego_bin = shutil.which("ego-browser")
    if not ego_bin:
        return {"ok": False, "available": False, "reason": "ego_browser_not_found"}

    js_expr = (
        "const t0 = Date.now();"
        "const spaces = await listTaskSpaces();"
        "const out = spaces.map(s => ({"
        "  id: s.id ?? s.spaceId,"
        "  name: s.name || '',"
        "  tabCount: s.tabCount ?? (s.tabs ? s.tabs.length : (s.recentTabTitles ? s.recentTabTitles.length : null)),"
        "  recentTabTitles: (s.recentTabTitles || []).slice(0, 12),"
        "  pinned: !!s.pinned,"
        "  claimed: !!s.claimed"
        "}));"
        "console.log(JSON.stringify({elapsed_ms: Date.now() - t0, space_count: out.length, spaces: out}));"
    )
    t0 = time.perf_counter()
    try:
        cmd = ["cmd.exe", "/c", ego_bin, "nodejs", "-e", js_expr] if (sys.platform == "win32" and ego_bin.lower().endswith((".cmd", ".bat"))) else [ego_bin, "nodejs", "-e", js_expr]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
            timeout=timeout_s,
        )
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip().startswith("{")]
        if proc.returncode == 0 and lines:
            parsed = json.loads(lines[-1])
            return {
                "ok": True,
                "available": True,
                "wall_ms": wall_ms,
                **parsed,
            }
        return {
            "ok": False,
            "available": True,
            "wall_ms": wall_ms,
            "returncode": proc.returncode,
            "stderr": (proc.stderr or "")[:400],
        }
    except Exception as exc:
        return {"ok": False, "available": True, "error": str(exc)}


def _run_version_probe(cmd: list[str], timeout_s: float = 8.0) -> str:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
            timeout=timeout_s,
        )
        txt = (proc.stdout or proc.stderr or "").strip()
        return txt.splitlines()[0][:160] if txt else f"exit={proc.returncode}"
    except Exception as exc:
        return f"probe_error:{type(exc).__name__}"


def _win_file_version(exe_path: str) -> str:
    if sys.platform != "win32" or not exe_path or not Path(exe_path).is_file():
        return ""
    try:
        ps = f"(Get-Item '{exe_path}').VersionInfo.ProductVersion"
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
            timeout=8,
        )
        return (proc.stdout or "").strip()
    except Exception:
        return ""


def probe_driver_capability_matrix() -> dict[str, Any]:
    """Probe locally installed drivers, exact versions, transports, and H1/H2 verified capability boundaries."""
    tools = detect_cli_tools()
    browsers = detect_system_browsers()
    records: list[dict[str, Any]] = []

    def _cli_cmd(bin_path: str, *args: str) -> list[str]:
        if sys.platform == "win32" and bin_path.lower().endswith((".cmd", ".bat")):
            return ["cmd.exe", "/c", bin_path, *args]
        return [bin_path, *args]

    # 1. ego-browser
    ego_bin = tools.get("ego-browser", "")
    ego_ver = _run_version_probe(_cli_cmd(ego_bin, "--version")) if ego_bin else "not_installed"
    records.append(
        {
            "driver": "ego-browser",
            "installed": bool(ego_bin),
            "path": ego_bin,
            "version": ego_ver,
            "transport": "local_ipc_nodejs_eval",
            "named_session_isolation": True,
            "explicit_session_teardown": "via --session + process-tree JobObject + temp-tab close",
            "triple_verify_capable": True,
            "unattended_graduation_status": "H3_live_whatsapp_graduated_other_channels_prefill_only",
            "notes": (
                "Non-Space-0 work spaces; never closes Space 0 or pre-existing user tabs. "
                "H3 live-verified on web.whatsapp.com (last-wid-md identity, #main header anchor, "
                "composer SHA-256, narrow-viewport Enter fallback, 2026 tail-out/aria-label bubble confirmation, "
                "JobObject stop-hand fencing, and out-of-band ephemeral tab reap)."
            ),
        }
    )

    # 2. cua-driver
    cua_bin = tools.get("cua-driver", "")
    cua_ver = _run_version_probe(_cli_cmd(cua_bin, "--version")) if cua_bin else "not_installed"
    records.append(
        {
            "driver": "cua-driver",
            "installed": bool(cua_bin),
            "path": cua_bin,
            "version": cua_ver,
            "transport": "stdio_mcp_and_cli_uia_plus_isolated_cdp",
            "named_session_isolation": True,
            "explicit_session_teardown": "exact (pid, window_id) binding + isolated named profile",
            "triple_verify_capable": True,
            "unattended_graduation_status": "readonly_and_prefill_verified_write_requires_channel_verifier",
            "notes": "UIA background-only read on Chrome Default (no CDP attach on everyday Default).",
        }
    )

    # 3. agent-browser
    ab_bin = tools.get("agent-browser", "")
    ab_ver = _run_version_probe(_cli_cmd(ab_bin, "--version")) if ab_bin else "not_installed"
    records.append(
        {
            "driver": "agent-browser",
            "installed": bool(ab_bin),
            "path": ab_bin,
            "version": ab_ver,
            "transport": "stateless_cli_with_system_chrome",
            "named_session_isolation": True,
            "explicit_session_teardown": "stateless --session ahands-g<N> close + JobObject",
            "triple_verify_capable": False,
            "unattended_graduation_status": "anonymous_public_batch_only",
            "notes": "Zero private cookies; never touches logged-in profiles.",
        }
    )

    # 4. System Chrome / Edge
    for bkey in ("chrome", "edge"):
        bpath = browsers.get(bkey, "")
        records.append(
            {
                "driver": f"system-{bkey}",
                "installed": bool(bpath),
                "path": bpath,
                "version": _win_file_version(bpath) if bpath else "not_installed",
                "transport": "native_executable",
                "named_session_isolation": True,
                "explicit_session_teardown": "managed_resources HWND ledger + WM_CLOSE verify",
                "triple_verify_capable": False,
                "unattended_graduation_status": "managed_hwnd_only",
                "notes": "Personal/unmanaged windows hard-blocked from auto-close.",
            }
        )

    return {
        "ok": True,
        "probed_at_utc": to_iso_utc(),
        "commit_free": get_commit_free_info(),
        "drivers": records,
    }

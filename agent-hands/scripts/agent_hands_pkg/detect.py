"""Cross-OS soft probing for browsers, CLI drivers, and 4-host MCP registrations (read-only, zero secrets)."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
from typing import Any, Callable

from .config import detect_os_name
from .profiles import list_chrome_profiles


def _default_path_exists(p: str) -> bool:
    return bool(p) and Path(p).is_file()


def _browser_candidates(os_name: str) -> dict[str, list[str]]:
    if os_name == "windows":
        prog = os.environ.get("ProgramFiles", r"C:\Program Files")
        prog86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local_app = os.environ.get("LOCALAPPDATA", "")
        chrome_paths = [
            str(Path(prog) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            str(Path(prog86) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        ]
        if local_app:
            chrome_paths.append(str(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe"))
        edge_paths = [
            str(Path(prog86) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
            str(Path(prog) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
        ]
        firefox_paths = [
            str(Path(prog) / "Mozilla Firefox" / "firefox.exe"),
            str(Path(prog86) / "Mozilla Firefox" / "firefox.exe"),
        ]
        return {"chrome": chrome_paths, "edge": edge_paths, "firefox": firefox_paths}
    if os_name == "macos":
        return {
            "chrome": [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            ],
            "edge": ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"],
            "firefox": ["/Applications/Firefox.app/Contents/MacOS/firefox"],
        }
    return {
        "chrome": ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/usr/bin/chromium", "/usr/bin/chromium-browser"],
        "edge": ["/usr/bin/microsoft-edge", "/usr/bin/microsoft-edge-stable"],
        "firefox": ["/usr/bin/firefox"],
    }


def detect_system_browsers(
    *,
    os_name: str | None = None,
    path_exists: Callable[[str], bool] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> dict[str, str]:
    norm_os = detect_os_name(os_name)
    exists = path_exists or _default_path_exists
    which = which_fn or shutil.which
    found: dict[str, str] = {"chrome": "", "edge": "", "firefox": ""}
    cands = _browser_candidates(norm_os)
    which_names = {
        "chrome": ("google-chrome", "chrome", "chromium"),
        "edge": ("microsoft-edge", "msedge"),
        "firefox": ("firefox",),
    }
    for name, paths in cands.items():
        for p in paths:
            if exists(p):
                found[name] = p
                break
        if not found[name]:
            for w in which_names[name]:
                hit = which(w)
                if hit:
                    found[name] = hit
                    break
    return found


def detect_cli_tools(*, which_fn: Callable[[str], str | None] | None = None) -> dict[str, str]:
    which = which_fn or shutil.which
    return {
        "agent-browser": which("agent-browser") or "",
        "ego-browser": which("ego-browser") or "",
        "cua-driver": which("cua-driver") or "",
        "playwright": which("playwright") or "",
    }


def _scan_text_for_mcp(paths: list[Path], markers: tuple[str, ...]) -> tuple[bool, dict[str, bool], str]:
    present_file = ""
    flags = {m: False for m in markers}
    for p in paths:
        if p.is_dir():
            present_file = present_file or str(p)
            names = {x.name.lower() for x in p.iterdir()}
            for m in markers:
                if m.lower() in names:
                    flags[m] = True
        elif p.is_file():
            present_file = present_file or str(p)
            try:
                txt = p.read_text(encoding="utf-8", errors="replace").lower()
            except OSError:
                continue
            for m in markers:
                if m.lower() in txt or m.replace("-", "_").lower() in txt:
                    flags[m] = True
    return bool(present_file), flags, present_file


def detect_host_mcps(*, user_home: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read-only presence check for MCP server names across the 4 agent hosts (never reads secrets)."""
    home = Path(user_home) if user_home is not None else Path.home()
    markers = ("agent-hands", "cua-driver", "web-gateway", "contact-gateway")
    host_targets: dict[str, list[Path]] = {
        "antigravity": [
            home / ".gemini" / "antigravity" / "mcp",
            home / ".gemini" / "config" / "mcp_config.json",
        ],
        "codex": [home / ".codex" / "config.toml"],
        "claude": [home / ".claude.json"],
        "dsh": [
            home / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml",
            home / ".dsh" / "profiles" / "web" / "cordis.patch.yml",
            home / ".dsh" / "profiles" / "headless" / "cordis.patch.yml",
        ],
    }
    out: dict[str, dict[str, Any]] = {}
    for host, paths in host_targets.items():
        configured, flags, source = _scan_text_for_mcp(paths, markers)
        out[host] = {
            "host_detected": configured,
            "mcps": flags,
            "source_hint": source,
        }
    return out


def build_probe_report(
    config: dict[str, Any],
    *,
    os_name: str | None = None,
    user_home: Path | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    path_exists: Callable[[str], bool] | None = None,
    local_state_path: Path | None = None,
    include_host_scan: bool = True,
) -> dict[str, Any]:
    norm_os = detect_os_name(os_name or config.get("os"))
    browsers = detect_system_browsers(os_name=norm_os, path_exists=path_exists, which_fn=which_fn)
    cfg_browsers = (config.get("system_browsers") or {}) if isinstance(config, dict) else {}
    for k, v in cfg_browsers.items():
        if v and not browsers.get(k):
            browsers[k] = str(v)

    tools = detect_cli_tools(which_fn=which_fn)
    profiles = (
        list_chrome_profiles(
            local_state_path=local_state_path,
            user_home=user_home,
            os_name=norm_os,
            config=config,
        )
        if (local_state_path is not None or include_host_scan)
        else []
    )
    hosts = detect_host_mcps(user_home=user_home) if (user_home is not None or include_host_scan) else {}
    return {
        "os": norm_os,
        "system_browsers": browsers,
        "cli_tools": tools,
        "profiles": profiles,
        "hosts": hosts,
    }


def _install_hints(os_name: str) -> dict[str, str]:
    chrome_hint = {
        "windows": "winget install --id Google.Chrome -e",
        "macos": "brew install --cask google-chrome",
        "linux": "Install google-chrome-stable or chromium via your distro package manager",
    }[os_name]
    return {
        "chrome": chrome_hint,
        "agent-browser": "npm install -g agent-browser",
        "cua-driver": 'Mount stdio MCP ["cua-driver", "mcp", "--grant", "existing-profile"] in each host config',
        "ego-lite": "Optional persistent IM browser; if omitted, set account_im.provider='chrome-profile' via `agent-hands init`",
    }


def build_doctor_report(
    config: dict[str, Any],
    *,
    os_name: str | None = None,
    user_home: Path | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    path_exists: Callable[[str], bool] | None = None,
    local_state_path: Path | None = None,
    include_host_scan: bool = True,
) -> dict[str, Any]:
    probe = build_probe_report(
        config,
        os_name=os_name,
        user_home=user_home,
        which_fn=which_fn,
        path_exists=path_exists,
        local_state_path=local_state_path,
        include_host_scan=include_host_scan,
    )
    hints = _install_hints(probe["os"])
    browsers = probe["system_browsers"]
    tools = probe["cli_tools"]
    hosts = probe["hosts"]
    wp = config.get("warm_profiles") or {}
    allowed_profiles = [p for p in (wp.get("allowed") or []) if str(p).strip()]
    forbidden_profiles = [p for p in (wp.get("forbidden") or []) if str(p).strip()]

    has_sys_browser = bool(browsers.get("chrome") or browsers.get("edge") or browsers.get("firefox"))
    remediations: list[dict[str, str]] = []

    l0 = {
        "system_browser": {
            "ok": has_sys_browser,
            "chrome": browsers.get("chrome", ""),
            "edge": browsers.get("edge", ""),
            "firefox": browsers.get("firefox", ""),
        },
        "warm_profile_policy": {
            "ok": bool(allowed_profiles),
            "default_dir": str(wp.get("default_dir") or ""),
            "allowed": allowed_profiles,
            "forbidden_count": len(forbidden_profiles),
        },
    }
    if not has_sys_browser:
        remediations.append({"tier": "L0", "item": "system_browser", "command": hints["chrome"]})
    if not allowed_profiles:
        remediations.append(
            {"tier": "L0", "item": "warm_profile_policy", "command": "agent-hands init --allow-profile Default"}
        )

    cua_hosts_ready = sum(1 for h in hosts.values() if h.get("mcps", {}).get("cua-driver"))
    cua_hosts_detected = sum(1 for h in hosts.values() if h.get("host_detected"))
    cua_ok = bool(tools.get("cua-driver")) or (cua_hosts_ready > 0)
    ab_ok = bool(tools.get("agent-browser"))
    l1 = {
        "agent_browser": {"ok": ab_ok, "path": tools.get("agent-browser", "")},
        "cua_driver": {
            "ok": cua_ok,
            "cli_path": tools.get("cua-driver", ""),
            "hosts_with_mcp": f"{cua_hosts_ready}/{cua_hosts_detected}",
        },
    }
    if not ab_ok:
        remediations.append({"tier": "L1", "item": "agent-browser", "command": hints["agent-browser"]})
    if not cua_ok or (cua_hosts_detected > 0 and cua_hosts_ready < cua_hosts_detected):
        remediations.append({"tier": "L1", "item": "cua-driver", "command": hints["cua-driver"]})

    ego_ok = bool(tools.get("ego-browser"))
    im_cfg = config.get("account_im") or {}
    l2 = {
        "ego_lite": {
            "status": "present" if ego_ok else "optional_absent",
            "path": tools.get("ego-browser", ""),
        },
        "account_im_provider": str(im_cfg.get("provider") or "chrome-profile"),
        "account_im_fallback": str(im_cfg.get("fallback_provider") or "chrome-profile"),
    }
    if im_cfg.get("provider") == "ego-lite" and not ego_ok:
        remediations.append({"tier": "L2", "item": "ego-lite", "command": hints["ego-lite"]})

    return {
        "ok": bool(l0["system_browser"]["ok"]),
        "os": probe["os"],
        "L0_required": l0,
        "L1_recommended": l1,
        "L2_optional": l2,
        "hosts": hosts,
        "profiles": probe["profiles"],
        "remediation_commands": remediations,
    }

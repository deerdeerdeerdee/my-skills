"""Optional legacy SearXNG container lifecycle & clean retirement helper (retired by default in v1.0)."""
from __future__ import annotations

import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
from typing import Any, Callable, Mapping

from .config import find_template, get_state_dir
from .registry import ChannelRegistry
from .transport import detect_system_proxy, tcp_probe

KEEPALIVE_TASK_NAME = "AgentWebGateway-WSL-KeepAlive"


def _win_subprocess_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {
            "stdin": subprocess.DEVNULL,
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        }
    return {"stdin": subprocess.DEVNULL}


def _to_wsl_path(win_path: Path) -> str:
    resolved = str(win_path.resolve())
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", resolved)
    if m:
        drive = m.group(1).lower()
        rest = m.group(2).replace("\\", "/")
        return f"/mnt/{drive}/{rest}"
    return resolved.replace("\\", "/")


def _extract_existing_secret(settings_path: Path) -> str:
    if not settings_path.is_file():
        return ""
    try:
        txt = settings_path.read_text(encoding="utf-8", errors="replace")
        m = re.search(r'secret_key:\s*"([0-9a-fA-F]{32,})"', txt)
        return m.group(1) if m else ""
    except Exception:
        return ""


def _render_proxy_block(proxy_url: str) -> str:
    clean = str(proxy_url or "").strip()
    if not clean:
        return "  # No local system/env proxy detected; overseas engines run direct (or via TUN)"
    return "\n".join(["  proxies:", "    all://:", f'      - "{clean}"'])


def sync_searxng_config(
    *,
    state_dir: str | Path | None = None,
    proxy_override: str | None = None,
    force: bool = True,
    registry_proxies_fn: Callable[[], dict[str, str]] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Render ~/.web-gateway/searxng docker-compose.yml & searxng-settings.yml with dynamically detected proxy."""
    target_dir = get_state_dir(state_dir)
    sx_dir = target_dir / "searxng"
    sx_dir.mkdir(parents=True, exist_ok=True)
    compose_dst = sx_dir / "docker-compose.yml"
    settings_dst = sx_dir / "searxng-settings.yml"

    if proxy_override is not None:
        proxy_url = proxy_override.strip()
        proxy_source = "explicit" if proxy_url else "direct"
    else:
        proxy_url, proxy_source = detect_system_proxy(registry_proxies_fn=registry_proxies_fn, env=env)

    src_compose = find_template("docker-compose.searxng.yml")
    src_settings = find_template("searxng-settings.yml")

    written: list[str] = []
    if force or not compose_dst.exists():
        compose_dst.write_text(src_compose.read_text(encoding="utf-8"), encoding="utf-8")
        written.append(str(compose_dst))

    if force or not settings_dst.exists():
        existing_secret = _extract_existing_secret(settings_dst) or secrets.token_hex(32)
        raw = src_settings.read_text(encoding="utf-8")
        raw = raw.replace("REPLACE_WITH_RANDOM_HEX", existing_secret)
        raw = raw.replace("# __DYNAMIC_PROXY_BLOCK__", _render_proxy_block(proxy_url))
        settings_dst.write_text(raw, encoding="utf-8")
        written.append(str(settings_dst))

    return {
        "ok": True,
        "searxng_dir": str(sx_dir),
        "written": written,
        "proxy_detected": proxy_url or "<none/direct>",
        "proxy_source": proxy_source,
    }


def _find_base_pythonw() -> Path | None:
    if os.name != "nt":
        return None
    cand = Path(sys.base_prefix) / "pythonw.exe"
    if cand.is_file():
        return cand
    found = shutil.which("pythonw.exe")
    return Path(found) if found else None


def install_wsl_keepalive_task(
    *,
    state_dir: str | Path | None = None,
    wsl_distro: str = "Ubuntu",
    run_now: bool = True,
) -> dict[str, Any]:
    if os.name != "nt":
        return {"ok": True, "skipped": "non_windows", "task_name": KEEPALIVE_TASK_NAME}

    import winreg

    base_pyw = _find_base_pythonw()
    if not base_pyw:
        return {"ok": False, "error": "base pythonw.exe not found", "task_name": KEEPALIVE_TASK_NAME}

    target_dir = get_state_dir(state_dir)
    sx_dir = target_dir / "searxng"
    sx_dir.mkdir(parents=True, exist_ok=True)
    helper = sx_dir / "wsl_keepalive.pyw"
    helper_code = (
        '"""Silent WSL2 keep-alive wrapper for Agent Web Gateway SearXNG (no console window)."""\n'
        "import subprocess, time\n"
        f"DISTRO = {wsl_distro!r}\n"
        "FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)\n"
        "while True:\n"
        "    try:\n"
        "        subprocess.run(\n"
        "            ['wsl.exe', '-d', DISTRO, '--', '/bin/sleep', 'infinity'],\n"
        "            stdin=subprocess.DEVNULL,\n"
        "            stdout=subprocess.DEVNULL,\n"
        "            stderr=subprocess.DEVNULL,\n"
        "            creationflags=FLAGS,\n"
        "        )\n"
        "    except Exception:\n"
        "        pass\n"
        "    time.sleep(15)\n"
    )
    helper.write_text(helper_code, encoding="utf-8")

    tr_cmd = f'"{base_pyw}" "{helper}"'
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.SetValueEx(key, KEEPALIVE_TASK_NAME, 0, winreg.REG_SZ, tr_cmd)
    except OSError as exc:
        return {"ok": False, "task_name": KEEPALIVE_TASK_NAME, "error": f"HKCU Run write failed: {exc}"}

    started = False
    if run_now:
        oneshot = f"{KEEPALIVE_TASK_NAME}-Now"
        c_res = subprocess.run(
            ["schtasks", "/Create", "/TN", oneshot, "/SC", "ONCE", "/ST", "23:59", "/TR", tr_cmd, "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            **_win_subprocess_kwargs(),
        )
        if c_res.returncode == 0:
            r_res = subprocess.run(
                ["schtasks", "/Run", "/TN", oneshot],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                **_win_subprocess_kwargs(),
            )
            started = r_res.returncode == 0
            subprocess.run(
                ["schtasks", "/Delete", "/TN", oneshot, "/F"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                **_win_subprocess_kwargs(),
            )

    return {
        "ok": True,
        "method": "hkcu_run",
        "task_name": KEEPALIVE_TASK_NAME,
        "pythonw": str(base_pyw),
        "helper_script": str(helper),
        "wsl_distro": wsl_distro,
        "started": started,
    }


def remove_wsl_keepalive_task() -> dict[str, Any]:
    """Remove the Windows HKCU Run autostart entry for SearXNG WSL keepalive."""
    if os.name != "nt":
        return {"ok": True, "removed": False, "reason": "non_windows"}
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.DeleteValue(key, KEEPALIVE_TASK_NAME)
        return {"ok": True, "removed": True, "task_name": KEEPALIVE_TASK_NAME}
    except FileNotFoundError:
        return {"ok": True, "removed": False, "reason": "not_installed"}
    except OSError as exc:
        return {"ok": False, "removed": False, "error": str(exc)}


def query_wsl_keepalive_status() -> dict[str, Any]:
    if os.name != "nt":
        return {"supported": False, "installed": False}
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_READ,
        ) as key:
            val, _ = winreg.QueryValueEx(key, KEEPALIVE_TASK_NAME)
            return {
                "supported": True,
                "installed": True,
                "method": "hkcu_run",
                "task_name": KEEPALIVE_TASK_NAME,
                "command": str(val),
            }
    except FileNotFoundError:
        return {"supported": True, "installed": False, "method": "hkcu_run", "task_name": KEEPALIVE_TASK_NAME}
    except OSError as exc:
        return {"supported": True, "installed": False, "task_name": KEEPALIVE_TASK_NAME, "error": str(exc)}


def start_searxng(
    *,
    state_dir: str | Path | None = None,
    wsl_distro: str = "Ubuntu",
    proxy_override: str | None = None,
    autostart: bool = False,
) -> dict[str, Any]:
    sync_out = sync_searxng_config(state_dir=state_dir, proxy_override=proxy_override, force=True)
    sx_dir = Path(sync_out["searxng_dir"])

    if os.name == "nt":
        wsl_dir = _to_wsl_path(sx_dir)
        cmd = ["wsl.exe", "-d", wsl_distro, "--", "bash", "-lc", f"cd '{wsl_dir}' && docker compose up -d --force-recreate"]
    else:
        cmd = ["docker", "compose", "-f", str(sx_dir / "docker-compose.yml"), "up", "-d", "--force-recreate"]

    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, **_win_subprocess_kwargs())
    autostart_out = install_wsl_keepalive_task(state_dir=state_dir, wsl_distro=wsl_distro, run_now=True) if autostart else None

    import time

    reachable, lat_ms, probe_err = False, 0.0, ""
    for _ in range(10):
        reachable, lat_ms, probe_err = tcp_probe("127.0.0.1", 8888, 0.5)
        if reachable:
            break
        time.sleep(0.5)
    return {
        "ok": proc.returncode == 0,
        "sync": sync_out,
        "docker_rc": proc.returncode,
        "docker_stdout": proc.stdout.strip()[-600:],
        "docker_stderr": proc.stderr.strip()[-600:],
        "autostart": autostart_out,
        "reachable": reachable,
        "latency_ms": lat_ms,
        "probe_error": probe_err,
    }


def retire_searxng(*, state_dir: str | Path | None = None, wsl_distro: str = "Ubuntu") -> dict[str, Any]:
    """Cleanly stop & remove SearXNG Docker containers, remove Windows keepalive, and mark searxng retired."""
    target_dir = get_state_dir(state_dir)
    reg = ChannelRegistry.load(state_dir=target_dir)
    reg_res = reg.set_status("searxng", "retired")

    removed_containers: list[str] = []
    docker_errors: list[str] = []
    for cname in ("agent-web-gateway-searxng", "pengbridge-searxng"):
        if os.name == "nt":
            cmd = ["wsl.exe", "-d", wsl_distro, "--", "docker", "rm", "-f", cname]
        else:
            cmd = ["docker", "rm", "-f", cname]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, **_win_subprocess_kwargs())
            if proc.returncode == 0:
                removed_containers.append(cname)
            elif "no such container" not in (proc.stderr or "").lower():
                docker_errors.append(f"{cname}: {(proc.stderr or proc.stdout).strip()[:160]}")
        except Exception as exc:  # noqa: BLE001
            docker_errors.append(f"{cname}: {exc}")

    keepalive_res = remove_wsl_keepalive_task()
    return {
        "ok": True,
        "channel_status": reg_res,
        "removed_containers": removed_containers,
        "docker_notes": docker_errors,
        "keepalive": keepalive_res,
    }

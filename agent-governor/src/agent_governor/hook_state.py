"""Hook session state, repo `agov find` markers, and tree-safe subprocess helpers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any

from .config import GovernorConfig, to_posix


def run_tree_safe(cmd: list[str] | str, *, cwd: Path, timeout_s: float, use_shell: bool = False) -> tuple[int, str]:
    kw: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "shell": use_shell,
    }
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
        )
    else:
        kw["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kw)
    try:
        out, _ = proc.communicate(timeout=timeout_s)
        return int(proc.returncode or 0), (out or "")
    except subprocess.TimeoutExpired:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
        try:
            proc.communicate(timeout=0.3)
        except Exception:
            pass
        return 124, ""


def git_dirty_paths(repo_root: Path) -> list[str]:
    if not (repo_root / ".git").exists():
        return []
    try:
        rc, out = run_tree_safe(["git", "status", "--porcelain", "-uall"], cwd=repo_root, timeout_s=0.9)
    except OSError:
        return []
    if rc != 0 or not out:
        return []
    paths: list[str] = []
    for ln in out.splitlines():
        if len(ln) > 3:
            raw = ln[3:].strip().strip('"')
            if " -> " in raw:
                raw = raw.split(" -> ", 1)[1].strip().strip('"')
            if raw:
                paths.append(to_posix(raw))
    return paths


def hook_state_path(cfg: GovernorConfig, payload: dict[str, Any]) -> Path:
    art = str(payload.get("artifactDirectoryPath") or "").strip()
    if art:
        p = Path(art) / "scratch" / ".agov_hook_state.json"
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            return p
        except OSError:
            pass
    cfg.cache_dir.mkdir(parents=True, exist_ok=True)
    return cfg.cache_dir / ".agov_hook_state.json"


def load_hook_state(path: Path, conv_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                data = raw
        except (OSError, json.JSONDecodeError):
            data = {}
    key = conv_id or "default"
    entry = data.get(key) if isinstance(data.get(key), dict) else {}
    entry.setdefault("turn", 0)
    entry.setdefault("turn_started_at", 0.0)
    entry.setdefault("injected", {})
    entry.setdefault("modified_files", [])
    entry.setdefault("executed_cmds", [])
    entry.setdefault("stop_continuations", 0)
    entry.setdefault("agov_find_called", False)
    entry.setdefault("agov_find_turn", -1)
    entry.setdefault("agov_find_at", 0.0)
    data[key] = entry
    if len(data) > 20:
        for old_k in list(data.keys())[:-20]:
            if old_k != key:
                data.pop(old_k, None)
    return data, entry


def save_hook_state(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def mark_agov_find_called(cfg: GovernorConfig, query: str = "") -> None:
    """Write lightweight repo-scoped marker when `agov find` CLI runs (safe for isolated temp repos)."""
    if not cfg.manifest_path.is_file():
        return
    marker = cfg.cache_dir / ".agov_find_marker.json"
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        tmp = marker.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"ts": time.time(), "query": str(query or "")[:120], "repo": to_posix(cfg.repo_root)}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, marker)
    except OSError:
        pass


def is_agov_find_satisfied(cfg: GovernorConfig, entry: dict[str, Any]) -> bool:
    dg = cfg.diy_guard
    req_in_turn = bool(dg.get("require_agov_find_in_turn", True))
    if bool(entry.get("agov_find_called")):
        if not req_in_turn or int(entry.get("agov_find_turn", -1)) == int(entry.get("turn", 0)):
            return True
    ttl_s = max(60, int(dg.get("find_ttl_sec") or 1800))
    marker = cfg.cache_dir / ".agov_find_marker.json"
    if not marker.is_file():
        return False
    try:
        raw = json.loads(marker.read_text(encoding="utf-8-sig"))
        ts = float(raw.get("ts") or 0.0) if isinstance(raw, dict) else 0.0
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return False
    now = time.time()
    if ts <= 0 or (now - ts) > ttl_s:
        return False
    turn_ts = float(entry.get("turn_started_at") or 0.0)
    if req_in_turn and turn_ts > 0 and ts < (turn_ts - 0.05):
        return False
    return True

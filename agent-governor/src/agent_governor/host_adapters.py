"""Cross-host hook renderers (agy, claude, codex) and DSH Cordis plugin sync/inspection."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

from .config import GovernorConfig, to_posix

DSH_PLUGIN_NAME = "dsh-agov-guard"
DSH_DEFAULT_PROFILES: tuple[str, ...] = ("headless", "web", "desktop")


def _resolve_binary(name: str) -> str | None:
    if sys.platform == "win32":
        for cand in (f"{name}.cmd", f"{name}.exe", name):
            if found := shutil.which(cand):
                return found
        return None
    return shutil.which(name)


def render_agy_hooks_json() -> dict[str, Any]:
    """Return portable, path-free Antigravity `.agents/hooks.json` structure."""
    return {
        "agov-capability-guard": {
            "SessionStart": [{"type": "command", "command": "agov hook agy SessionStart", "timeout": 5}],
            "PreInvocation": [{"type": "command", "command": "agov hook agy PreInvocation", "timeout": 3}],
            "PreToolUse": [{"matcher": "run_command|write_file|edit_file|replace_file_content|multi_replace_file_content|apply_patch|call_mcp_tool|mcp_.*", "hooks": [{"type": "command", "command": "agov hook agy PreToolUse", "timeout": 3}]}],
            "PostToolUse": [{"matcher": "run_command|read_file|view_file|write_file|edit_file|replace_file_content|multi_replace_file_content|apply_patch|call_mcp_tool|mcp_.*", "hooks": [{"type": "command", "command": "agov hook agy PostToolUse", "timeout": 2}]}],
            "Stop": [{"type": "command", "command": "agov hook agy Stop", "timeout": 5}],
        }
    }


def render_claude_settings_hooks() -> dict[str, Any]:
    """Return portable Claude Code `.claude/settings.json` `hooks` section."""
    return {
        "SessionStart": [{"hooks": [{"type": "command", "command": "agov hook claude SessionStart", "timeout": 5}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "agov hook claude UserPromptSubmit", "timeout": 3}]}],
        "PreToolUse": [{"matcher": "Bash|Write|Edit|MultiEdit|mcp__.*", "hooks": [{"type": "command", "command": "agov hook claude PreToolUse", "timeout": 3}]}],
        "PostToolUse": [{"matcher": "Bash|Read|Write|Edit|MultiEdit|mcp__.*", "hooks": [{"type": "command", "command": "agov hook claude PostToolUse", "timeout": 2}]}],
        "Stop": [{"hooks": [{"type": "command", "command": "agov hook claude Stop", "timeout": 5}]}],
    }


def _codex_h(event: str, timeout: int, status: str) -> dict[str, Any]:
    cmd = f"agov hook codex {event}"
    return {"type": "command", "command": cmd, "commandWindows": cmd, "timeout": timeout, "statusMessage": status}


def render_codex_hooks_json() -> dict[str, Any]:
    """Return portable, repo-scoped Codex `.codex/hooks.json` structure (zero machine paths)."""
    return {
        "hooks": {
            "SessionStart": [{"hooks": [_codex_h("SessionStart", 5, "Loading governance brief")]}],
            "UserPromptSubmit": [{"hooks": [_codex_h("UserPromptSubmit", 3, "Routing task capabilities")]}],
            "PreToolUse": [{"matcher": "Bash|exec_command|shell|shell_command|Write|Edit|MultiEdit|apply_patch|mcp__.*", "hooks": [_codex_h("PreToolUse", 3, "Checking capability guardrails")]}],
            "PostToolUse": [{"matcher": "Bash|exec_command|shell|shell_command|Read|Write|Edit|MultiEdit|apply_patch|mcp__.*", "hooks": [_codex_h("PostToolUse", 2, "Recording capability telemetry")]}],
            "Stop": [{"hooks": [_codex_h("Stop", 5, "Verifying repo stop checks")]}],
        }
    }


def _merge_codex_hooks(existing: dict[str, Any], rendered: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing) if isinstance(existing, dict) else {}
    cur = dict(merged.get("hooks")) if isinstance(merged.get("hooks"), dict) else {}
    for ev, groups in (rendered.get("hooks") or {}).items():
        prev = cur.get(ev) if isinstance(cur.get(ev), list) else []
        kept = [g for g in prev if not (isinstance(g, dict) and any(isinstance(h, dict) and "agov hook codex" in str(h.get("command") or "") for h in (g.get("hooks") or [])))]
        cur[ev] = kept + list(groups)
    merged["hooks"] = cur
    return merged


def _write_json_lf(path: Path, data: dict[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return to_posix(path)


def sync_host_hooks(
    cfg: GovernorConfig, *, write_agy: bool = True, write_claude: bool = True, write_codex: bool = True
) -> dict[str, Any]:
    """Render portable repo-scoped host hook files (LF line endings) without touching global configs."""
    written: list[str] = []
    for enabled, rel, kind in ((write_agy, ".agents/hooks.json", "agy"), (write_claude, ".claude/settings.json", "claude"), (write_codex, ".codex/hooks.json", "codex")):
        if not enabled:
            continue
        p = cfg.repo_root / rel
        existing: dict[str, Any] = {}
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    existing = raw
            except (OSError, json.JSONDecodeError):
                existing = {}
        if kind == "agy":
            existing.update(render_agy_hooks_json())
        elif kind == "claude":
            existing["hooks"] = render_claude_settings_hooks()
        else:
            existing = _merge_codex_hooks(existing, render_codex_hooks_json())
        written.append(_write_json_lf(p, existing))
    return {"ok": True, "written": written}


def resolve_dsh_plugin_dir(plugin_dir: str | Path | None = None) -> Path:
    """Locate the zero-dependency DSH Cordis plugin directory (source checkout or installed wheel)."""
    here = Path(__file__).resolve()
    cands = ([Path(plugin_dir).expanduser().resolve()] if plugin_dir else []) + [here.parents[2] / "adapters" / "dsh", here.parent / "adapters" / "dsh"]
    for cand in cands:
        if (cand / "package.json").is_file() and (cand / "cordis.patch.yml").is_file():
            return cand
    raise FileNotFoundError("Unable to locate DSH Cordis plugin directory (expected adapters/dsh with package.json + cordis.patch.yml)")


def inspect_dsh_profiles(
    *, home_dir: Path | None = None, profiles: tuple[str, ...] = DSH_DEFAULT_PROFILES, plugin_name: str = DSH_PLUGIN_NAME
) -> dict[str, Any]:
    """Check whether `dsh-agov-guard` is registered and installed across DSH profiles."""
    base_home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home()
    profiles_root = base_home / ".dsh" / "profiles"
    results: dict[str, dict[str, Any]] = {}
    all_ok = True
    for prof in profiles:
        pdir = profiles_root / prof
        pkg: dict[str, Any] = {}
        if (pdir / "package.json").is_file():
            try:
                raw = json.loads((pdir / "package.json").read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    pkg = raw
            except (OSError, json.JSONDecodeError):
                pass
        deps = pkg.get("dependencies") if isinstance(pkg.get("dependencies"), dict) else {}
        opt = pkg.get("optionalDependencies") if isinstance(pkg.get("optionalDependencies"), dict) else {}
        bundles = ((pkg.get("dsh") or {}).get("profile") or {}).get("bundles") if isinstance(pkg.get("dsh"), dict) and isinstance((pkg.get("dsh") or {}).get("profile"), dict) else []
        in_deps = plugin_name in deps or plugin_name in opt
        in_bundles = isinstance(bundles, list) and plugin_name in bundles
        installed = (pdir / "node_modules" / Path(*plugin_name.split("/")) / "package.json").is_file()
        ok = bool(pdir.is_dir() and in_deps and in_bundles and installed)
        if not ok:
            all_ok = False
        results[prof] = {"profile": prof, "exists": pdir.is_dir(), "in_dependencies": in_deps, "in_bundles": in_bundles, "installed": installed, "ok": ok}
    return {"ok": all_ok, "plugin_name": plugin_name, "profiles_root": to_posix(profiles_root), "profiles": results}


def _ensure_dsh_profile_bundle(pkg_path: Path, plugin_name: str) -> bool:
    if not pkg_path.is_file():
        return False
    try:
        pkg = json.loads(pkg_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(pkg, dict):
        return False
    bundles = pkg.setdefault("dsh", {}).setdefault("profile", {}).setdefault("bundles", [])
    if not isinstance(bundles, list) or plugin_name in bundles:
        return False
    bundles.append(plugin_name)
    _write_json_lf(pkg_path, pkg)
    return True


def sync_dsh_plugin(
    *, profiles: tuple[str, ...] = DSH_DEFAULT_PROFILES, plugin_dir: str | Path | None = None,
    home_dir: Path | None = None, dsh_bin: str | None = None, dry_run: bool = False, timeout_s: float = 120.0
) -> dict[str, Any]:
    """Install/update `dsh-agov-guard` into DSH profiles via official `dsh plugin --profile <p> add`."""
    resolved_dir = resolve_dsh_plugin_dir(plugin_dir)
    pkg_meta = json.loads((resolved_dir / "package.json").read_text(encoding="utf-8-sig"))
    plugin_name = str(pkg_meta.get("name") or DSH_PLUGIN_NAME).strip()
    resolved_bin = dsh_bin or _resolve_binary("dsh")
    if not resolved_bin:
        return {"ok": False, "plugin_name": plugin_name, "plugin_dir": to_posix(resolved_dir), "error": "`dsh` binary not found on PATH", "results": []}

    base_home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home()
    env = dict(os.environ)
    if home_dir is not None:
        env["DSH_HOME"] = str(base_home / ".dsh")

    results: list[dict[str, Any]] = []
    all_ok = True
    for prof in profiles:
        args = ["plugin", "--profile", prof, "add", str(resolved_dir)]
        cmd = (["cmd.exe", "/c", resolved_bin, *args] if sys.platform == "win32" and resolved_bin.lower().endswith((".cmd", ".bat")) else [resolved_bin, *args])
        if dry_run:
            results.append({"profile": prof, "ok": True, "dry_run": True, "cmd": cmd})
            continue
        kw: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True, "encoding": "utf-8", "errors": "replace", "env": env, "timeout": timeout_s}
        if sys.platform == "win32":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            proc = subprocess.run(cmd, **kw)
            rc, stdout, stderr = int(proc.returncode), (proc.stdout or "").strip(), (proc.stderr or "").strip()
        except (OSError, subprocess.SubprocessError) as exc:
            rc, stdout, stderr = 1, "", str(exc)
        bundle_added = _ensure_dsh_profile_bundle(base_home / ".dsh" / "profiles" / prof / "package.json", plugin_name) if rc == 0 else False
        if rc != 0:
            all_ok = False
        results.append({"profile": prof, "ok": rc == 0, "returncode": rc, "bundle_added": bundle_added, "stdout_tail": stdout[-400:], "stderr_tail": stderr[-400:]})

    status = inspect_dsh_profiles(home_dir=home_dir, profiles=profiles, plugin_name=plugin_name)
    return {"ok": all_ok and (dry_run or status["ok"]), "plugin_name": plugin_name, "plugin_dir": to_posix(resolved_dir), "dsh_binary": to_posix(resolved_bin), "results": results, "inspection": status}

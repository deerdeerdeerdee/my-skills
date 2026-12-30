"""Thin host lifecycle hook adapters for Antigravity (agy) and Claude Code (claude)."""
from __future__ import annotations

import fnmatch
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time
from typing import Any

from .compiler import load_or_compile_index
from .config import GovernorConfig, to_posix
from .router import _truncate_utf8, check_tool_bypass, route_turn_intent
from .telemetry import record_miss, record_usage

_SCRIPT_CALL_RE = re.compile(r"(?:scripts[/\\])([A-Za-z0-9_.-]+\.(?:py|mjs|js))", re.IGNORECASE)
_KNOWN_EXT_CLIS = (
    "agov", "agent-governor", "agent-scheduler", "asched", "agent-hands",
    "mf", "media-forge", "cadf", "cad-forge", "video2agent", "v2a",
    "web-gateway", "contact-gateway",
)


def _run_tree_safe(cmd: list[str] | str, *, cwd: Path, timeout_s: float, use_shell: bool = False) -> tuple[int, str]:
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


def _hook_state_path(cfg: GovernorConfig, payload: dict[str, Any]) -> Path:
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


def _load_hook_state(path: Path, conv_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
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
    entry.setdefault("injected", {})
    entry.setdefault("modified_files", [])
    entry.setdefault("executed_cmds", [])
    entry.setdefault("stop_continuations", 0)
    data[key] = entry
    # Keep state file compact (latest 20 conversations)
    if len(data) > 20:
        for old_k in list(data.keys())[:-20]:
            if old_k != key:
                data.pop(old_k, None)
    return data, entry


def _save_hook_state(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _run_session_start_brief(cfg: GovernorConfig) -> str:
    cmd = str(cfg.routing.get("session_start_cmd") or "").strip()
    max_bytes = int(cfg.routing.get("max_session_start_bytes") or 1200)
    timeout_s = max(0.2, float(cfg.routing.get("session_start_timeout_ms") or 1500) / 1000.0)
    cache_ttl_s = max(0, int(cfg.routing.get("session_start_cache_ttl_sec") or 1800))
    cache_rel = str(cfg.routing.get("session_start_cache_file") or "").strip()
    cache_file = (cfg.repo_root / cache_rel).resolve() if cache_rel else (cfg.cache_dir / "session-brief.txt")

    lines: list[str] = []
    used_cache = False
    if cache_ttl_s > 0 and cache_file.is_file():
        try:
            if (time.time() - cache_file.stat().st_mtime) <= cache_ttl_s:
                cached_txt = cache_file.read_text(encoding="utf-8-sig", errors="replace").strip()
                if cached_txt:
                    lines.append(cached_txt)
                    used_cache = True
        except OSError:
            pass

    if not used_cache and cmd:
        try:
            has_meta = any(tok in cmd for tok in ("|", "&&", "||", ";", ">", "<"))
            exec_cmd: list[str] | str = cmd if has_meta else shlex.split(cmd, posix=(sys.platform != "win32"))
            rc, out = _run_tree_safe(exec_cmd, cwd=cfg.repo_root, timeout_s=timeout_s, use_shell=has_meta)
            if rc == 0 and out.strip():
                clean_out = out.strip()
                lines.append(clean_out)
                try:
                    cache_file.parent.mkdir(parents=True, exist_ok=True)
                    tmp = cache_file.with_suffix(".txt.tmp")
                    tmp.write_text(clean_out + "\n", encoding="utf-8")
                    os.replace(tmp, cache_file)
                except OSError:
                    pass
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    lines.append("[agov] 写临时脚本或不确定有无现成工具前，先查 `agov find \"<意图>\" --repo . --json`。")
    return _truncate_utf8("\n".join(lines), max_bytes)


def _extract_tool_info(host: str, payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if host == "agy":
        tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        return str(tc.get("name") or ""), (tc.get("args") if isinstance(tc.get("args"), dict) else {})
    return str(payload.get("tool_name") or ""), (
        payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    )


def _extract_modified_path(cfg: GovernorConfig, tool_name: str, tool_args: dict[str, Any]) -> str:
    if tool_name.lower() not in {"write_file", "edit_file", "write", "edit", "multiedit"}:
        return ""
    raw = str(
        tool_args.get("Path")
        or tool_args.get("path")
        or tool_args.get("file_path")
        or tool_args.get("TargetFile")
        or ""
    ).strip()
    if not raw:
        return ""
    try:
        p = Path(raw)
        if p.is_absolute():
            return to_posix(p.resolve().relative_to(cfg.repo_root.resolve()))
    except Exception:
        pass
    return to_posix(raw).lstrip("./")


def _extract_command_line(tool_name: str, tool_args: dict[str, Any]) -> str:
    if tool_name.lower() not in {"run_command", "bash", "shell"}:
        return ""
    return str(tool_args.get("CommandLine") or tool_args.get("command") or tool_args.get("cmd") or "").strip()


def _detect_capability_id_from_tool(tool_name: str, tool_args: dict[str, Any]) -> str:
    tlow = tool_name.lower()
    if tlow == "call_mcp_tool":
        srv = str(tool_args.get("ServerName") or tool_args.get("server_name") or "").strip()
        tn = str(tool_args.get("ToolName") or tool_args.get("tool_name") or "").strip()
        return f"mcp:{srv}:{tn}" if (srv and tn) else "mcp:call_mcp_tool"
    if tlow.startswith("mcp_"):
        return f"mcp:{tool_name}"
    if tlow in {"read_file", "view_file", "read"}:
        raw_p = to_posix(str(tool_args.get("Path") or tool_args.get("path") or tool_args.get("file_path") or "").strip())
        if raw_p.endswith("/SKILL.md") or raw_p == "SKILL.md":
            parts = [x for x in raw_p.split("/") if x]
            if len(parts) >= 2:
                return f"skill:{parts[-2]}"
        if ("/playbooks/cards/" in raw_p or raw_p.startswith("playbooks/cards/")) and raw_p.lower().endswith(".md"):
            if Path(raw_p).name.lower() != "readme.md":
                return f"playbook:{Path(raw_p).stem}"
        return ""
    cmd = _extract_command_line(tool_name, tool_args)
    if cmd:
        m = _SCRIPT_CALL_RE.search(cmd)
        if m:
            return f"script:{Path(m.group(1)).stem}"
        for ext in _KNOWN_EXT_CLIS:
            if re.search(rf"(?<![a-z0-9_-]){re.escape(ext)}(?![a-z0-9_-])", cmd, flags=re.IGNORECASE):
                return f"ext:{ext}"
    return ""


def _git_dirty_paths(repo_root: Path) -> list[str]:
    if not (repo_root / ".git").exists():
        return []
    try:
        rc, out = _run_tree_safe(["git", "status", "--porcelain", "-uall"], cwd=repo_root, timeout_s=0.9)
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


def _glob_matches(path_posix: str, pattern: str) -> bool:
    """Match POSIX relative paths against globs including zero-or-more-dir `**/` segments."""
    p = to_posix(path_posix).lstrip("./")
    pat = to_posix(pattern).lstrip("./")
    if fnmatch.fnmatch(p, pat):
        return True
    if "**/" in pat and fnmatch.fnmatch(p, pat.replace("**/", "")):
        return True
    if pat.endswith("/**"):
        prefix = pat[:-3].rstrip("/")
        return p == prefix or p.startswith(prefix + "/")
    return False


def _evaluate_stop_checks(cfg: GovernorConfig, entry: dict[str, Any]) -> str:
    sc = cfg.stop_checks
    if not bool(sc.get("enabled", True)):
        return ""
    max_cont = max(0, int(sc.get("max_continuations_per_turn") or 1))
    if int(entry.get("stop_continuations") or 0) >= max_cont:
        return ""
    mod_files = [str(f) for f in (entry.get("modified_files") or []) if str(f)]
    if not mod_files:
        base_dirty = set(entry.get("turn_start_dirty") or [])
        mod_files = [p for p in _git_dirty_paths(cfg.repo_root) if p not in base_dirty]
    if not mod_files:
        return ""
    cmds_joined = "\n".join(str(c) for c in (entry.get("executed_cmds") or []))
    reminders: list[str] = []
    for rule in sc.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        glob_pat = str(rule.get("changed_path_glob") or "").strip()
        if not glob_pat or not any(_glob_matches(f, glob_pat) for f in mod_files):
            continue
        exp_re = str(rule.get("expect_any_cmd_regex") or "").strip()
        if exp_re:
            try:
                if re.search(exp_re, cmds_joined, flags=re.IGNORECASE):
                    continue
            except re.error:
                continue
        rem = str(rule.get("reminder") or "").strip()
        if rem:
            reminders.append(rem)
    return " ".join(reminders[:2])


def handle_hook(
    cfg: GovernorConfig,
    *,
    host: str,
    event: str,
    payload: dict[str, Any],
    include_global_skills: bool | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute a host lifecycle hook and return strict host-protocol JSON."""
    h = host.strip().lower()
    ev = event.strip()
    conv_id = str(payload.get("conversationId") or payload.get("session_id") or "default").strip()
    state_path = _hook_state_path(cfg, payload)

    if ev == "SessionStart":
        brief_text = _run_session_start_brief(cfg)
        if not brief_text:
            return {}
        if h == "agy":
            return {"injectSteps": [{"systemMessage": {"systemMessage": brief_text}}]}
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": brief_text}}

    if ev in {"PreInvocation", "UserPromptSubmit"}:
        if h == "agy" and int(payload.get("invocationNum", 0) or 0) != 0:
            return {}
        user_text = str(payload.get("lastUserInput") or payload.get("prompt") or "").strip()
        if not user_text:
            return {}
        all_st, entry = _load_hook_state(state_path, conv_id)
        turn = int(entry.get("turn") or 0) + 1
        entry["turn"] = turn
        entry["modified_files"] = []
        entry["turn_start_dirty"] = _git_dirty_paths(cfg.repo_root)
        entry["executed_cmds"] = []
        entry["stop_continuations"] = 0
        dedup_win = max(1, int(cfg.routing.get("dedup_window_turns") or 8))
        injected_map = entry.get("injected") if isinstance(entry.get("injected"), dict) else {}
        recently_injected = {k for k, t in injected_map.items() if isinstance(t, int) and (turn - t) < dedup_win}

        index = load_or_compile_index(cfg, include_global_skills=include_global_skills, home_dir=home_dir)
        routed = route_turn_intent(cfg, index, user_text, already_injected=recently_injected)
        if routed.get("inject_text"):
            for key in list(routed.get("route_ids") or []) + list(routed.get("item_ids") or []):
                injected_map[str(key)] = turn
            entry["injected"] = injected_map
            _save_hook_state(state_path, all_st)
            if h == "agy":
                return {"injectSteps": [{"systemMessage": {"systemMessage": routed["inject_text"]}}]}
            return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": routed["inject_text"]}}
        _save_hook_state(state_path, all_st)
        return {}

    if ev == "PreToolUse":
        tool_name, tool_args = _extract_tool_info(h, payload)
        chk = check_tool_bypass(cfg, tool_name, tool_args)
        if not chk.get("matched"):
            return {}
        record_miss(
            cfg, miss_type="bypass_guard", rule_id=str(chk.get("guard_id") or ""),
            mode=str(chk.get("mode") or "warn_only"), host=h, caller_mode="interactive",
            subject=tool_name, reason=str(chk.get("message") or ""),
        )
        dec = str(chk.get("decision") or "allow")
        if dec in {"deny", "ask", "force_ask"}:
            if h == "agy":
                return {"decision": dec, "reason": str(chk.get("message") or "")}
            cl_dec = "deny" if dec == "deny" else "ask"
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": cl_dec, "permissionDecisionReason": str(chk.get("message") or "")}}
        return {}

    if ev == "PostToolUse":
        tool_name, tool_args = _extract_tool_info(h, payload)
        err_val = payload.get("error")
        cap_id = _detect_capability_id_from_tool(tool_name, tool_args)
        if cap_id:
            record_usage(cfg, capability_id=cap_id, caller_mode="interactive", host=h, ok=not bool(err_val))
        mod_p = _extract_modified_path(cfg, tool_name, tool_args)
        cmd_line = _extract_command_line(tool_name, tool_args)
        if mod_p or cmd_line:
            all_st, entry = _load_hook_state(state_path, conv_id)
            if mod_p and mod_p not in entry["modified_files"]:
                entry["modified_files"].append(mod_p)
            if cmd_line:
                entry["executed_cmds"].append(cmd_line[:240])
            _save_hook_state(state_path, all_st)
        return {}

    if ev == "Stop":
        if h == "agy":
            if payload.get("continuationActive"):
                return {}
            term = str(payload.get("terminationReason") or "NO_TOOL_CALL")
            if term != "NO_TOOL_CALL":
                return {}
        elif payload.get("stop_hook_active"):
            return {}

        all_st, entry = _load_hook_state(state_path, conv_id)
        reminder = _evaluate_stop_checks(cfg, entry)
        if not reminder:
            return {}
        entry["stop_continuations"] = int(entry.get("stop_continuations") or 0) + 1
        _save_hook_state(state_path, all_st)
        if h == "agy":
            return {"decision": "continue", "reason": reminder}
        return {"decision": "block", "reason": reminder}

    return {}


def render_agy_hooks_json() -> dict[str, Any]:
    """Return portable, path-free Antigravity `.agents/hooks.json` structure."""
    return {
        "agov-capability-guard": {
            "SessionStart": [{"type": "command", "command": "agov hook agy SessionStart", "timeout": 5}],
            "PreInvocation": [{"type": "command", "command": "agov hook agy PreInvocation", "timeout": 3}],
            "PreToolUse": [{"matcher": "run_command|write_file|edit_file|call_mcp_tool|mcp_.*", "hooks": [{"type": "command", "command": "agov hook agy PreToolUse", "timeout": 3}]}],
            "PostToolUse": [{"matcher": "run_command|read_file|view_file|call_mcp_tool|mcp_.*", "hooks": [{"type": "command", "command": "agov hook agy PostToolUse", "timeout": 2}]}],
            "Stop": [{"type": "command", "command": "agov hook agy Stop", "timeout": 5}],
        }
    }


def render_claude_settings_hooks() -> dict[str, Any]:
    """Return portable Claude Code `.claude/settings.json` `hooks` section."""
    return {
        "SessionStart": [{"hooks": [{"type": "command", "command": "agov hook claude SessionStart", "timeout": 5}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "agov hook claude UserPromptSubmit", "timeout": 3}]}],
        "PreToolUse": [{"matcher": "Bash|Write|Edit|mcp__.*", "hooks": [{"type": "command", "command": "agov hook claude PreToolUse", "timeout": 3}]}],
        "PostToolUse": [{"matcher": "Bash|Read|mcp__.*", "hooks": [{"type": "command", "command": "agov hook claude PostToolUse", "timeout": 2}]}],
        "Stop": [{"hooks": [{"type": "command", "command": "agov hook claude Stop", "timeout": 5}]}],
    }


def _write_json_lf(path: Path, data: dict[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return to_posix(path)


def sync_host_hooks(cfg: GovernorConfig, *, write_agy: bool = True, write_claude: bool = True) -> dict[str, Any]:
    """Render portable host hook files cleanly while preserving unrelated settings keys."""
    written: list[str] = []
    for enabled, rel, merge_top in ((write_agy, ".agents/hooks.json", True), (write_claude, ".claude/settings.json", False)):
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
        if merge_top:
            existing.update(render_agy_hooks_json())
        else:
            existing["hooks"] = render_claude_settings_hooks()
        written.append(_write_json_lf(p, existing))
    return {"ok": True, "written": written}

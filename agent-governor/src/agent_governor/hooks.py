"""Thin host lifecycle hook adapters for agy, claude, codex, and dsh."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
from typing import Any

from .compiler import load_or_compile_index
from .config import GovernorConfig, to_posix
from .guards import (
    FILE_READ_TOOLS, FILE_WRITE_TOOLS, SHELL_TOOLS, check_diy_guard, check_tool_bypass,
    extract_file_writes, glob_matches, is_agov_find_command, normalize_repo_rel_path,
)
from .hook_state import (
    git_dirty_paths as _git_dirty_paths, hook_state_path as _hook_state_path,
    is_agov_find_satisfied as _is_agov_find_satisfied, load_hook_state as _load_hook_state,
    mark_agov_find_called, run_tree_safe as _run_tree_safe, save_hook_state as _save_hook_state,
)
from .host_adapters import render_agy_hooks_json, render_claude_settings_hooks, render_codex_hooks_json, sync_host_hooks
from .router import _truncate_utf8, find_capabilities, route_path_trigger, route_turn_intent
from .telemetry import record_miss, record_playbook_hits, record_usage

_SCRIPT_CALL_RE = re.compile(r"(?:scripts[/\\])([A-Za-z0-9_.-]+\.(?:py|mjs|js))", re.IGNORECASE)
_KNOWN_EXT_CLIS = (
    "agov", "agent-governor", "agent-scheduler", "asched", "agent-hands",
    "mf", "media-forge", "cadf", "cad-forge", "video2agent", "v2a",
    "web-gateway", "contact-gateway",
)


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


def _extract_tool_info(host: str, payload: dict[str, Any]) -> tuple[str, dict[str, Any] | str]:
    if host == "agy":
        tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        return str(tc.get("name") or ""), (tc.get("args") if isinstance(tc.get("args"), dict) else {})
    tname = str(payload.get("tool_name") or payload.get("name") or "")
    raw_in = payload.get("tool_input") if "tool_input" in payload else payload.get("arguments")
    if isinstance(raw_in, dict):
        return tname, raw_in
    if isinstance(raw_in, str):
        s = raw_in.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return tname, parsed
            except json.JSONDecodeError:
                pass
        return tname, raw_in
    return tname, {}


def _extract_modified_path(cfg: GovernorConfig, tool_name: str, tool_args: dict[str, Any] | str) -> str:
    writes = extract_file_writes(cfg, tool_name, tool_args)
    if writes and writes[0][0]:
        return writes[0][0]
    return ""


def _extract_path_and_op(cfg: GovernorConfig, tool_name: str, tool_args: dict[str, Any] | str) -> tuple[str, str]:
    tlow = tool_name.lower()
    if tlow == "str_replace_editor" and isinstance(tool_args, dict):
        raw = str(tool_args.get("path") or tool_args.get("Path") or "").strip()
        if str(tool_args.get("command") or "").strip().lower() == "view":
            return normalize_repo_rel_path(cfg, raw), "read"
        return normalize_repo_rel_path(cfg, raw), "write"
    if tlow in FILE_WRITE_TOOLS:
        return _extract_modified_path(cfg, tool_name, tool_args), "write"
    if tlow in FILE_READ_TOOLS and isinstance(tool_args, dict):
        raw = str(
            tool_args.get("Path")
            or tool_args.get("path")
            or tool_args.get("file_path")
            or tool_args.get("TargetFile")
            or ""
        ).strip()
        return normalize_repo_rel_path(cfg, raw), "read"
    return "", ""


def _extract_command_line(tool_name: str, tool_args: dict[str, Any] | str) -> str:
    if tool_name.lower() not in SHELL_TOOLS:
        return ""
    if isinstance(tool_args, str):
        return tool_args.strip()
    return str(tool_args.get("CommandLine") or tool_args.get("command") or tool_args.get("cmd") or "").strip()


def _detect_capability_id_from_tool(tool_name: str, tool_args: dict[str, Any] | str) -> str:
    tlow = tool_name.lower()
    args_d = tool_args if isinstance(tool_args, dict) else {}
    if tlow == "call_mcp_tool":
        srv = str(args_d.get("ServerName") or args_d.get("server_name") or "").strip()
        tn = str(args_d.get("ToolName") or args_d.get("tool_name") or "").strip()
        return f"mcp:{srv}:{tn}" if (srv and tn) else "mcp:call_mcp_tool"
    if tlow.startswith(("mcp_", "mcp__")):
        return f"mcp:{tool_name}"
    is_view_read = tlow in {"read_file", "view_file", "read"} or (
        tlow == "str_replace_editor" and str(args_d.get("command") or "").strip().lower() == "view"
    )
    if is_view_read:
        raw_p = to_posix(str(args_d.get("Path") or args_d.get("path") or args_d.get("file_path") or "").strip())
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
        if not glob_pat or not any(glob_matches(f, glob_pat) for f in mod_files):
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


def _maybe_inject_path_trigger(
    cfg: GovernorConfig, *, host: str, event: str, state_path: Path, conv_id: str, tool_name: str,
    tool_args: dict[str, Any] | str, include_global_skills: bool | None = None, home_dir: Path | None = None,
) -> dict[str, Any]:
    if not cfg.routing.get("path_triggers"):
        return {}
    rel_p, op = _extract_path_and_op(cfg, tool_name, tool_args)
    if not rel_p:
        return {}
    all_st, entry = _load_hook_state(state_path, conv_id)
    turn, dedup_win = int(entry.get("turn") or 0), max(1, int(cfg.routing.get("dedup_window_turns") or 8))
    injected_map = entry.get("injected") if isinstance(entry.get("injected"), dict) else {}
    recently_injected = {k for k, t in injected_map.items() if isinstance(t, int) and (turn - t) < dedup_win}
    pt = route_path_trigger(cfg, load_or_compile_index(cfg, include_global_skills=include_global_skills, home_dir=home_dir), rel_p, operation=op, already_injected=recently_injected)
    txt = str(pt.get("inject_text") or "")
    if not txt:
        return {}
    for k in pt.get("dedup_keys") or []:
        injected_map[str(k)] = turn
    entry["injected"] = injected_map
    _save_hook_state(state_path, all_st)
    pb_boosts = [str(x) for x in (pt.get("playbook_ids") or []) if str(x)]
    if pb_boosts:
        record_playbook_hits(cfg, pb_boosts, caller_mode="path_trigger", host=host)
    if host == "agy":
        return {"injectSteps": [{"systemMessage": {"systemMessage": txt}}]}
    if host == "dsh":
        return {"kind": "allow", "additionalContext": txt} if event == "PreToolUse" else {"additionalContext": txt}
    out_obj: dict[str, Any] = {"hookEventName": event, "additionalContext": txt}
    if event == "PreToolUse":
        out_obj["permissionDecision"] = "allow"
    return {"hookSpecificOutput": out_obj}


def _format_pre_tool_block(host: str, decision: str, reason: str) -> dict[str, Any]:
    if host == "agy":
        return {"decision": decision, "reason": reason}
    if host == "dsh":
        return {"kind": "deny" if decision == "deny" else "ask", "reason": reason}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny" if decision == "deny" else "ask", "permissionDecisionReason": reason}}


def handle_hook(
    cfg: GovernorConfig, *, host: str, event: str, payload: dict[str, Any],
    include_global_skills: bool | None = None, home_dir: Path | None = None,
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
        if h == "dsh":
            return {"additionalContext": brief_text}
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": brief_text}}

    if ev in {"PreInvocation", "UserPromptSubmit", "PreStep"}:
        if h == "agy" and int(payload.get("invocationNum", 0) or 0) != 0:
            return {}
        user_text = str(payload.get("lastUserInput") or payload.get("prompt") or "").strip()
        if not user_text:
            return {}
        all_st, entry = _load_hook_state(state_path, conv_id)
        turn = int(entry.get("turn") or 0) + 1
        entry["turn"] = turn
        entry["turn_started_at"] = time.time()
        entry["modified_files"] = []
        entry["turn_start_dirty"] = _git_dirty_paths(cfg.repo_root)
        entry["executed_cmds"] = []
        entry["stop_continuations"] = 0
        if bool(cfg.diy_guard.get("require_agov_find_in_turn", True)):
            entry["agov_find_called"] = False
        dedup_win = max(1, int(cfg.routing.get("dedup_window_turns") or 8))
        injected_map = entry.get("injected") if isinstance(entry.get("injected"), dict) else {}
        recently_injected = {k for k, t in injected_map.items() if isinstance(t, int) and (turn - t) < dedup_win}

        index = load_or_compile_index(cfg, include_global_skills=include_global_skills, home_dir=home_dir)
        routed = route_turn_intent(cfg, index, user_text, already_injected=recently_injected)
        if routed.get("inject_text"):
            for key in list(routed.get("route_ids") or []) + list(routed.get("item_ids") or []):
                injected_map[str(key)] = turn
            for dom in routed.get("domains") or []:
                injected_map[f"domain:{dom}"] = turn
            entry["injected"] = injected_map
            _save_hook_state(state_path, all_st)
            pushed_pbs = [str(x) for x in (routed.get("item_ids") or []) if str(x).startswith("playbook:")]
            if pushed_pbs:
                record_playbook_hits(cfg, pushed_pbs, caller_mode="context_push", host=h)
            if h == "agy":
                return {"injectSteps": [{"systemMessage": {"systemMessage": routed["inject_text"]}}]}
            if h == "dsh":
                return {"additionalContext": routed["inject_text"]}
            return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": routed["inject_text"]}}
        _save_hook_state(state_path, all_st)
        return {}

    if ev == "PreToolUse":
        tool_name, tool_args = _extract_tool_info(h, payload)
        chk = check_tool_bypass(cfg, tool_name, tool_args)
        if chk.get("matched"):
            record_miss(
                cfg, miss_type="bypass_guard", rule_id=str(chk.get("guard_id") or ""),
                mode=str(chk.get("mode") or "warn_only"), host=h, caller_mode="interactive",
                subject=tool_name, reason=str(chk.get("message") or ""),
            )
            dec = str(chk.get("decision") or "allow")
            if dec in {"deny", "ask", "force_ask"}:
                return _format_pre_tool_block(h, dec, str(chk.get("message") or ""))

        if bool(cfg.diy_guard.get("enabled", False)) and tool_name.lower() in FILE_WRITE_TOOLS:
            _, entry = _load_hook_state(state_path, conv_id)
            satisfied = _is_agov_find_satisfied(cfg, entry)
            def _lazy_find(q: str, top_k: int) -> dict[str, Any]:
                idx = load_or_compile_index(cfg, include_global_skills=include_global_skills, home_dir=home_dir)
                return find_capabilities(idx, q, cfg=cfg, top_k=top_k, min_score=0.5)
            diy = check_diy_guard(cfg, tool_name, tool_args, agov_find_called=satisfied, find_fn=_lazy_find)
            if diy.get("matched"):
                record_miss(
                    cfg, miss_type="diy_guard", rule_id=str(diy.get("rule_id") or "DIY_REQUIRES_AGOV_FIND"),
                    mode=str(diy.get("mode") or "deny"), host=h, caller_mode="interactive",
                    subject=str(diy.get("path") or tool_name), reason=str(diy.get("reason") or "")[:240],
                )
                if diy.get("decision") == "deny":
                    return _format_pre_tool_block(h, "deny", str(diy.get("reason") or ""))

        if payload.get("review_only"):
            return {"kind": "allow"} if h == "dsh" else {}
        pt_out = _maybe_inject_path_trigger(
            cfg, host=h, event="PreToolUse", state_path=state_path, conv_id=conv_id,
            tool_name=tool_name, tool_args=tool_args,
            include_global_skills=include_global_skills, home_dir=home_dir,
        )
        if pt_out:
            return pt_out
        return {"kind": "allow"} if h == "dsh" else {}

    if ev == "PostToolUse":
        tool_name, tool_args = _extract_tool_info(h, payload)
        resp_obj = payload.get("tool_response")
        err_val = bool(payload.get("error") or payload.get("isError") or (isinstance(resp_obj, dict) and resp_obj.get("isError")))
        cap_id = _detect_capability_id_from_tool(tool_name, tool_args)
        if cap_id:
            if cap_id.startswith("playbook:") and not err_val:
                record_playbook_hits(cfg, [cap_id], caller_mode="interactive", host=h)
            else:
                record_usage(cfg, capability_id=cap_id, caller_mode="interactive", host=h, ok=not err_val)
        mod_p = _extract_modified_path(cfg, tool_name, tool_args)
        cmd_line = _extract_command_line(tool_name, tool_args)
        if mod_p or cmd_line:
            all_st, entry = _load_hook_state(state_path, conv_id)
            if mod_p and mod_p not in entry["modified_files"]:
                entry["modified_files"].append(mod_p)
            if cmd_line:
                entry["executed_cmds"].append(cmd_line[:240])
                if not err_val and is_agov_find_command(cmd_line):
                    entry["agov_find_called"] = True
                    entry["agov_find_turn"] = int(entry.get("turn") or 0)
                    entry["agov_find_at"] = time.time()
            _save_hook_state(state_path, all_st)
        return _maybe_inject_path_trigger(
            cfg, host=h, event="PostToolUse", state_path=state_path, conv_id=conv_id,
            tool_name=tool_name, tool_args=tool_args,
            include_global_skills=include_global_skills, home_dir=home_dir,
        )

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


__all__ = ["handle_hook", "mark_agov_find_called", "render_agy_hooks_json", "render_claude_settings_hooks", "render_codex_hooks_json", "sync_host_hooks"]

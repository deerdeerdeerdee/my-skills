"""Multiline command/file-content bypass guards and pre-write DIY discovery gate."""
from __future__ import annotations

import fnmatch
import json
from pathlib import Path
import re
from typing import Any, Callable

from .config import GovernorConfig, to_posix

SHELL_TOOLS = frozenset({"run_command", "bash", "bash_persistent", "exec_command", "shell", "shell_command", "terminal", "powershell", "pwsh", "pwsh_persistent", "cmd"})
FILE_WRITE_TOOLS = frozenset({"write_file", "edit_file", "write", "edit", "multiedit", "replace_file_content", "multi_replace_file_content", "apply_patch", "create_file", "str_replace_editor"})
FILE_READ_TOOLS = frozenset({"read_file", "view_file", "read", "view_file_outline", "view_code_item"})
DEFAULT_FILE_GUARD_EXTS = frozenset({".py", ".mjs", ".js", ".cjs", ".ts", ".mts", ".ps1", ".sh", ".bash", ".bat", ".cmd"})
DEFAULT_DIY_EXTS = (".py", ".mjs", ".js", ".ps1")

_CMD_SPLIT_RE = re.compile(r"(?:\r?\n|;|&&|\|\|)")
_PS_BLOCK_COMMENT_RE = re.compile(r"<#.*?#>", re.DOTALL)
_INLINE_SCRIPT_MARKER_RE = re.compile(
    r"(?:@['\"]|<<-?\s*['\"]?[A-Za-z_]|python[0-9.]*\s+(?:-c\b|-(?:\s|$))|node\s+(?:-e\b|-(?:\s|$))|powershell\b.*-c(?:ommand)?\b)",
    re.IGNORECASE,
)
_AGOV_FIND_CMD_RE = re.compile(
    r"(?:^|[\s;&|\"'/\\])(?:(?:agov|agent-governor)(?:\.exe)?|python[0-9.]*\s+-m\s+agent_governor(?:\.cli)?)\s+find\b",
    re.IGNORECASE,
)
_CODEX_PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:Add|Update)\s+File:\s*(.+?)\s*$")
_CODEX_PATCH_MOVE_RE = re.compile(r"^\*\*\*\s+Move\s+to:\s*(.+?)\s*$")
_UNIFIED_DIFF_FILE_RE = re.compile(r"^\+\+\+\s+(?:b/)?(.+?)(?:\t.*)?\s*$")


def glob_matches(path_posix: str, pattern: str) -> bool:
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


def is_outside_governed_repo(cfg: GovernorConfig, raw_path: str) -> bool:
    raw = str(raw_path or "").strip().strip('"').strip("'")
    if not raw:
        return False
    try:
        p = Path(raw)
        resolved = p.resolve() if p.is_absolute() else (cfg.repo_root / p).resolve()
        return not (resolved.is_relative_to(cfg.repo_root.resolve()) or resolved.is_relative_to(cfg.state_dir.resolve()))
    except Exception:
        return False


def normalize_repo_rel_path(cfg: GovernorConfig, raw_path: str) -> str:
    raw = str(raw_path or "").strip().strip('"').strip("'")
    if not raw:
        return ""
    if is_outside_governed_repo(cfg, raw):
        return ""
    try:
        p = Path(raw)
        resolved = p.resolve() if p.is_absolute() else (cfg.repo_root / p).resolve()
        return to_posix(resolved.relative_to(cfg.repo_root.resolve()))
    except Exception:
        pass
    return to_posix(raw).lstrip("./")


def is_agov_find_command(cmd_text: str) -> bool:
    return bool(cmd_text and _AGOV_FIND_CMD_RE.search(cmd_text))


def _strip_shell_comments(cmd_text: str) -> str:
    no_blocks = _PS_BLOCK_COMMENT_RE.sub("", cmd_text or "")
    cleaned: list[str] = []
    for raw_ln in no_blocks.splitlines():
        ln = re.sub(r"(?:^|\s)#.*$", "", raw_ln).strip()
        if ln:
            cleaned.append(ln)
    return "\n".join(cleaned)


def _strip_code_full_line_comments(content: str) -> str:
    no_blocks = _PS_BLOCK_COMMENT_RE.sub("", content or "")
    out: list[str] = []
    for raw_ln in no_blocks.splitlines():
        s = raw_ln.strip()
        if s.startswith("#") or s.startswith("//"):
            continue
        out.append(raw_ln)
    return "\n".join(out)


def _parse_patch_writes(patch_text: str, fallback_path: str = "") -> list[tuple[str, str]]:
    """Extract (target_path, added_or_written_content) pairs from Codex or unified patches."""
    entries: list[tuple[str, list[str]]] = []
    cur_path = ""
    cur_lines: list[str] = []

    def _flush() -> None:
        nonlocal cur_path, cur_lines
        if cur_path or cur_lines:
            entries.append((cur_path or fallback_path, cur_lines))
        cur_path = ""
        cur_lines = []

    for raw_ln in (patch_text or "").splitlines():
        m_codex = _CODEX_PATCH_FILE_RE.match(raw_ln)
        if m_codex:
            _flush()
            cur_path = m_codex.group(1).strip()
            continue
        m_move = _CODEX_PATCH_MOVE_RE.match(raw_ln)
        if m_move:
            cur_path = m_move.group(1).strip()
            continue
        if raw_ln.startswith("*** End Patch") or raw_ln.startswith("*** Delete File:"):
            _flush()
            continue
        m_uni = _UNIFIED_DIFF_FILE_RE.match(raw_ln)
        if m_uni:
            cand = m_uni.group(1).strip()
            if cand != "/dev/null":
                _flush()
                cur_path = cand
            continue
        if raw_ln.startswith(("--- ", "@@ ", "diff --git ", "index ")):
            continue
        if raw_ln.startswith("+") and not raw_ln.startswith("+++"):
            cur_lines.append(raw_ln[1:])
        elif not raw_ln.startswith("-"):
            cur_lines.append(raw_ln)

    _flush()
    if not entries and (fallback_path or (patch_text or "").strip()):
        return [(fallback_path, patch_text or "")]
    return [(p, "\n".join(lines)) for p, lines in entries if p or any(ln.strip() for ln in lines)]


def extract_file_writes(
    cfg: GovernorConfig,
    tool_name: str,
    tool_args: dict[str, Any] | str | None,
) -> list[tuple[str, str]]:
    """Extract normalized (repo_rel_path, written_content) pairs from file-write tool calls."""
    tlow = str(tool_name or "").strip().lower()
    if tlow not in FILE_WRITE_TOOLS:
        return []
    if tlow == "apply_patch":
        if isinstance(tool_args, str):
            raw_pairs = _parse_patch_writes(tool_args)
        elif isinstance(tool_args, dict):
            patch_str = str(tool_args.get("patch") or tool_args.get("input") or tool_args.get("diff") or tool_args.get("content") or tool_args.get("Content") or tool_args.get("text") or "")
            fb = str(tool_args.get("Path") or tool_args.get("path") or tool_args.get("file_path") or "")
            raw_pairs = _parse_patch_writes(patch_str, fallback_path=fb)
        else:
            raw_pairs = []
        return [(normalize_repo_rel_path(cfg, p), c) for p, c in raw_pairs if not (p and is_outside_governed_repo(cfg, p))]

    if not isinstance(tool_args, dict) or (tlow == "str_replace_editor" and str(tool_args.get("command") or "").strip().lower() == "view"):
        return []
    raw_p = str(tool_args.get("Path") or tool_args.get("path") or tool_args.get("file_path") or tool_args.get("TargetFile") or tool_args.get("target_file") or tool_args.get("filename") or "").strip()
    if raw_p and is_outside_governed_repo(cfg, raw_p):
        return []
    rel_p = normalize_repo_rel_path(cfg, raw_p)
    chunks: list[str] = []
    for k in ("Content", "content", "file_text", "Replacement", "replacement", "ReplacementContent", "new_string", "new_str", "new_text", "text", "code"):
        val = tool_args.get(k)
        if isinstance(val, str) and val:
            chunks.append(val)
    for lk in ("Edits", "edits", "ReplacementChunks", "replacement_chunks"):
        lst = tool_args.get(lk)
        if isinstance(lst, list):
            for ed in lst:
                if not isinstance(ed, dict):
                    continue
                for ek in ("Replacement", "replacement", "ReplacementContent", "new_string", "new_str", "content"):
                    ev = ed.get(ek)
                    if isinstance(ev, str) and ev:
                        chunks.append(ev)
    if not rel_p and not chunks:
        return []
    return [(rel_p, "\n".join(chunks))]


def _expand_tool_aliases(tool_name: str, tool_args: dict[str, Any] | str | None) -> set[str]:
    tname = str(tool_name or "").strip()
    aliases = {tname}
    if tname == "call_mcp_tool" and isinstance(tool_args, dict):
        srv = str(tool_args.get("ServerName") or tool_args.get("server_name") or "").strip()
        tn = str(tool_args.get("ToolName") or tool_args.get("tool_name") or "").strip()
        if srv and tn:
            srv_u = srv.replace("-", "_")
            aliases.update({f"mcp_{srv}_{tn}", f"mcp_{srv_u}_{tn}", f"mcp__{srv}__{tn}", f"mcp__{srv_u}__{tn}"})
            if srv_u.endswith("_image"):
                aliases.add(f"mcp_{srv_u[:-6]}_{tn}")
    return aliases


def _path_allowed(rel_path: str, allow_paths: list[str]) -> bool:
    norm = to_posix(rel_path).lstrip("./").lower()
    if norm.startswith("worktrees/") and norm.count("/") >= 2:
        norm = norm.split("/", 2)[2]
    if not norm:
        return False
    for ap in allow_paths:
        ap_n = to_posix(ap).lstrip("./").lower()
        if not ap_n:
            continue
        if norm == ap_n or glob_matches(norm, ap_n) or norm.endswith("/" + ap_n):
            return True
    return False


def _match_command_rule(
    bg: dict[str, Any],
    *,
    is_shell_tool: bool,
    aliases: set[str],
    segments: list[str],
    stripped_full: str,
) -> bool:
    tools = [str(x).strip() for x in (bg.get("tools") or []) if str(x).strip()]
    if tools:
        tool_matches = any(any(re.fullmatch(t, al) or t == al or t == "*" for al in aliases) for t in tools)
        if not tool_matches:
            if not (is_shell_tool and any(t.lower() in SHELL_TOOLS for t in tools)):
                return False
    allow_paths = [str(x).strip().lower().replace("\\", "/") for x in (bg.get("allow_paths") or []) if str(x).strip()]
    allow_contains = [str(x).strip().lower() for x in (bg.get("allow_cmd_contains") or []) if str(x).strip()]
    pat = str(bg.get("pattern") or "").strip()

    # 1. Per-segment scan (catches chained piggybacks immediately)
    for seg in segments:
        norm_seg = seg.lower().replace("\\", "/")
        if allow_paths and any(ap in norm_seg for ap in allow_paths):
            continue
        if allow_contains and any(ac in norm_seg for ac in allow_contains):
            continue
        if not pat:
            return True
        try:
            if re.search(pat, seg, flags=re.IGNORECASE):
                return True
        except re.error:
            continue

    # 2. Full-command multiline re.DOTALL scan (catches PowerShell here-strings & inline scripts)
    if is_shell_tool and pat and stripped_full and ("\n" in stripped_full or _INLINE_SCRIPT_MARKER_RE.search(stripped_full)):
        try:
            m = re.search(pat, stripped_full, flags=re.IGNORECASE | re.DOTALL)
        except re.error:
            m = None
        if m:
            norm_full = stripped_full.lower().replace("\\", "/")
            norm_span = m.group(0).lower().replace("\\", "/")
            has_inline = bool(_INLINE_SCRIPT_MARKER_RE.search(stripped_full))
            if allow_contains and any(ac in norm_full for ac in allow_contains):
                return False
            if allow_paths:
                if has_inline:
                    if any(ap in norm_span for ap in allow_paths):
                        return False
                elif any(ap in norm_full for ap in allow_paths):
                    return False
            return True
    return False


def _match_file_content_rule(
    bg: dict[str, Any],
    *,
    tool_name: str,
    file_writes: list[tuple[str, str]],
) -> bool:
    pat = str(bg.get("pattern") or "").strip()
    if not pat or not file_writes:
        return False
    tools = [str(x).strip() for x in (bg.get("tools") or []) if str(x).strip()]
    explicit_file_tools = [t for t in tools if t.lower() in FILE_WRITE_TOOLS]
    if explicit_file_tools and not any(re.fullmatch(t, tool_name, flags=re.IGNORECASE) or t.lower() == tool_name.lower() for t in explicit_file_tools):
        return False

    raw_exts = bg.get("extensions")
    if isinstance(raw_exts, list) and raw_exts:
        norm_exts = {("." + e.lstrip(".")).lower() if e != "*" else "*" for e in raw_exts if str(e).strip()}
    else:
        norm_exts = set(DEFAULT_FILE_GUARD_EXTS)

    allow_paths = [str(x).strip() for x in (bg.get("allow_paths") or []) if str(x).strip()]
    for rel_p, content in file_writes:
        if rel_p and _path_allowed(rel_p, allow_paths):
            continue
        if rel_p and "*" not in norm_exts:
            suf = Path(rel_p).suffix.lower()
            if suf and suf not in norm_exts:
                continue
        cleaned = _strip_code_full_line_comments(content)
        if not cleaned.strip():
            continue
        try:
            if re.search(pat, cleaned, flags=re.IGNORECASE | re.DOTALL):
                return True
        except re.error:
            continue
    return False


def check_tool_bypass(
    cfg: GovernorConfig,
    tool_name: str,
    tool_args: dict[str, Any] | str | None,
) -> dict[str, Any]:
    """Check a PreToolUse invocation against multiline command and file-content bypass guards."""
    tname = str(tool_name or "").strip()
    tlow = tname.lower()
    aliases = _expand_tool_aliases(tname, tool_args)
    is_shell_tool = tlow in SHELL_TOOLS
    is_file_tool = tlow in FILE_WRITE_TOOLS

    cmd_raw = ""
    if is_shell_tool and isinstance(tool_args, dict):
        cmd_raw = str(
            tool_args.get("CommandLine")
            or tool_args.get("command")
            or tool_args.get("cmd")
            or tool_args.get("script")
            or tool_args.get("input")
            or ""
        )
    elif isinstance(tool_args, str):
        cmd_raw = tool_args

    full_args_text = tool_args if isinstance(tool_args, str) else json.dumps(tool_args or {}, ensure_ascii=False)
    stripped_full = _strip_shell_comments(cmd_raw) if (is_shell_tool and cmd_raw) else ""
    segments = [seg.strip() for seg in _CMD_SPLIT_RE.split(stripped_full) if seg.strip()] if stripped_full else []
    if not segments:
        segments = [_strip_shell_comments(full_args_text) if is_shell_tool else full_args_text]

    file_writes = extract_file_writes(cfg, tname, tool_args) if is_file_tool else []

    for bg in cfg.bypass_guards:
        mode = str(bg.get("mode") or "warn_only").strip().lower()
        if mode == "off":
            continue
        raw_scopes = bg.get("scope")
        scopes = {str(s).strip().lower() for s in raw_scopes} if isinstance(raw_scopes, list) and raw_scopes else {"command"}

        matched = False
        matched_scope = ""
        if is_file_tool and "file_content" in scopes:
            if _match_file_content_rule(bg, tool_name=tname, file_writes=file_writes):
                matched = True
                matched_scope = "file_content"
        if not matched and not is_file_tool and "command" in scopes:
            if _match_command_rule(bg, is_shell_tool=is_shell_tool, aliases=aliases, segments=segments, stripped_full=stripped_full):
                matched = True
                matched_scope = "command"

        if matched:
            decision = mode if mode in {"deny", "ask", "force_ask"} else "allow"
            return {
                "ok": True,
                "matched": True,
                "guard_id": str(bg.get("id") or "bypass_guard"),
                "scope": matched_scope,
                "mode": mode,
                "decision": decision,
                "message": str(bg.get("message") or "Bypass guard triggered."),
            }

    return {"ok": True, "matched": False, "guard_id": "", "scope": "", "mode": "off", "decision": "allow", "message": ""}


def _extract_diy_intent_query(rel_path: str, content: str) -> str:
    stem = Path(rel_path).stem if rel_path else ""
    stem_words = re.sub(r"[_.\-/]+", " ", stem).strip()
    snippet_lines: list[str] = []
    for raw_ln in (content or "").splitlines():
        s = raw_ln.strip()
        if not s or s.startswith("#!"):
            continue
        s = re.sub(r"^(?:#|//|\"\"\"|'''|/\*|\*)\s*", "", s).strip()
        s = re.sub(r"(?:\"\"\"|'''|\*/)$", "", s).strip()
        if s:
            snippet_lines.append(s)
        if len(snippet_lines) >= 10:
            break
    combined = f"{stem_words} {' '.join(snippet_lines)}".strip()
    return combined[:240]


def check_diy_guard(
    cfg: GovernorConfig,
    tool_name: str,
    tool_args: dict[str, Any] | str | None,
    *,
    agov_find_called: bool,
    find_fn: Callable[[str, int], dict[str, Any]],
) -> dict[str, Any]:
    """Gate ad-hoc temporary script creation behind a prior `agov find` lookup."""
    dg = cfg.diy_guard
    if not bool(dg.get("enabled", False)):
        return {"ok": True, "matched": False, "decision": "allow", "reason": "", "matches": []}
    mode = str(dg.get("mode") or "deny").strip().lower()
    if mode == "off":
        return {"ok": True, "matched": False, "decision": "allow", "reason": "", "matches": []}

    file_writes = extract_file_writes(cfg, tool_name, tool_args)
    if not file_writes:
        return {"ok": True, "matched": False, "decision": "allow", "reason": "", "matches": []}

    target_globs = [str(g).strip() for g in (dg.get("target_globs") or []) if str(g).strip()]
    if not target_globs:
        return {"ok": True, "matched": False, "decision": "allow", "reason": "", "matches": []}
    raw_exts = dg.get("extensions")
    exts = {("." + str(e).lstrip(".")).lower() for e in (raw_exts if isinstance(raw_exts, list) and raw_exts else DEFAULT_DIY_EXTS)}
    allow_paths = [str(p).strip() for p in (dg.get("allow_paths") or []) if str(p).strip()]
    allow_eph = [str(g).strip() for g in (dg.get("allow_ephemeral_globs") or []) if str(g).strip()]
    enforce_eph = bool(dg.get("enforce_ephemeral_subdir", False))
    top_k = max(1, int(dg.get("top_k") or 3))
    eph_hint = allow_eph[0].replace("/**", "/") if allow_eph else "ephemeral/"

    for rel_p, content in file_writes:
        if not rel_p:
            continue
        if allow_paths and _path_allowed(rel_p, allow_paths):
            continue
        if Path(rel_p).suffix.lower() not in exts:
            continue
        if not any(glob_matches(rel_p, g) for g in target_globs):
            continue

        if agov_find_called:
            if allow_eph and any(glob_matches(rel_p, g) for g in allow_eph):
                continue
            if allow_eph and enforce_eph:
                msg = f"已执行过 `agov find`，但临时脚本 `{rel_p}` 不在规范目录 `{eph_hint}` 内；请写入 `{eph_hint}` 以便周期归档与转正。"
                return {
                    "ok": True,
                    "matched": True,
                    "rule_id": "DIY_EPHEMERAL_SUBDIR",
                    "mode": mode,
                    "decision": "deny" if mode == "deny" else "allow",
                    "path": rel_p,
                    "query": "",
                    "matches": [],
                    "reason": msg,
                }
            continue

        query = _extract_diy_intent_query(rel_p, content)
        short_q = Path(rel_p).stem.replace("_", " ").replace("-", " ").strip() or query[:40] or "意图"
        fres = find_fn(query, top_k) if query else {"matches": []}
        matches = list(fres.get("matches") or [])[:top_k]
        lines = [f"[DIY_REQUIRES_AGOV_FIND] 禁止未查先写临时脚本 `{rel_p}`。"]
        if matches:
            lines.append("仓库已有候选现成工具 (Top-" + str(len(matches)) + "):")
            for m in matches:
                cmd = m.get("canonical_cmd") or m.get("path") or m.get("short_id")
                lines.append(f"- {m['id']}: `{cmd}`")
        lines.append(f"请先运行 `agov find \"{short_q}\" --repo . --json` 核对现有工具；确认无现成工具后再写入 `{eph_hint}`。")
        return {
            "ok": True,
            "matched": True,
            "rule_id": "DIY_REQUIRES_AGOV_FIND",
            "mode": mode,
            "decision": "deny" if mode == "deny" else "allow",
            "path": rel_p,
            "query": query,
            "matches": matches,
            "reason": "\n".join(lines),
        }

    return {"ok": True, "matched": False, "decision": "allow", "reason": "", "matches": []}

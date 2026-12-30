"""Four-host Lazy MCP + PreToolUse hook synchronization, v1 backup, and rollback for Agent Hands v2.1."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
from typing import Any

from .config import hands_home_dir

ALL_HOSTS: tuple[str, ...] = ("agy", "claude", "codex", "dsh")
DSH_PROFILES: tuple[str, ...] = ("headless", "web", "desktop")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def resolve_agent_hands_binary(override: str = "", *, user_home: Path | None = None) -> str:
    if override and str(override).strip():
        return str(override).strip()
    found = shutil.which("agent-hands") or shutil.which("ahands")
    if found:
        return found
    base = Path(user_home).expanduser().resolve() if user_home else Path.home()
    ext = ".EXE" if sys.platform == "win32" else ""
    return str(base / ".local" / "bin" / f"agent-hands{ext}")


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(path)


def _sync_agy_mcp(user_home: Path, binary_path: str, *, dry_run: bool) -> dict[str, Any]:
    cfg_path = user_home / ".gemini" / "config" / "mcp_config.json"
    existing: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                existing = raw
        except (OSError, json.JSONDecodeError):
            existing = {}
    servers = existing.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        existing["mcpServers"] = servers
    entry = {
        "command": binary_path,
        "args": ["mcp"],
        "env": {"AHANDS_HOST": "agy"},
    }
    changed = servers.get("agent-hands") != entry
    servers["agent-hands"] = entry
    if changed and not dry_run:
        _write_json_atomic(cfg_path, existing)
    return {"host": "agy", "ok": True, "path": str(cfg_path), "changed": changed, "dry_run": dry_run, "mode": "native_lazy_mcp"}


def _sync_claude_mcp(user_home: Path, binary_path: str, *, dry_run: bool) -> dict[str, Any]:
    cfg_path = user_home / ".claude.json"
    existing: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                existing = raw
        except (OSError, json.JSONDecodeError):
            existing = {}
    servers = existing.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        existing["mcpServers"] = servers
    entry = {
        "type": "stdio",
        "command": binary_path,
        "args": ["mcp"],
        "env": {"AHANDS_HOST": "claude"},
    }
    changed = servers.get("agent-hands") != entry
    servers["agent-hands"] = entry
    if changed and not dry_run:
        _write_json_atomic(cfg_path, existing)
    return {"host": "claude", "ok": True, "path": str(cfg_path), "changed": changed, "dry_run": dry_run, "mode": "strict_headless_strip_plus_tool_search"}


def _toml_quote(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def _sync_codex_mcp(user_home: Path, binary_path: str, *, dry_run: bool) -> dict[str, Any]:
    cfg_path = user_home / ".codex" / "config.toml"
    norm_bin = binary_path.replace("\\", "/")
    section_block = (
        "[mcp_servers.agent-hands]\n"
        f"command = {_toml_quote(norm_bin)}\n"
        'args = ["mcp"]\n'
        'env = { AHANDS_HOST = "codex" }\n'
    )
    original = cfg_path.read_text(encoding="utf-8-sig") if cfg_path.is_file() else ""
    sec_re = re.compile(
        r"(?ms)^\[mcp_servers\.(?:\"agent-hands\"|agent-hands)\]\s*\r?\n(?:(?!^\[).*\r?\n?)*"
    )
    if sec_re.search(original):
        def _repl(m: re.Match[str]) -> str:
            tail = "\n" if m.group(0).endswith("\n\n") else ""
            return section_block + tail

        updated = sec_re.sub(_repl, original, count=1)
    else:
        sep = "\n\n" if original and not original.endswith("\n\n") else ("\n" if original and not original.endswith("\n") else "")
        updated = f"{original}{sep}{section_block}"
    changed = updated.replace("\r\n", "\n") != original.replace("\r\n", "\n")
    if changed and not dry_run:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cfg_path.with_suffix(".toml.tmp")
        tmp.write_text(updated, encoding="utf-8", newline="\n")
        tmp.replace(cfg_path)
    return {"host": "codex", "ok": True, "path": str(cfg_path), "changed": changed, "dry_run": dry_run, "mode": "headless_disable_flag_override"}


def _render_dsh_entry(indent: int, binary_path: str, profile: str) -> str:
    sp = " " * indent
    norm_bin = binary_path.replace("\\", "/")
    lines = [
        f"{sp}- id: mcp-agent-hands",
        f'{sp}  name: "@deepseek-ai/dsh-mcp-client"',
        f"{sp}  config:",
        f"{sp}    transport: stdio",
        f"{sp}    serverName: agent-hands",
        f'{sp}    command: "{norm_bin}"',
        f"{sp}    args:",
        f'{sp}      - "mcp"',
        f"{sp}    env:",
        f'{sp}      AHANDS_HOST: "dsh-{profile}"',
        f"{sp}    failOnStartupError: false",
    ]
    return "\n".join(lines) + "\n"


def _upsert_dsh_yaml_text(original: str, binary_path: str, profile: str) -> tuple[str, bool]:
    norm = original.replace("\r\n", "\n")
    # Check if mcp-agent-hands block already exists; replace it in place.
    existing_re = re.compile(
        r"(?m)^(?P<ind>[ \t]*)- id:\s*mcp-agent-hands\s*\n(?:(?P=ind)  .*\n)*"
    )
    m = existing_re.search(norm)
    if m:
        ind = len(m.group("ind"))
        block = _render_dsh_entry(ind, binary_path, profile)
        updated = norm[: m.start()] + block + norm[m.end() :]
        return updated, (updated != norm)

    # Otherwise insert cleanly right after an existing mcp-* block under `- insert:` (or append a new `- insert:`).
    anchor_re = re.compile(
        r"(?m)^(?P<ind>[ \t]*)- id:\s*mcp-[a-z0-9_-]+\s*\n(?:(?P=ind)  .*\n)*"
    )
    matches = list(anchor_re.finditer(norm))
    if matches:
        last_m = matches[-1]
        ind = len(last_m.group("ind"))
        block = _render_dsh_entry(ind, binary_path, profile)
        pos = last_m.end()
        if pos > 0 and norm[pos - 1] != "\n":
            block = "\n" + block
        updated = norm[:pos] + block + norm[pos:]
        return updated, True

    insert_re = re.compile(r"(?m)^- insert:\s*\n")
    im = insert_re.search(norm)
    if im:
        block = _render_dsh_entry(4, binary_path, profile)
        updated = norm[: im.end()] + block + norm[im.end() :]
        return updated, True

    sep = "\n" if norm and not norm.endswith("\n") else ""
    block = "- insert:\n" + _render_dsh_entry(4, binary_path, profile)
    updated = norm + sep + block
    return updated, True


def _sync_dsh_mcp(
    user_home: Path,
    binary_path: str,
    *,
    profiles: tuple[str, ...] = DSH_PROFILES,
    dry_run: bool,
) -> dict[str, Any]:
    prof_results: list[dict[str, Any]] = []
    any_changed = False
    for prof in profiles:
        pdir = user_home / ".dsh" / "profiles" / prof
        ypath = pdir / "cordis.patch.yml"
        if not pdir.is_dir():
            prof_results.append({"profile": prof, "exists": False, "path": str(ypath), "changed": False})
            continue
        original = ypath.read_text(encoding="utf-8-sig") if ypath.is_file() else ""
        updated, changed = _upsert_dsh_yaml_text(original, binary_path, prof)
        if changed:
            any_changed = True
            if not dry_run:
                tmp = ypath.with_suffix(".yml.tmp")
                tmp.write_text(updated, encoding="utf-8", newline="\n")
                tmp.replace(ypath)
        prof_results.append({"profile": prof, "exists": True, "path": str(ypath), "changed": changed})
    return {
        "host": "dsh",
        "ok": True,
        "changed": any_changed,
        "dry_run": dry_run,
        "profiles": prof_results,
        "mode": "dsh_mcp_lazy_plus_headless_patch_disable",
    }


def sync_repo_pre_tool_use_hooks(
    repo_root: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Attach non-destructive `agent-hands hook pre-tool-use` guards alongside existing repo hooks."""
    rroot = Path(repo_root).expanduser().resolve()
    written: list[str] = []

    # 1) Antigravity .agents/hooks.json
    agy_p = rroot / ".agents" / "hooks.json"
    agy_obj: dict[str, Any] = {}
    if agy_p.is_file():
        try:
            raw = json.loads(agy_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                agy_obj = raw
        except (OSError, json.JSONDecodeError):
            agy_obj = {}
    agy_entry = {
        "PreToolUse": [
            {
                "matcher": "run_command|call_mcp_tool|mcp_.*cua.*|mcp_.*browser.*",
                "hooks": [{"type": "command", "command": "agent-hands hook pre-tool-use", "timeout": 3}],
            }
        ]
    }
    if agy_obj.get("agent-hands-commit-guard") != agy_entry:
        agy_obj["agent-hands-commit-guard"] = agy_entry
        if not dry_run:
            _write_json_atomic(agy_p, agy_obj)
        written.append(str(agy_p))

    # 2) Claude .claude/settings.json
    cl_p = rroot / ".claude" / "settings.json"
    cl_obj: dict[str, Any] = {}
    if cl_p.is_file():
        try:
            raw = json.loads(cl_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                cl_obj = raw
        except (OSError, json.JSONDecodeError):
            cl_obj = {}
    cl_hooks = cl_obj.setdefault("hooks", {})
    if isinstance(cl_hooks, dict):
        pre = cl_hooks.get("PreToolUse") if isinstance(cl_hooks.get("PreToolUse"), list) else []
        kept = [
            g
            for g in pre
            if not (
                isinstance(g, dict)
                and any(
                    isinstance(h, dict) and "agent-hands hook pre-tool-use" in str(h.get("command") or "")
                    for h in (g.get("hooks") or [])
                )
            )
        ]
        new_grp = {
            "matcher": "Bash|mcp__cua.*|mcp__.*browser.*",
            "hooks": [{"type": "command", "command": "agent-hands hook pre-tool-use", "timeout": 3}],
        }
        updated_pre = kept + [new_grp]
        if updated_pre != pre:
            cl_hooks["PreToolUse"] = updated_pre
            if not dry_run:
                _write_json_atomic(cl_p, cl_obj)
            written.append(str(cl_p))

    # 3) Codex .codex/hooks.json
    cx_p = rroot / ".codex" / "hooks.json"
    cx_obj: dict[str, Any] = {}
    if cx_p.is_file():
        try:
            raw = json.loads(cx_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                cx_obj = raw
        except (OSError, json.JSONDecodeError):
            cx_obj = {}
    cx_hooks = cx_obj.setdefault("hooks", {})
    if isinstance(cx_hooks, dict):
        pre = cx_hooks.get("PreToolUse") if isinstance(cx_hooks.get("PreToolUse"), list) else []
        kept = [
            g
            for g in pre
            if not (
                isinstance(g, dict)
                and any(
                    isinstance(h, dict) and "agent-hands hook pre-tool-use" in str(h.get("command") or "")
                    for h in (g.get("hooks") or [])
                )
            )
        ]
        new_grp = {
            "matcher": "Bash|exec_command|shell|shell_command|mcp__cua.*|mcp__.*browser.*",
            "hooks": [
                {
                    "type": "command",
                    "command": "agent-hands hook pre-tool-use",
                    "commandWindows": "agent-hands hook pre-tool-use",
                    "timeout": 3,
                    "statusMessage": "Checking hands_commit anti-bypass guard",
                }
            ],
        }
        updated_pre = kept + [new_grp]
        if updated_pre != pre:
            cx_hooks["PreToolUse"] = updated_pre
            if not dry_run:
                _write_json_atomic(cx_p, cx_obj)
            written.append(str(cx_p))

    return {"ok": True, "dry_run": dry_run, "written": written}


def _host_backup_targets(user_home: Path, hhome: Path) -> list[tuple[str, Path]]:
    targets: list[tuple[str, Path]] = [
        ("hands_config", hhome / "config.json"),
        ("agy_mcp", user_home / ".gemini" / "config" / "mcp_config.json"),
        ("claude_json", user_home / ".claude.json"),
        ("codex_toml", user_home / ".codex" / "config.toml"),
    ]
    for prof in DSH_PROFILES:
        targets.append((f"dsh_{prof}_cordis", user_home / ".dsh" / "profiles" / prof / "cordis.patch.yml"))
    return targets


def backup_v1_state(
    backup_dir: Path,
    *,
    user_home: Path | None = None,
    hands_home: Path | None = None,
) -> dict[str, Any]:
    """Read-only snapshot of v1 config.json and 4-host config files with SHA-256 manifest."""
    uhome = Path(user_home).expanduser().resolve() if user_home else Path.home()
    hhome = hands_home_dir(hands_home)
    bdir = Path(backup_dir).expanduser().resolve()
    files_dir = bdir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    entries: list[dict[str, Any]] = []
    for key, src in _host_backup_targets(uhome, hhome):
        if src.is_file():
            dst = files_dir / f"{key}_{src.name}"
            shutil.copy2(src, dst)
            entries.append(
                {
                    "key": key,
                    "source_path": str(src),
                    "backup_file": dst.name,
                    "size_bytes": dst.stat().st_size,
                    "sha256": _sha256_file(dst),
                }
            )
        else:
            entries.append(
                {
                    "key": key,
                    "source_path": str(src),
                    "backup_file": "",
                    "missing_at_backup": True,
                }
            )

    manifest = {
        "schema_version": 1,
        "created_at_utc": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "user_home": str(uhome),
        "hands_home": str(hhome),
        "entries": entries,
    }
    _write_json_atomic(bdir / "manifest.json", manifest)
    return {"ok": True, "backup_dir": str(bdir), "backed_up_count": sum(1 for e in entries if e.get("backup_file")), "manifest": manifest}


def restore_v1_backup(
    backup_dir: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Restore backed-up host configs & v1 config.json while preserving v2 state.db audit trail."""
    bdir = Path(backup_dir).expanduser().resolve()
    mpath = bdir / "manifest.json"
    if not mpath.is_file():
        return {"ok": False, "error": f"Backup manifest not found: {mpath}"}
    manifest = json.loads(mpath.read_text(encoding="utf-8-sig"))
    files_dir = bdir / "files"
    restored: list[dict[str, Any]] = []
    for ent in manifest.get("entries") or []:
        bfile = str(ent.get("backup_file") or "")
        src_orig = Path(str(ent.get("source_path") or ""))
        if not bfile:
            continue
        bf_path = files_dir / bfile
        if not bf_path.is_file():
            return {"ok": False, "error": f"Missing backup file: {bf_path}"}
        expected_sha = str(ent.get("sha256") or "")
        if expected_sha and _sha256_file(bf_path) != expected_sha:
            return {"ok": False, "error": f"Checksum mismatch for {bf_path}"}
        if not dry_run:
            src_orig.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bf_path, src_orig)
        restored.append({"key": ent.get("key"), "target_path": str(src_orig), "dry_run": dry_run})
    return {
        "ok": True,
        "backup_dir": str(bdir),
        "dry_run": dry_run,
        "restored_count": len(restored),
        "restored": restored,
        "state_db_preserved": True,
    }


def sync_hosts(
    *,
    hosts: tuple[str, ...] | list[str] = ALL_HOSTS,
    user_home: Path | None = None,
    hands_home: Path | None = None,
    repo_root: Path | None = None,
    binary_path: str = "",
    backup_dir: Path | None = None,
    include_repo_hooks: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Synchronize `agent-hands` Lazy MCP across all 4 hosts with optional backup and repo PreToolUse hooks."""
    uhome = Path(user_home).expanduser().resolve() if user_home else Path.home()
    bin_resolved = resolve_agent_hands_binary(binary_path, user_home=uhome)
    norm_hosts: list[str] = []
    for h in hosts:
        hl = str(h or "").strip().lower()
        if hl == "antigravity":
            hl = "agy"
        if hl in ALL_HOSTS and hl not in norm_hosts:
            norm_hosts.append(hl)

    backup_res: dict[str, Any] | None = None
    if backup_dir is not None and not dry_run:
        backup_res = backup_v1_state(backup_dir, user_home=uhome, hands_home=hands_home)

    results: dict[str, Any] = {}
    for h in norm_hosts:
        if h == "agy":
            results[h] = _sync_agy_mcp(uhome, bin_resolved, dry_run=dry_run)
        elif h == "claude":
            results[h] = _sync_claude_mcp(uhome, bin_resolved, dry_run=dry_run)
        elif h == "codex":
            results[h] = _sync_codex_mcp(uhome, bin_resolved, dry_run=dry_run)
        elif h == "dsh":
            results[h] = _sync_dsh_mcp(uhome, bin_resolved, dry_run=dry_run)

    hooks_res: dict[str, Any] | None = None
    if include_repo_hooks and repo_root is not None:
        hooks_res = sync_repo_pre_tool_use_hooks(repo_root, dry_run=dry_run)

    return {
        "ok": all(bool(r.get("ok")) for r in results.values()),
        "binary": bin_resolved,
        "dry_run": dry_run,
        "hosts": results,
        "backup": backup_res,
        "repo_hooks": hooks_res,
    }

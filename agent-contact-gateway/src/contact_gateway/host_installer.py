"""Machine bootstrap (init), 4-host MCP installation (agy/claude/codex/dsh), and doctor diagnostics."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import sys
import tomllib
from typing import Any

import yaml

from .config import (
    CONTACT_CRED_KEYS,
    DEFAULT_LIMITS,
    get_state_dir,
    load_dotenv_map,
    utc_now,
)
from .gateway import ContactGateway


class _DshPatchLoader(yaml.SafeLoader):
    """SafeLoader that tolerates DSH's !!js expressions during patch validation."""


_DshPatchLoader.add_multi_constructor("!", lambda loader, suffix, node: str(node.value))
_DshPatchLoader.add_constructor("tag:yaml.org,2002:js", lambda loader, node: str(node.value))


def _format_env_line(key: str, value: str) -> str:
    clean = value.replace("\r", "").replace("\n", "").strip()
    if any(ch in clean for ch in (" ", "#", "\t")):
        escaped = clean.replace('"', '\\"')
        return f'{key}="{escaped}"'
    return f"{key}={clean}"


def init_gateway_home(
    *,
    state_dir: str | Path | None = None,
    from_env: str | Path | None = None,
    force: bool = False,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Initialize ~/.contact-gateway with allowlisted key import and limits.json."""
    target_dir = get_state_dir(state_dir, home_dir=home_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    created: list[str] = []
    skipped: list[str] = []

    example_path = target_dir / ".env.example"
    example_body = (
        "# Agent Contact Gateway credentials (never commit to Git)\n"
        "# Monid API key (free sft social/linkedin/people-enrich + $0 Apollo search + optional gated paid pool):\n"
        "MONID_API_KEY=\n"
        "# Official Apollo.io Scoped API Key (Free plan: live credit telemetry + org enrich):\n"
        "APOLLO_API_KEY=\n"
        "# Official Hunter.io Free API Key (50 credits/month for verification & fallback):\n"
        "HUNTER_API_KEY=\n"
    )
    if force or not example_path.exists():
        example_path.write_text(example_body, encoding="utf-8")
        created.append(str(example_path))
    else:
        skipped.append(str(example_path))

    env_target = target_dir / ".env"
    existing_env = load_dotenv_map(env_target) if env_target.is_file() else {}
    imported_keys: list[str] = []
    if from_env:
        src_env_path = Path(from_env)
        if not src_env_path.is_file():
            raise FileNotFoundError(f"Source .env file not found: {src_env_path}")
        src_map = load_dotenv_map(src_env_path)
        merged = dict(existing_env)
        for k in CONTACT_CRED_KEYS:
            val = str(src_map.get(k) or "").strip()
            if val and (force or not merged.get(k)):
                merged[k] = val
                imported_keys.append(k)
        lines = ["# Managed by agent-contact-gateway init"]
        for k in CONTACT_CRED_KEYS:
            if merged.get(k):
                lines.append(_format_env_line(k, merged[k]))
        env_target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        created.append(str(env_target))
    elif not env_target.exists():
        env_target.write_text("# Add your contact-gateway API keys here (see .env.example)\n", encoding="utf-8")
        created.append(str(env_target))

    limits_path = target_dir / "limits.json"
    if force or not limits_path.exists():
        limits_path.write_text(json.dumps(DEFAULT_LIMITS, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        created.append(str(limits_path))
    else:
        skipped.append(str(limits_path))

    return {
        "ok": True,
        "state_dir": str(target_dir),
        "created": created,
        "skipped": skipped,
        "imported_keys": imported_keys,
    }


def _resolve_command(command: str | None = None, command_args: list[str] | None = None) -> tuple[str, list[str]]:
    if command:
        return str(command), list(command_args or [])
    resolved = shutil.which("contact-gateway") or shutil.which("cgate")
    if resolved:
        return str(Path(resolved)), []
    return sys.executable, ["-m", "contact_gateway.cli"]


def _toml_str(s: str) -> str:
    return json.dumps(str(s), ensure_ascii=False)


def _upsert_codex_mcp_toml(raw_toml: str, cmd: str, mcp_args: list[str], *, host_tag: str = "codex") -> str:
    header = "[mcp_servers.contact-gateway]"
    env_header = "[mcp_servers.contact-gateway.env]"
    lines = raw_toml.splitlines()
    out: list[str] = []
    skip = False
    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if stripped in (header, env_header):
                skip = True
                continue
            skip = False
        if not skip:
            out.append(ln)

    while out and not out[-1].strip():
        out.pop()

    args_lit = ", ".join(_toml_str(a) for a in mcp_args)
    block = [
        "",
        header,
        f"command = {_toml_str(cmd)}",
        f"args = [{args_lit}]",
        "",
        env_header,
        f"CONTACT_GATEWAY_HOST = {_toml_str(host_tag)}",
    ]
    result = ("\n".join(out) + "\n" + "\n".join(block)).lstrip("\n") + "\n"
    tomllib.loads(result)
    return result


def _format_dsh_mcp_item(cmd: str, mcp_args: list[str], *, indent: str = "    ", host_tag: str = "dsh") -> list[str]:
    cmd_posix = cmd.replace("\\", "/")
    sub = indent + "  "
    sub2 = indent + "    "
    lines = [
        f"{indent}- id: contact-gateway",
        f"{sub}name: '@deepseek-ai/dsh-mcp-client'",
        f"{sub}config:",
        f"{sub2}transport: stdio",
        f"{sub2}serverName: contact-gateway",
        f"{sub2}command: '{cmd_posix}'",
        f"{sub2}args:",
    ]
    for a in mcp_args:
        lines.append(f"{sub2}  - '{a}'")
    lines.extend(
        [
            f"{sub2}env:",
            f"{sub2}  CONTACT_GATEWAY_HOST: '{host_tag}'",
            f"{sub2}failOnStartupError: false",
        ]
    )
    return lines


def _dsh_contact_entry_configured(raw: str) -> bool:
    """Return True only when the DSH contact-gateway item has the fields DSH requires to load it."""
    lines = raw.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^([ \t]*)-\s+id:\s*['\"]?contact-gateway['\"]?\s*(?:#.*)?$", line)
        if not m:
            continue
        indent_len = len(m.group(1))
        block = [line]
        for ln in lines[i + 1:]:
            if not ln.strip():
                continue
            stripped = ln.lstrip(" \t")
            if len(ln) - len(stripped) <= indent_len:
                break
            block.append(ln)
        item = "\n".join(block)
        if re.search(r"(?m)^[ \t]*name:\s*['\"]?@deepseek-ai/dsh-mcp-client['\"]?\s*(?:#.*)?$", item) and re.search(
            r"(?m)^[ \t]*serverName:\s*['\"]?contact-gateway['\"]?\s*(?:#.*)?$", item
        ):
            return True
    return False


def _upsert_dsh_cordis_patch(raw_yaml: str, cmd: str, mcp_args: list[str], *, host_tag: str = "dsh") -> str:
    text = raw_yaml.strip()
    if not text:
        new_lines = ["- insert:"] + _format_dsh_mcp_item(cmd, mcp_args, indent="    ", host_tag=host_tag)
        res = "\n".join(new_lines) + "\n"
        yaml.load(res, Loader=_DshPatchLoader)
        return res

    lines = raw_yaml.splitlines()
    out: list[str] = []
    i = 0
    replaced = False
    while i < len(lines):
        m = re.match(r"^([ \t]*)-\s+id:\s*['\"]?contact-gateway['\"]?\s*$", lines[i])
        if m:
            item_indent = m.group(1)
            indent_len = len(item_indent)
            j = i + 1
            while j < len(lines):
                ln = lines[j]
                if ln.strip() == "":
                    j += 1
                    continue
                lead = len(ln) - len(ln.lstrip(" \t"))
                if lead <= indent_len:
                    break
                j += 1
            out.extend(_format_dsh_mcp_item(cmd, mcp_args, indent=item_indent, host_tag=host_tag))
            replaced = True
            i = j
            continue
        out.append(lines[i])
        i += 1

    if not replaced:
        insert_idx = None
        insert_indent = "    "
        j = 0
        while j < len(out):
            if re.match(r"^-\s+insert:\s*$", out[j].strip()):
                k = j + 1
                has_mcp = False
                detected_indent = None
                while k < len(out):
                    ln = out[k]
                    if ln.strip() and not ln.startswith((" ", "\t")):
                        break
                    if "@deepseek-ai/dsh-mcp-client" in ln:
                        has_mcp = True
                    m_sub = re.match(r"^([ \t]+)- id:", ln)
                    if m_sub and detected_indent is None:
                        detected_indent = m_sub.group(1)
                    k += 1
                if has_mcp:
                    insert_idx = k
                    if detected_indent:
                        insert_indent = detected_indent
                    break
                j = k
                continue
            j += 1
        if insert_idx is not None:
            out = out[:insert_idx] + _format_dsh_mcp_item(cmd, mcp_args, indent=insert_indent, host_tag=host_tag) + out[insert_idx:]
        else:
            out.append("- insert:")
            out.extend(_format_dsh_mcp_item(cmd, mcp_args, indent="    ", host_tag=host_tag))

    result = "\n".join(out).rstrip() + "\n"
    parsed = yaml.load(result, Loader=_DshPatchLoader)
    if not isinstance(parsed, list):
        raise ValueError("Expected YAML list root in DSH cordis.patch.yml")
    return result


def install_mcp_configs(
    *,
    targets: list[str] | tuple[str, ...] = ("agy", "claude", "codex", "dsh"),
    command: str | None = None,
    command_args: list[str] | None = None,
    state_dir: str | Path | None = None,
    dry_run: bool = False,
    agy_config: str | Path | None = None,
    claude_config: str | Path | None = None,
    codex_config: str | Path | None = None,
    dsh_dir: str | Path | None = None,
    dsh_profiles: list[str] | tuple[str, ...] = ("desktop", "web", "headless"),
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Install contact-gateway stdio MCP entry across Antigravity, Claude Code, Codex, and DSH with backups."""
    home = home_dir or Path.home()
    sdir = get_state_dir(state_dir, home_dir=home)
    cmd, base_args = _resolve_command(command=command, command_args=command_args)
    mcp_args = list(base_args) + ["mcp"]

    target_paths = {
        "agy": Path(agy_config) if agy_config else (home / ".gemini" / "config" / "mcp_config.json"),
        "claude": Path(claude_config) if claude_config else (home / ".claude.json"),
        "codex": Path(codex_config) if codex_config else (home / ".codex" / "config.toml"),
    }
    dsh_root = Path(dsh_dir) if dsh_dir else (home / ".dsh")
    stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
    backup_dir = sdir / "backups"
    results: dict[str, Any] = {}

    for tgt in targets:
        if tgt == "dsh":
            profiles_root = dsh_root / "profiles"
            if not profiles_root.is_dir():
                results["dsh"] = {"ok": True, "skipped": True, "path": str(profiles_root)}
                continue
            prof_results: dict[str, Any] = {}
            for prof in dsh_profiles:
                pdir = profiles_root / prof
                cfg_path = pdir / "cordis.patch.yml"
                if not pdir.is_dir() and not cfg_path.is_file():
                    prof_results[prof] = {"ok": True, "skipped": True, "path": str(cfg_path)}
                    continue
                was_existing = cfg_path.is_file()
                raw = cfg_path.read_text(encoding="utf-8") if was_existing else ""
                new_raw = _upsert_dsh_cordis_patch(raw, cmd, mcp_args, host_tag=f"dsh-{prof}")
                backup_path = ""
                if not dry_run:
                    cfg_path.parent.mkdir(parents=True, exist_ok=True)
                    if was_existing:
                        backup_dir.mkdir(parents=True, exist_ok=True)
                        bkp = backup_dir / f"dsh-{prof}-{cfg_path.name}.{stamp}.bak"
                        shutil.copy2(cfg_path, bkp)
                        backup_path = str(bkp)
                    cfg_path.write_text(new_raw, encoding="utf-8")
                prof_results[prof] = {"ok": True, "path": str(cfg_path), "backup": backup_path, "dry_run": dry_run}
            results["dsh"] = {"ok": all(v.get("ok") for v in prof_results.values()), "profiles": prof_results}
            continue

        if tgt not in target_paths:
            results[tgt] = {"ok": False, "error": f"Unknown target: {tgt}"}
            continue
        cfg_path = target_paths[tgt]
        was_existing = cfg_path.is_file()
        raw = cfg_path.read_text(encoding="utf-8") if was_existing else ""
        if tgt in ("agy", "claude"):
            data = json.loads(raw) if raw.strip() else {}
            servers = data.setdefault("mcpServers", {})
            entry: dict[str, Any] = {"command": cmd, "args": mcp_args, "env": {"CONTACT_GATEWAY_HOST": tgt}}
            if tgt == "claude":
                entry = {"type": "stdio", **entry}
            servers["contact-gateway"] = entry
            new_raw = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        else:
            new_raw = _upsert_codex_mcp_toml(raw, cmd, mcp_args, host_tag="codex")

        backup_path = ""
        if not dry_run:
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            if was_existing:
                backup_dir.mkdir(parents=True, exist_ok=True)
                bkp = backup_dir / f"{tgt}-{cfg_path.name}.{stamp}.bak"
                shutil.copy2(cfg_path, bkp)
                backup_path = str(bkp)
            cfg_path.write_text(new_raw, encoding="utf-8")
        results[tgt] = {"ok": True, "path": str(cfg_path), "backup": backup_path, "dry_run": dry_run}

    return {"ok": all(v.get("ok") for v in results.values()), "dry_run": dry_run, "command": cmd, "args": mcp_args, "targets": results}


def run_doctor(
    *,
    state_dir: str | Path | None = None,
    live: bool = True,
    home_dir: Path | None = None,
    include_home: bool = True,
) -> dict[str, Any]:
    gw = ContactGateway(state_dir=state_dir, include_home=include_home, home_dir=home_dir)
    q = gw.quota_status(live=live)
    home = home_dir or Path.home()
    mcp_status: dict[str, Any] = {}
    for name, path in (
        ("agy", home / ".gemini" / "config" / "mcp_config.json"),
        ("claude", home / ".claude.json"),
        ("codex", home / ".codex" / "config.toml"),
    ):
        if not path.is_file():
            mcp_status[name] = {"exists": False, "configured": False}
            continue
        raw = path.read_text(encoding="utf-8", errors="replace")
        mcp_status[name] = {"exists": True, "configured": "contact-gateway" in raw, "path": str(path)}

    dsh_profiles = home / ".dsh" / "profiles"
    if dsh_profiles.is_dir():
        dsh_st = {}
        for prof in ("desktop", "web", "headless"):
            p = dsh_profiles / prof / "cordis.patch.yml"
            dsh_st[prof] = {
                "exists": p.is_file(),
                "configured": p.is_file() and _dsh_contact_entry_configured(p.read_text(encoding="utf-8", errors="replace")),
            }
        mcp_status["dsh"] = dsh_st

    return {
        "ok": len(q.get("alerts") or []) == 0,
        "state_dir": str(gw.state_dir),
        "providers": q["providers"],
        "local_ledger": q["local_ledger"],
        "limits": q["limits"],
        "mcp_hosts": mcp_status,
        "alerts": q["alerts"],
    }

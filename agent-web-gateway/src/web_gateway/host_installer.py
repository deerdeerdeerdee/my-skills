"""Machine bootstrap (init), 4-host MCP installation with WEB_GATEWAY_HOST injection, and live doctor diagnostics."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import sys
import tomllib
from typing import Any, Callable

import yaml

from .config import (
    GATEWAY_CRED_KEYS,
    find_template,
    get_package_version,
    get_state_dir,
    load_credentials,
    load_dotenv_map,
    load_routing_config,
    mask_secret,
    utc_now,
)
from .gateway import WebGateway, summarize_gateway_health
from .registry import ChannelRegistry
from .searxng_ops import query_wsl_keepalive_status, sync_searxng_config
from .transport import resolve_transport, tcp_probe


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
    from_db: str | Path | None = None,
    with_searxng: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Initialize machine-wide ~/.web-gateway home, templates, and optional key/DB migration."""
    target_dir = get_state_dir(state_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    created: list[str] = []
    skipped: list[str] = []

    example_path = target_dir / ".env.example"
    example_body = (
        "# Agent Web Gateway v1.0 credentials (never commit to Git)\n"
        "# Pool B — Recurring free pools ($0, no credit card):\n"
        "KEENABLE_API_KEY=\n"
        "LANGSEARCH_API_KEY=\n"
        "TAVILY_API_KEY=\n"
        "FIRECRAWL_API_KEY=\n"
        "FIRECRAWL_CREDITS_REMAINING=1000\n"
        "BRIGHTDATA_API_TOKEN=\n"
        "# Pool B — High-value starter grants (no card; auto-drained on exhaustion):\n"
        "JINA_API_KEY=\n"
        "SERPER_API_KEY=\n"
        "BOCHA_API_KEY=\n"
        "EXA_API_KEY=\n"
        "# Pool C — Metered RMB floor fallback (¥0.005/call, auto-reads ~/.dsh/.credentials.yaml if unset):\n"
        "DEEPSEEK_API_KEY=\n"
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
        for k in GATEWAY_CRED_KEYS:
            val = str(src_map.get(k) or "").strip()
            if val and (force or not merged.get(k)):
                merged[k] = val
                imported_keys.append(k)
        lines = ["# Managed by agent-web-gateway init"]
        for k in GATEWAY_CRED_KEYS:
            if merged.get(k):
                lines.append(_format_env_line(k, merged[k]))
        for k, v in merged.items():
            if k not in GATEWAY_CRED_KEYS and v:
                lines.append(_format_env_line(k, v))
        env_target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        created.append(str(env_target))
    elif not env_target.exists():
        env_target.write_text("# Add your web-gateway API keys here (see .env.example)\n", encoding="utf-8")
        created.append(str(env_target))

    config_target = target_dir / "config.yaml"
    if force or not config_target.exists():
        src_routing = find_template("routing.defaults.yaml", state_dir=None)
        config_target.write_text(src_routing.read_text(encoding="utf-8"), encoding="utf-8")
        created.append(str(config_target))
    else:
        skipped.append(str(config_target))

    channels_target = target_dir / "channels.yaml"
    if not channels_target.exists():
        channels_target.write_text(
            "# Optional per-machine channel overrides & custom zero-code REST channels.\n"
            "# Built-in defaults are loaded automatically from the installed agent-web-gateway package.\n"
            "channels: {}\n",
            encoding="utf-8",
        )
        created.append(str(channels_target))
    else:
        skipped.append(str(channels_target))

    db_copied = False
    db_target = target_dir / "web_gateway.db"
    if from_db:
        src_db_path = Path(from_db)
        if not src_db_path.is_file():
            raise FileNotFoundError(f"Source SQLite DB not found: {src_db_path}")
        same_file = src_db_path.resolve() == db_target.resolve()
        if not same_file and (force or not db_target.exists()):
            shutil.copy2(src_db_path, db_target)
            db_copied = True
            created.append(str(db_target))
        else:
            skipped.append(str(db_target))

    if with_searxng:
        sync_res = sync_searxng_config(state_dir=target_dir, force=force)
        created.extend(sync_res.get("written") or [])

    loaded_creds = load_credentials(state_dir=target_dir, include_home=False)
    return {
        "ok": True,
        "version": get_package_version(),
        "state_dir": str(target_dir),
        "created": created,
        "skipped": skipped,
        "imported_keys": imported_keys,
        "db_copied": db_copied,
        "credentials_masked": {k: mask_secret(v) for k, v in loaded_creds.items() if k != "FIRECRAWL_CREDITS_REMAINING"},
    }


def _resolve_gateway_command(command: str | None = None, command_args: list[str] | None = None) -> tuple[str, list[str]]:
    if command:
        return str(command), list(command_args or [])
    which_bin = shutil.which("web-gateway")
    if which_bin:
        return which_bin, []
    argv0 = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if argv0 and argv0.stem.lower() in {"web-gateway", "wgate"} and argv0.exists():
        return str(argv0.resolve()), []
    return sys.executable, ["-m", "web_gateway.cli"]


def _upsert_codex_mcp_toml(raw_text: str, cmd: str, mcp_args: list[str], *, host_tag: str = "codex") -> str:
    section_block = "\n".join(
        [
            '[mcp_servers."web-gateway"]',
            f"command = {json.dumps(cmd)}",
            f"args = {json.dumps(mcp_args)}",
            "startup_timeout_sec = 20",
            f'env = {{ WEB_GATEWAY_HOST = "{host_tag}" }}',
        ]
    )
    lines = raw_text.splitlines()
    out: list[str] = []
    i = 0
    replaced = False
    header_re = re.compile(r"^\s*\[(.+)\]\s*(?:#.*)?$")
    while i < len(lines):
        m = header_re.match(lines[i])
        if m:
            sect = m.group(1).strip()
            norm_sect = sect.replace('"', "").replace("'", "")
            is_wg = norm_sect == "mcp_servers.web-gateway" or norm_sect.startswith("mcp_servers.web-gateway.")
            if is_wg:
                if not replaced:
                    out.append(section_block)
                    replaced = True
                i += 1
                while i < len(lines) and not header_re.match(lines[i]):
                    i += 1
                continue
        out.append(lines[i])
        i += 1

    if not replaced:
        if out and out[-1].strip():
            out.append("")
        out.append(section_block)

    result = "\n".join(out).rstrip() + "\n"
    tomllib.loads(result)
    return result


def _format_dsh_mcp_item(cmd: str, mcp_args: list[str], indent: str = "    ", *, host_tag: str = "dsh") -> list[str]:
    cmd_norm = cmd.replace("\\", "/")
    lines = [
        f"{indent}- id: mcp-web-gateway",
        f'{indent}  name: "@deepseek-ai/dsh-mcp-client"',
        f"{indent}  config:",
        f"{indent}    transport: stdio",
        f"{indent}    serverName: web-gateway",
        f"{indent}    command: {json.dumps(cmd_norm, ensure_ascii=False)}",
    ]
    if mcp_args:
        lines.append(f"{indent}    args:")
        for arg in mcp_args:
            lines.append(f"{indent}      - {json.dumps(str(arg).replace(chr(92), '/'), ensure_ascii=False)}")
    else:
        lines.append(f"{indent}    args: []")
    lines.append(f"{indent}    env:")
    lines.append(f'{indent}      WEB_GATEWAY_HOST: "{host_tag}"')
    lines.append(f"{indent}    failOnStartupError: false")
    return lines


def _upsert_dsh_cordis_patch(raw_text: str, cmd: str, mcp_args: list[str], *, host_tag: str = "dsh") -> str:
    """Surgically upsert mcp-web-gateway into a DSH cordis.patch.yml without mangling comments or quoted keys."""
    lines = raw_text.splitlines()
    item_re = re.compile(r"^([ \t]*)- id:\s*mcp-web-gateway\s*(?:#.*)?$")
    out: list[str] = []
    i = 0
    replaced = False

    while i < len(lines):
        m = item_re.match(lines[i])
        if m:
            indent = m.group(1)
            indent_len = len(indent)
            if not replaced:
                out.extend(_format_dsh_mcp_item(cmd, mcp_args, indent=indent, host_tag=host_tag))
                replaced = True
            i += 1
            while i < len(lines):
                ln = lines[i]
                stripped = ln.lstrip(" \t")
                cur_indent = len(ln) - len(stripped)
                if stripped and (cur_indent < indent_len or (cur_indent == indent_len and stripped.startswith("-"))):
                    break
                i += 1
            continue
        out.append(lines[i])
        i += 1

    if not replaced:
        insert_idx: int | None = None
        insert_indent = "    "
        j = 0
        while j < len(out):
            if re.match(r"^- insert:\s*(?:#.*)?$", out[j]):
                k = j + 1
                has_mcp = False
                detected_indent: str | None = None
                while k < len(out):
                    ln = out[k]
                    if ln and not ln[0].isspace():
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
            new_item = _format_dsh_mcp_item(cmd, mcp_args, indent=insert_indent, host_tag=host_tag)
            out = out[:insert_idx] + new_item + out[insert_idx:]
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
    custom_state_dir_arg: str | Path | None = None,
    dry_run: bool = False,
    agy_config: str | Path | None = None,
    claude_config: str | Path | None = None,
    codex_config: str | Path | None = None,
    dsh_dir: str | Path | None = None,
    dsh_profiles: list[str] | tuple[str, ...] = ("desktop", "web", "headless"),
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Install or update web-gateway stdio MCP entry across Antigravity, Claude Code, Codex, and DeepSeek Harness."""
    home = home_dir or Path.home()
    sdir = get_state_dir(state_dir, home_dir=home)
    cmd, base_args = _resolve_gateway_command(command=command, command_args=command_args)
    mcp_args = list(base_args)
    if custom_state_dir_arg:
        mcp_args.extend(["--state-dir", str(custom_state_dir_arg)])
    mcp_args.append("mcp")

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
                results["dsh"] = {"ok": True, "skipped": True, "reason": "dsh profiles directory not found", "path": str(profiles_root), "profiles": {}}
                continue
            prof_results: dict[str, Any] = {}
            for prof in dsh_profiles:
                pdir = profiles_root / prof
                cfg_path = pdir / "cordis.patch.yml"
                if not pdir.is_dir() and not cfg_path.is_file():
                    prof_results[prof] = {"ok": True, "skipped": True, "path": str(cfg_path)}
                    continue
                backup_path = ""
                was_existing = cfg_path.is_file()
                raw = cfg_path.read_text(encoding="utf-8") if was_existing else ""
                new_raw = _upsert_dsh_cordis_patch(raw, cmd, mcp_args, host_tag=f"dsh-{prof}")
                if not dry_run:
                    cfg_path.parent.mkdir(parents=True, exist_ok=True)
                    if was_existing:
                        backup_dir.mkdir(parents=True, exist_ok=True)
                        bkp = backup_dir / f"dsh-{prof}-{cfg_path.name}.{stamp}.bak"
                        shutil.copy2(cfg_path, bkp)
                        backup_path = str(bkp)
                    cfg_path.write_text(new_raw, encoding="utf-8")
                prof_results[prof] = {
                    "ok": True,
                    "path": str(cfg_path),
                    "existed": was_existing,
                    "backup": backup_path,
                    "dry_run": dry_run,
                    "entry": {"command": cmd.replace("\\", "/"), "args": mcp_args, "env": {"WEB_GATEWAY_HOST": f"dsh-{prof}"}},
                }
            results["dsh"] = {"ok": all(v.get("ok") for v in prof_results.values()), "dry_run": dry_run, "profiles": prof_results}
            continue

        if tgt not in target_paths:
            results[tgt] = {"ok": False, "error": f"Unknown target: {tgt}"}
            continue
        cfg_path = target_paths[tgt]
        backup_path = ""
        was_existing = cfg_path.is_file()
        raw = cfg_path.read_text(encoding="utf-8") if was_existing else ""

        if tgt in ("agy", "claude"):
            data = json.loads(raw) if raw.strip() else {}
            if not isinstance(data, dict):
                raise ValueError(f"Expected JSON object in {cfg_path}")
            servers = data.setdefault("mcpServers", {})
            if tgt == "claude":
                entry: dict[str, Any] = {"type": "stdio", "command": cmd, "args": mcp_args, "env": {"WEB_GATEWAY_HOST": "claude"}}
            else:
                entry = {"command": cmd, "args": mcp_args, "env": {"WEB_GATEWAY_HOST": "agy"}}
            servers["web-gateway"] = entry
            new_raw = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        else:
            new_raw = _upsert_codex_mcp_toml(raw, cmd, mcp_args, host_tag="codex")

        if not dry_run:
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            if was_existing:
                backup_dir.mkdir(parents=True, exist_ok=True)
                bkp = backup_dir / f"{tgt}-{cfg_path.name}.{stamp}.bak"
                shutil.copy2(cfg_path, bkp)
                backup_path = str(bkp)
            cfg_path.write_text(new_raw, encoding="utf-8")

        results[tgt] = {
            "ok": True,
            "path": str(cfg_path),
            "existed": was_existing,
            "backup": backup_path,
            "dry_run": dry_run,
            "entry": {"command": cmd, "args": mcp_args, "env": {"WEB_GATEWAY_HOST": tgt}},
        }

    return {"ok": all(v.get("ok") for v in results.values()), "dry_run": dry_run, "command": cmd, "args": mcp_args, "targets": results}


def _detect_redundant_mcps(home: Path) -> list[dict[str, str]]:
    redundant: list[dict[str, str]] = []
    redundant_names = {"firecrawl-mcp", "firecrawl", "exa", "tavily", "brightdata", "serper"}
    for cfg_path in (
        home / ".gemini" / "settings.json",
        home / ".gemini" / "config" / "mcp_config.json",
        home / ".claude.json",
    ):
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            servers = data.get("mcpServers") or {}
            if isinstance(servers, dict):
                for name in servers:
                    if str(name).lower() in redundant_names:
                        redundant.append({"path": str(cfg_path), "server": str(name)})
        except Exception:
            continue
    return redundant


def _dsh_web_entry_configured(raw: str) -> bool:
    lines = raw.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^([ \t]*)-\s+id:\s*['\"]?mcp-web-gateway['\"]?\s*(?:#.*)?$", line)
        if not m:
            continue
        indent_len = len(m.group(1))
        block = [line]
        for ln in lines[i + 1 :]:
            if not ln.strip():
                continue
            stripped = ln.lstrip(" \t")
            if len(ln) - len(stripped) <= indent_len:
                break
            block.append(ln)
        item = "\n".join(block)
        if re.search(r"(?m)^[ \t]*name:\s*['\"]?@deepseek-ai/dsh-mcp-client['\"]?\s*(?:#.*)?$", item) and re.search(
            r"(?m)^[ \t]*serverName:\s*['\"]?web-gateway['\"]?\s*(?:#.*)?$", item
        ):
            return True
    return False


def _inspect_mcp_targets(
    *,
    agy_config: str | Path | None = None,
    claude_config: str | Path | None = None,
    codex_config: str | Path | None = None,
    dsh_dir: str | Path | None = None,
    dsh_profiles: list[str] | tuple[str, ...] = ("desktop", "web", "headless"),
    home_dir: Path | None = None,
) -> dict[str, Any]:
    home = home_dir or Path.home()
    paths = {
        "agy": Path(agy_config) if agy_config else (home / ".gemini" / "config" / "mcp_config.json"),
        "claude": Path(claude_config) if claude_config else (home / ".claude.json"),
        "codex": Path(codex_config) if codex_config else (home / ".codex" / "config.toml"),
    }
    out: dict[str, Any] = {}
    for name, p in paths.items():
        if not p.is_file():
            out[name] = {"exists": False, "configured": False, "path": str(p)}
            continue
        try:
            if p.suffix == ".toml":
                parsed = tomllib.loads(p.read_text(encoding="utf-8"))
                entry = (parsed.get("mcp_servers") or {}).get("web-gateway")
            else:
                parsed = json.loads(p.read_text(encoding="utf-8"))
                entry = (parsed.get("mcpServers") or {}).get("web-gateway")
            out[name] = {
                "exists": True,
                "configured": isinstance(entry, dict),
                "path": str(p),
                "command": entry.get("command") if isinstance(entry, dict) else None,
                "args": entry.get("args") if isinstance(entry, dict) else None,
                "host_tag": ((entry.get("env") or {}).get("WEB_GATEWAY_HOST") if isinstance(entry, dict) else None),
            }
        except Exception as exc:
            out[name] = {"exists": True, "configured": False, "path": str(p), "error": str(exc)}

    dsh_root = Path(dsh_dir) if dsh_dir else (home / ".dsh")
    dsh_info: dict[str, Any] = {}
    for prof in dsh_profiles:
        p = dsh_root / "profiles" / prof / "cordis.patch.yml"
        if not p.is_file():
            dsh_info[prof] = {"exists": False, "configured": False, "path": str(p)}
            continue
        try:
            raw = p.read_text(encoding="utf-8")
            configured = _dsh_web_entry_configured(raw)
            dsh_info[prof] = {"exists": True, "configured": configured, "path": str(p)}
        except Exception as exc:
            dsh_info[prof] = {"exists": True, "configured": False, "path": str(p), "error": str(exc)}
    out["dsh"] = {
        "exists": any(v.get("exists") for v in dsh_info.values()),
        "configured": all(v.get("configured") for v in dsh_info.values() if v.get("exists")) and any(v.get("exists") for v in dsh_info.values()),
        "profiles": dsh_info,
    }
    return out


def run_doctor(
    *,
    state_dir: str | Path | None = None,
    agy_config: str | Path | None = None,
    claude_config: str | Path | None = None,
    codex_config: str | Path | None = None,
    dsh_dir: str | Path | None = None,
    tcp_probe_fn: Callable[[str, int, float], tuple[bool, float, str]] | None = None,
    home_dir: Path | None = None,
    include_home: bool = True,
    live: bool = False,
) -> dict[str, Any]:
    """Diagnostic check for state home, channel registry, routing, transport, credentials, DB quota, and MCP mounts."""
    home = home_dir or Path.home()
    target_dir = get_state_dir(state_dir, home_dir=home)
    registry = ChannelRegistry.load(state_dir=target_dir)
    config = load_routing_config(state_dir=target_dir)
    creds = load_credentials(state_dir=target_dir, home_dir=home, include_home=include_home, extra_keys=registry.auth_env_keys())
    _, transport_mode = resolve_transport("https://example.com")

    sx_spec = registry.get("searxng")
    sx_status = sx_spec.status if sx_spec else "retired"
    sx_info: dict[str, Any] = {"status": sx_status, "retired": sx_status == "retired"}
    if sx_status != "retired":
        sx_url = str((config.get("network") or {}).get("searxng_url") or "http://127.0.0.1:8888")
        import urllib.parse

        sx_parsed = urllib.parse.urlparse(sx_url)
        sx_host = sx_parsed.hostname or "127.0.0.1"
        sx_port = sx_parsed.port or 8888
        probe_ms = float((config.get("network") or {}).get("searxng_probe_timeout_ms", 300)) / 1000.0
        probe_fn = tcp_probe_fn or tcp_probe
        sx_ok, sx_lat, sx_err = probe_fn(sx_host, sx_port, probe_ms)
        sx_info.update({"url": sx_url, "reachable": sx_ok, "latency_ms": sx_lat, "error": sx_err})
    sx_info["keepalive"] = query_wsl_keepalive_status() if include_home else {"supported": False, "installed": False}

    health = summarize_gateway_health(target_dir, config=config)
    mcp = _inspect_mcp_targets(
        agy_config=agy_config,
        claude_config=claude_config,
        codex_config=codex_config,
        dsh_dir=dsh_dir,
        home_dir=home,
    )
    redundant = _detect_redundant_mcps(home) if include_home else []

    active_channels = [
        c.to_summary(has_key=bool(c.auth_env and creds.get(c.auth_env)))
        for c in registry.all_channels(include_retired=False)
    ]

    live_probes: list[dict[str, Any]] = []
    if live:
        gw = WebGateway(state_dir=target_dir, config=config, registry=registry, creds=creds)
        for ch in registry.all_channels(kind="search", include_retired=False):
            if ch.auth_env and not creds.get(ch.auth_env):
                continue
            blk, _ = gw.storage.get_health_block(ch.id)
            if blk:
                live_probes.append({"channel": ch.id, "skipped": blk})
                continue
            live_probes.append(gw.probe_channel(ch.id))

    config_file = target_dir / "config.yaml"
    legacy_file = target_dir / "search-routing.json"
    routing_source = str(config_file if config_file.is_file() else (legacy_file if legacy_file.is_file() else find_template("routing.defaults.yaml")))

    out: dict[str, Any] = {
        "ok": True,
        "version": get_package_version(),
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "global_cli": shutil.which("web-gateway") or "",
        "state_dir": str(target_dir),
        "routing_file": routing_source,
        "transport_probe_mode": transport_mode,
        "searxng": sx_info,
        "credentials_masked": {k: mask_secret(v) for k, v in creds.items() if k != "FIRECRAWL_CREDITS_REMAINING"},
        "channels_configured": [c["id"] for c in active_channels if c["configured"]],
        "channels_unconfigured_ready": [f"{c['id']} ({c['auth_env']})" for c in active_channels if not c["configured"]],
        "db_exists": (target_dir / "web_gateway.db").is_file(),
        "quota_summary": health,
        "mcp_targets": mcp,
        "redundant_standalone_mcps": redundant,
    }
    if live:
        out["live_probes"] = live_probes
    return out

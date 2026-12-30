"""Static reachability analysis combining scheduler YAML and Python AST import/subprocess graphs."""
from __future__ import annotations

import ast
from collections import deque
from pathlib import Path
import re
from typing import Any

import yaml

from .config import GovernorConfig, to_posix

_SCRIPT_REF_RE = re.compile(r"(?:^|[\s/\\\"'`(])(?:scripts[/\\])?([A-Za-z0-9_.-]+\.(?:py|mjs|js))\b", re.IGNORECASE)
_INACTIVE_LIFECYCLES = frozenset({"retired", "deprecated", "archived", "disabled"})


def _is_test_script(rel_posix: str) -> bool:
    low = rel_posix.lower()
    name = Path(low).name
    parts = Path(low).parts
    return name.startswith("test_") or name.endswith("_test.py") or "tests" in parts


def _scan_text_for_caps(
    text: str,
    *,
    known_script_files: dict[str, str],
    ext_binaries: dict[str, str],
) -> set[str]:
    found: set[str] = set()
    if not text:
        return found
    for m in _SCRIPT_REF_RE.finditer(text):
        fname = m.group(1).lower()
        if fname in known_script_files:
            found.add(known_script_files[fname])
    for binary, ext_id in ext_binaries.items():
        if binary and re.search(rf"(?<![a-z0-9_-]){re.escape(binary)}(?![a-z0-9_-])", text, flags=re.IGNORECASE):
            found.add(ext_id)
    return found


def _scan_scheduler_refs(
    cfg: GovernorConfig,
    *,
    known_script_files: dict[str, str],
    script_stem_to_id: dict[str, str],
    ext_binaries: dict[str, str],
) -> tuple[dict[str, set[str]], dict[str, Any]]:
    """Parse active tasks in `.agent-scheduler/scheduler.yaml` for script/skill/MCP/CLI refs."""
    sched_rel = str(cfg.telemetry.get("scheduler_config") or ".agent-scheduler/scheduler.yaml").strip()
    sched_path = Path(sched_rel)
    if not sched_path.is_absolute():
        sched_path = (cfg.repo_root / sched_path).resolve()
    refs: dict[str, set[str]] = {}
    meta: dict[str, Any] = {"scheduler_config": to_posix(sched_rel), "exists": sched_path.is_file(), "active_tasks": 0}
    if not sched_path.is_file():
        return refs, meta

    try:
        data = yaml.safe_load(sched_path.read_text(encoding="utf-8-sig")) or {}
    except (OSError, yaml.YAMLError):
        return refs, meta
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list):
        return refs, meta

    def _add(cap_id: str, task_id: str) -> None:
        if cap_id:
            refs.setdefault(cap_id, set()).add(f"scheduler:{task_id}")

    for task in tasks:
        if not isinstance(task, dict):
            continue
        if task.get("enabled", True) is False:
            continue
        harness = task.get("harness") if isinstance(task.get("harness"), dict) else {}
        lifecycle = str(harness.get("lifecycle") or task.get("lifecycle") or "active").strip().lower()
        if lifecycle in _INACTIVE_LIFECYCLES:
            continue
        tid = str(task.get("id") or "").strip()
        if not tid:
            continue
        meta["active_tasks"] += 1

        # Skills
        for sk_list in (task.get("preload_skills"), task.get("skills"), harness.get("required_skills")):
            if isinstance(sk_list, list):
                for sk in sk_list:
                    s = str(sk or "").strip()
                    if s:
                        _add(f"skill:{s}", tid)

        # MCPs / external tools
        for mcp_list in (task.get("required_mcps"), task.get("mcps")):
            if isinstance(mcp_list, list):
                for mcp in mcp_list:
                    m = str(mcp or "").strip()
                    if m:
                        _add(f"ext:{m}", tid)
                        _add(f"mcp:{m}", tid)

        # Output contract validator script prefix (e.g. `outreach_qa:d4_d10`, `deterministic_script:run-multichannel`)
        oc = harness.get("output_contract") if isinstance(harness.get("output_contract"), dict) else {}
        val_str = str(oc.get("validator") or "").strip()
        if val_str:
            for part in val_str.split(":"):
                p_low = part.strip().lower()
                if p_low in script_stem_to_id:
                    _add(script_stem_to_id[p_low], tid)

        # Shell commands in steps / cmd / command
        cmd_texts: list[str] = []
        for ck in ("cmd", "command"):
            if isinstance(task.get(ck), str) and task[ck].strip():
                cmd_texts.append(task[ck])
        for st in task.get("steps") or []:
            if isinstance(st, dict):
                for ck in ("cmd", "command"):
                    if isinstance(st.get(ck), str) and st[ck].strip():
                        cmd_texts.append(st[ck])

        # Prompt file references
        pf_rel = str(task.get("prompt_file") or "").strip()
        if pf_rel:
            pf = (cfg.repo_root / pf_rel).resolve()
            if pf.is_file():
                try:
                    cmd_texts.append(pf.read_text(encoding="utf-8-sig", errors="replace"))
                except OSError:
                    pass

        for txt in cmd_texts:
            for cap_id in _scan_text_for_caps(txt, known_script_files=known_script_files, ext_binaries=ext_binaries):
                _add(cap_id, tid)

    return refs, meta


def _build_python_ast_graph(
    cfg: GovernorConfig,
    *,
    scripts_dir: Path,
    known_script_files: dict[str, str],
    ext_binaries: dict[str, str],
) -> tuple[dict[str, set[str]], dict[str, str], int]:
    """Build directed static reference graph among Python scripts under `scripts/`."""
    if not scripts_dir.is_dir():
        return {}, {}, 0

    mod_to_node: dict[str, str] = {}
    node_to_path: dict[str, Path] = {}
    for py in sorted(scripts_dir.rglob("*.py")):
        if not py.is_file():
            continue
        rel_repo = to_posix(py.relative_to(cfg.repo_root))
        if _is_test_script(rel_repo):
            continue
        rel_scripts = to_posix(py.relative_to(scripts_dir))
        node_id = f"file:{rel_repo}"
        node_to_path[node_id] = py
        parts = list(Path(rel_scripts).with_suffix("").parts)
        if parts and parts[-1] == "__init__":
            pkg_mod = ".".join(parts[:-1])
            if pkg_mod:
                mod_to_node[pkg_mod] = node_id
                mod_to_node[f"scripts.{pkg_mod}"] = node_id
        else:
            mod = ".".join(parts)
            mod_to_node[mod] = node_id
            mod_to_node[f"scripts.{mod}"] = node_id
            if len(parts) == 1:
                mod_to_node[parts[0]] = node_id

    edges: dict[str, set[str]] = {}
    for node_id, py in node_to_path.items():
        try:
            src = py.read_text(encoding="utf-8-sig", errors="replace")
            tree = ast.parse(src, filename=str(py))
        except (OSError, SyntaxError, ValueError):
            continue

        rel_scripts = to_posix(py.relative_to(scripts_dir))
        pkg_parts = list(Path(rel_scripts).parent.parts)
        out_targets: set[str] = set()

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = str(alias.name or "").strip()
                    if name in mod_to_node:
                        out_targets.add(mod_to_node[name])
                    else:
                        top = name.split(".", 1)[0]
                        if top in mod_to_node:
                            out_targets.add(mod_to_node[top])
            elif isinstance(node, ast.ImportFrom):
                base_parts: list[str] = []
                if node.level and node.level > 0:
                    trim = len(pkg_parts) - (node.level - 1)
                    base_parts = pkg_parts[: max(0, trim)]
                if node.module:
                    base_parts.extend(node.module.split("."))
                base_mod = ".".join(p for p in base_parts if p)
                if base_mod in mod_to_node:
                    out_targets.add(mod_to_node[base_mod])
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub_mod = f"{base_mod}.{alias.name}" if base_mod else alias.name
                    if sub_mod in mod_to_node:
                        out_targets.add(mod_to_node[sub_mod])
            elif isinstance(node, ast.Call):
                # importlib.import_module("mod") / __import__("mod")
                func_name = ""
                if isinstance(node.func, ast.Name):
                    func_name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    func_name = node.func.attr
                if func_name in {"import_module", "__import__"} and node.args:
                    arg0 = node.args[0]
                    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str) and arg0.value in mod_to_node:
                        out_targets.add(mod_to_node[arg0.value])
                elif func_name in {"run", "Popen", "call", "check_call", "check_output"}:
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and len(sub.value) <= 240:
                            for cap_id in _scan_text_for_caps(
                                sub.value, known_script_files=known_script_files, ext_binaries=ext_binaries
                            ):
                                out_targets.add(cap_id)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                sval = node.value
                if len(sval) <= 240 and any(ext in sval.lower() for ext in (".py", ".mjs", ".js")):
                    for cap_id in _scan_text_for_caps(sval, known_script_files=known_script_files, ext_binaries={}):
                        out_targets.add(cap_id)

        out_targets.discard(node_id)
        if out_targets:
            edges[node_id] = out_targets

    return edges, {v: k for k, v in mod_to_node.items()}, len(node_to_path)


def analyze_static_reachability(
    cfg: GovernorConfig,
    index: dict[str, Any],
    *,
    direct_active_ids: set[str],
) -> dict[str, Any]:
    """Compute statically reachable capabilities from active scheduler tasks & active-direct scripts."""
    scripts_rel = str(cfg.telemetry.get("scripts_dir") or "scripts").strip()
    scripts_dir = (cfg.repo_root / scripts_rel).resolve()

    known_script_files: dict[str, str] = {}
    script_stem_to_id: dict[str, str] = {}
    file_node_to_cap: dict[str, str] = {}
    cap_to_file_node: dict[str, str] = {}
    ext_binaries: dict[str, str] = {}

    for item in index.get("items") or []:
        cid = str(item.get("id") or "")
        sid = str(item.get("short_id") or "")
        kind = str(item.get("kind") or "")
        if kind == "script":
            rel = to_posix(str(item.get("path") or "")).lstrip("./")
            if rel:
                known_script_files[Path(rel).name.lower()] = cid
                known_script_files[rel.lower()] = cid
                fnode = f"file:{rel}"
                file_node_to_cap[fnode] = cid
                cap_to_file_node[cid] = fnode
                script_stem_to_id[Path(rel).stem.lower()] = cid
            if sid:
                script_stem_to_id[sid.lower()] = cid
        elif kind == "external_tool":
            b = str(item.get("binary") or "").strip()
            if b:
                ext_binaries[b] = cid

    # Also register non-exposed `.py` files under `scripts/` so scheduler -> hidden subpkg -> exposed script traverses!
    if scripts_dir.is_dir():
        for py in scripts_dir.rglob("*.py"):
            if not py.is_file():
                continue
            rel = to_posix(py.relative_to(cfg.repo_root))
            if _is_test_script(rel):
                continue
            fnode = f"file:{rel}"
            known_script_files.setdefault(py.name.lower(), fnode)
            known_script_files.setdefault(rel.lower(), fnode)
            script_stem_to_id.setdefault(py.stem.lower(), fnode)

    sched_refs, sched_meta = _scan_scheduler_refs(
        cfg,
        known_script_files=known_script_files,
        script_stem_to_id=script_stem_to_id,
        ext_binaries=ext_binaries,
    )
    ast_edges, _, ast_file_count = _build_python_ast_graph(
        cfg,
        scripts_dir=scripts_dir,
        known_script_files=known_script_files,
        ext_binaries=ext_binaries,
    )

    embedded_by: dict[str, set[str]] = {}
    queue: deque[tuple[str, str]] = deque()
    visited_nodes: set[str] = set()

    # Seed 1: Scheduler-referenced capabilities & files
    for cap_or_node, sources in sched_refs.items():
        for src in sources:
            embedded_by.setdefault(cap_or_node, set()).add(src)
            if cap_or_node in file_node_to_cap:
                embedded_by.setdefault(file_node_to_cap[cap_or_node], set()).add(src)
        start_node = cap_to_file_node.get(cap_or_node, cap_or_node)
        if start_node.startswith("file:") and start_node not in visited_nodes:
            visited_nodes.add(start_node)
            label = file_node_to_cap.get(start_node, start_node)
            queue.append((start_node, label))

    # Seed 2: Runtime ACTIVE_DIRECT scripts
    for cid in sorted(direct_active_ids):
        fnode = cap_to_file_node.get(cid)
        if fnode and fnode not in visited_nodes:
            visited_nodes.add(fnode)
            queue.append((fnode, cid))

    # BFS along AST import/subprocess edges
    while queue:
        cur_node, caller_label = queue.popleft()
        for target in ast_edges.get(cur_node, ()):
            target_cap = file_node_to_cap.get(target, target)
            if target_cap != caller_label and target != cur_node:
                embedded_by.setdefault(target_cap, set()).add(caller_label)
            next_node = cap_to_file_node.get(target, target)
            if next_node.startswith("file:") and next_node not in visited_nodes:
                visited_nodes.add(next_node)
                next_label = file_node_to_cap.get(next_node, next_node)
                queue.append((next_node, next_label))

    return {
        "embedded_by": {k: sorted(v)[:8] for k, v in embedded_by.items()},
        "summary": {
            "scheduler_config": sched_meta["scheduler_config"],
            "scheduler_exists": sched_meta["exists"],
            "scheduler_active_tasks": sched_meta["active_tasks"],
            "ast_files_scanned": ast_file_count,
            "static_roots": len(sched_refs) + sum(1 for cid in direct_active_ids if cid in cap_to_file_node),
        },
    }

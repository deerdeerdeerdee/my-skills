"""Zero-copy 4-source capability graph compiler with stat() fingerprint cache."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any

import yaml

from .config import DEFAULT_EXPOSE_KINDS, GovernorConfig, to_posix

_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", re.DOTALL)


def _norm_str_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        return [x.strip() for x in raw.split(",") if x.strip()]
    return []


def _parse_frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}, text.strip()
    try:
        fm = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        fm = {}
    return (fm if isinstance(fm, dict) else {}), m.group(2).strip()


def _resolve_active_playbook_stage(cfg: GovernorConfig) -> str:
    pb = cfg.sources.get("playbooks")
    if not isinstance(pb, dict):
        return ""
    asf = pb.get("active_stage_from")
    if not isinstance(asf, dict):
        return str(pb.get("active_stage") or "").strip()
    default_stage = str(asf.get("default") or "").strip()
    pfile = str(asf.get("policy_file") or "").strip()
    key = str(asf.get("key") or "current_business_stage").strip()
    if not pfile:
        return default_stage
    target = cfg.repo_root / pfile
    if not target.is_file():
        return default_stage
    try:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
        val = str(raw.get(key) or "").strip() if isinstance(raw, dict) else ""
        return val or default_stage
    except (OSError, json.JSONDecodeError):
        return default_stage


def _global_skill_roots(home_dir: Path | None = None) -> list[Path]:
    home = Path(home_dir).expanduser().resolve() if home_dir else Path.home()
    return [
        home / ".agents" / "skills",
        home / ".gemini" / "config" / "skills",
        home / ".claude" / "skills",
    ]


def _collect_source_files(
    cfg: GovernorConfig,
    *,
    include_global_skills: bool | None = None,
    home_dir: Path | None = None,
) -> dict[str, list[Path]]:
    sources = cfg.sources
    files: dict[str, list[Path]] = {
        "manifest": [cfg.manifest_path] if cfg.manifest_path.is_file() else [],
        "script_registry": [],
        "policy": [],
        "project_skills": [],
        "global_skills": [],
        "playbooks": [],
    }

    sr = sources.get("script_registry")
    if isinstance(sr, dict) and str(sr.get("path") or "").strip():
        p = cfg.repo_root / str(sr["path"]).strip()
        if p.is_file():
            files["script_registry"].append(p)

    pb = sources.get("playbooks")
    if isinstance(pb, dict):
        asf = pb.get("active_stage_from")
        if isinstance(asf, dict) and str(asf.get("policy_file") or "").strip():
            pf = cfg.repo_root / str(asf["policy_file"]).strip()
            if pf.is_file():
                files["policy"].append(pf)
        cdir_raw = str(pb.get("cards_dir") or "").strip()
        if cdir_raw:
            cdir = cfg.repo_root / cdir_raw
            if cdir.is_dir():
                for md in sorted(cdir.rglob("*.md")):
                    if md.is_file() and md.name.lower() != "readme.md":
                        files["playbooks"].append(md)

    sk = sources.get("skills")
    sk_cfg = sk if isinstance(sk, dict) else {}
    proj_dirs = _norm_str_list(sk_cfg.get("project_dirs")) or [".agents/skills"]
    only_proj_names = {x.lower() for x in _norm_str_list(sk_cfg.get("only_project_names"))}
    for rel in proj_dirs:
        pdir = cfg.repo_root / rel
        if pdir.is_dir():
            for child in sorted(pdir.iterdir()):
                smd = child / "SKILL.md"
                if child.is_dir() and smd.is_file():
                    if only_proj_names and child.name.lower() not in only_proj_names:
                        continue
                    files["project_skills"].append(smd)

    use_global = bool(sk_cfg.get("include_global", True)) if include_global_skills is None else bool(include_global_skills)
    if use_global:
        seen_names: set[str] = set()
        for root in _global_skill_roots(home_dir):
            if not root.is_dir():
                continue
            for child in sorted(root.iterdir()):
                smd = child / "SKILL.md"
                if child.is_dir() and smd.is_file() and child.name not in seen_names:
                    seen_names.add(child.name)
                    files["global_skills"].append(smd)

    return files


def compute_sources_fingerprint(
    cfg: GovernorConfig,
    source_files: dict[str, list[Path]],
    *,
    include_global_skills: bool | None = None,
) -> str:
    """Compute fast SHA-256 fingerprint over (path, mtime_ns, size) of all capability sources."""
    h = hashlib.sha256()
    h.update(f"v2|g:{include_global_skills}\n".encode("utf-8"))
    for bucket in sorted(source_files.keys()):
        h.update(f"[{bucket}]\n".encode("utf-8"))
        for p in source_files[bucket]:
            try:
                st = p.stat()
                rec = f"{to_posix(p)}|{st.st_mtime_ns}|{st.st_size}\n"
            except OSError:
                rec = f"{to_posix(p)}|missing\n"
            h.update(rec.encode("utf-8"))
    return h.hexdigest()


def _extract_first_bullet_or_sentence(body: str, max_chars: int = 160) -> str:
    for line in (body or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith(">"):
            continue
        s = re.sub(r"^[-*•]\s*", "", s)
        s = re.sub(r"\s+", " ", s)
        if len(s) >= 8:
            return s[:max_chars]
    compact = re.sub(r"\s+", " ", (body or "").strip())
    return compact[:max_chars]


def compile_index(
    cfg: GovernorConfig,
    *,
    include_global_skills: bool | None = None,
    home_dir: Path | None = None,
    probe_binaries: bool = False,
    write_cache: bool = True,
) -> dict[str, Any]:
    """Compile unified capability graph directly from live sources (zero dual-write)."""
    source_files = _collect_source_files(cfg, include_global_skills=include_global_skills, home_dir=home_dir)
    fp = compute_sources_fingerprint(cfg, source_files, include_global_skills=include_global_skills)
    items: list[dict[str, Any]] = []
    dormant_items: list[dict[str, Any]] = []
    counts = {"script": 0, "skill": 0, "playbook": 0, "external_tool": 0, "hidden_internal_scripts": 0, "dormant_playbooks": 0}

    # 1. Scripts from script_registry (expose only agent-callable kinds)
    sr_cfg = cfg.sources.get("script_registry") if isinstance(cfg.sources.get("script_registry"), dict) else {}
    expose_kinds = set(_norm_str_list(sr_cfg.get("expose_kinds")) or DEFAULT_EXPOSE_KINDS)
    for reg_path in source_files["script_registry"]:
        try:
            reg_data = json.loads(reg_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            reg_data = {}
        for entry in reg_data.get("scripts") or []:
            if not isinstance(entry, dict):
                continue
            rel = to_posix(str(entry.get("path") or "").strip()).lstrip("./")
            if not rel:
                continue
            lifecycle = str(entry.get("lifecycle") or entry.get("status") or "active").strip().lower()
            if lifecycle in {"retired", "deprecated", "archived"}:
                continue
            kind_raw = str(entry.get("kind") or "cli_module").strip()
            explicit_expose = entry.get("expose_to_agent")
            exposed = bool(explicit_expose) if explicit_expose is not None else (kind_raw in expose_kinds)
            if not exposed:
                counts["hidden_internal_scripts"] += 1
                continue
            sid = str(entry.get("id") or Path(rel).stem).strip()
            summary = str(entry.get("summary") or entry.get("purpose") or "").strip()
            enf = str(entry.get("enforcement") or "C_ON_DEMAND").strip()
            cmd = str(entry.get("canonical_cmd") or "").strip()
            if not cmd:
                if rel.endswith(".py"):
                    cmd = f"uv run {rel} --help"
                elif rel.endswith(".mjs") or rel.endswith(".js"):
                    cmd = f"node {rel}"
            items.append({
                "id": f"script:{sid}", "short_id": sid, "kind": "script", "script_kind": kind_raw,
                "domain": str(entry.get("domain") or "general").strip(), "enforcement": enf,
                "title": sid, "summary": summary, "intent_tags": _norm_str_list(entry.get("intent_tags")),
                "intent_patterns": _norm_str_list(entry.get("intent_patterns")),
                "replaces_diy": _norm_str_list(entry.get("replaces_diy")),
                "preconditions": _norm_str_list(entry.get("preconditions")),
                "canonical_cmd": cmd, "path": rel, "priority": int(entry.get("priority") or 50),
            })
            counts["script"] += 1

    # 2. Skills (project first, then global deduplicated)
    sk_cfg = cfg.sources.get("skills") if isinstance(cfg.sources.get("skills"), dict) else {}
    ignore_skills = {x.lower() for x in _norm_str_list(sk_cfg.get("ignore_names"))}
    skill_overrides = sk_cfg.get("overrides") if isinstance(sk_cfg.get("overrides"), dict) else {}
    seen_skill_names: set[str] = set()
    for scope, paths in (("project", source_files["project_skills"]), ("global", source_files["global_skills"])):
        for smd in paths:
            fm, _body = _parse_frontmatter(smd)
            sname = str(fm.get("name") or smd.parent.name).strip()
            if not sname or sname.lower() in ignore_skills or sname in seen_skill_names:
                continue
            seen_skill_names.add(sname)
            ov = skill_overrides.get(sname) if isinstance(skill_overrides.get(sname), dict) else {}
            desc = str(fm.get("description") or "").strip()
            rel_path = to_posix(smd.relative_to(cfg.repo_root)) if scope == "project" else to_posix(smd)
            items.append({
                "id": f"skill:{sname}", "short_id": sname, "kind": "skill", "scope": scope,
                "domain": str(ov.get("domain") or ("project" if scope == "project" else "global")).strip(),
                "enforcement": str(ov.get("enforcement") or ("B_CONTEXT_PUSH" if scope == "project" else "C_ON_DEMAND")).strip(),
                "title": sname, "summary": desc[:320],
                "intent_tags": _norm_str_list(ov.get("intent_tags")) or _norm_str_list(fm.get("intent_tags")),
                "intent_patterns": _norm_str_list(ov.get("intent_patterns")),
                "replaces_diy": _norm_str_list(ov.get("replaces_diy")),
                "preconditions": _norm_str_list(ov.get("preconditions")),
                "canonical_cmd": f"Read skill `{sname}` ({rel_path})", "path": rel_path,
                "priority": int(ov.get("priority") or (65 if scope == "project" else 45)),
            })
            counts["skill"] += 1

    # 3. Playbook Cards (stage-gated)
    active_stage = _resolve_active_playbook_stage(cfg)
    for md in source_files["playbooks"]:
        fm, body = _parse_frontmatter(md)
        status = str(fm.get("status") or "active").strip().lower()
        if status != "active":
            continue
        bstage = str(fm.get("business_stage") or "").strip()
        cid = str(fm.get("card_id") or md.stem).strip()
        rel_path = to_posix(md.relative_to(cfg.repo_root))
        domain = md.parent.name
        if active_stage and bstage and bstage != active_stage:
            counts["dormant_playbooks"] += 1
            dormant_items.append({
                "id": f"playbook:{cid}",
                "short_id": cid,
                "kind": "playbook",
                "domain": domain,
                "business_stage": bstage,
                "active_stage": active_stage,
                "title": str(fm.get("title") or cid).strip(),
                "path": rel_path,
            })
            continue
        items.append({
            "id": f"playbook:{cid}", "short_id": cid, "kind": "playbook", "domain": domain,
            "business_stage": bstage, "workflow_stage": _norm_str_list(fm.get("workflow_stage")),
            "enforcement": "B_CONTEXT_PUSH", "title": str(fm.get("title") or cid).strip(),
            "summary": _extract_first_bullet_or_sentence(body),
            "intent_tags": _norm_str_list(fm.get("triggers")) + _norm_str_list(fm.get("workflow_stage")),
            "intent_patterns": [], "tracks": _norm_str_list(fm.get("tracks")) or ["ALL"],
            "markets": _norm_str_list(fm.get("markets")) or ["ALL"], "replaces_diy": [], "preconditions": [],
            "canonical_cmd": f"Apply playbook `{cid}` ({rel_path})", "path": rel_path,
            "priority": int(fm.get("priority") or 60),
        })
        counts["playbook"] += 1

    # 4. External CLIs / MCPs declared in governor.yaml
    ext_list = cfg.sources.get("external_tools")
    for ext in ext_list if isinstance(ext_list, list) else []:
        if not isinstance(ext, dict):
            continue
        eid = str(ext.get("id") or "").strip()
        if not eid:
            continue
        binary = str(ext.get("binary") or "").strip()
        available = bool(shutil.which(binary)) if (probe_binaries and binary) else None
        domains = _norm_str_list(ext.get("domain_stage") or ext.get("domain"))
        items.append({
            "id": f"ext:{eid}", "short_id": eid, "kind": "external_tool",
            "tool_kind": str(ext.get("kind") or "external_cli").strip(),
            "binary": binary, "available": available,
            "domain": domains[0] if domains else "general", "domains": domains,
            "enforcement": str(ext.get("enforcement") or "C_ON_DEMAND").strip(),
            "title": str(ext.get("title") or eid).strip(), "summary": str(ext.get("summary") or "").strip(),
            "intent_tags": _norm_str_list(ext.get("intent_tags")),
            "intent_patterns": _norm_str_list(ext.get("intent_patterns")),
            "replaces_diy": _norm_str_list(ext.get("replaces_diy")),
            "preconditions": _norm_str_list(ext.get("preconditions")),
            "canonical_cmd": str(ext.get("canonical_cmd") or "").strip(),
            "path": "", "priority": int(ext.get("priority") or 65),
        })
        counts["external_tool"] += 1

    index = {
        "schema_version": 1,
        "compiler_version": 2,
        "project_id": cfg.project_id,
        "active_stage": active_stage,
        "fingerprint": fp,
        "compiled_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "counts": counts,
        "items": items,
        "dormant_items": dormant_items,
    }

    if write_cache:
        cache_path = cfg.cache_dir / "capability-index.json"
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, cache_path)
            if cfg.manifest_path.is_file():
                from .config import resolve_main_repo_root

                st = cfg.manifest_path.stat()
                dgit = resolve_main_repo_root(cfg.repo_root) / ".git"
                mcache = (dgit / "agov-manifest-cache.json") if dgit.is_dir() else (cfg.cache_dir / ".manifest-cache.json")
                mtmp = mcache.with_suffix(".json.tmp")
                mtmp.write_text(
                    json.dumps(
                        {"manifest_path": to_posix(cfg.manifest_path), "sig": f"{st.st_mtime_ns}:{st.st_size}", "raw": cfg.raw},
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                os.replace(mtmp, mcache)
        except OSError:
            pass

    return index


def load_or_compile_index(
    cfg: GovernorConfig,
    *,
    include_global_skills: bool | None = None,
    home_dir: Path | None = None,
    force_rebuild: bool = False,
) -> dict[str, Any]:
    """Load compiled capability index from cache if stat() fingerprint matches; recompile automatically otherwise."""
    if not force_rebuild:
        cache_path = cfg.cache_dir / "capability-index.json"
        if cache_path.is_file():
            try:
                source_files = _collect_source_files(
                    cfg, include_global_skills=include_global_skills, home_dir=home_dir
                )
                fp = compute_sources_fingerprint(cfg, source_files, include_global_skills=include_global_skills)
                cached = json.loads(cache_path.read_text(encoding="utf-8-sig"))
                if isinstance(cached, dict) and cached.get("fingerprint") == fp and isinstance(cached.get("items"), list):
                    return cached
            except (OSError, json.JSONDecodeError):
                pass
    return compile_index(cfg, include_global_skills=include_global_skills, home_dir=home_dir, write_cache=True)

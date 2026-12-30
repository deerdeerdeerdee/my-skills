"""Configuration loader, schema validation, and worktree-safe state path resolution."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any

import yaml

MANIFEST_REL = ".agent-governor/governor.yaml"
VALID_ENFORCEMENTS: tuple[str, ...] = ("A_MANDATORY", "B_CONTEXT_PUSH", "C_ON_DEMAND")
VALID_GATE_MODES: tuple[str, ...] = ("off", "warn_only", "enforce")
VALID_BYPASS_MODES: tuple[str, ...] = ("off", "warn_only", "ask", "force_ask", "deny")
VALID_BYPASS_SCOPES: tuple[str, ...] = ("command", "file_content")
VALID_DIY_MODES: tuple[str, ...] = ("off", "warn_only", "deny")
VALID_PATH_OPS: tuple[str, ...] = ("read", "write")
DEFAULT_EXPOSE_KINDS: tuple[str, ...] = ("cli_module", "cli_facade", "ci_guard", "browser_helper")


def to_posix(path: str | Path) -> str:
    return str(path).replace("\\", "/")


def resolve_repo_root(repo: str | Path | None = None) -> Path:
    """Resolve repository root by stopping at the nearest `.agent-governor/governor.yaml` or `.git`."""
    start = Path(repo).expanduser().resolve() if repo else Path.cwd().resolve()
    if start.is_file():
        start = start.parent
    for cand in (start, *start.parents):
        if (cand / ".agent-governor" / "governor.yaml").is_file() or (cand / ".git").exists():
            return cand
    return start


def resolve_main_repo_root(repo_root: Path) -> Path:
    """Resolve the primary checkout root when `repo_root` is a linked Git worktree."""
    dot_git = repo_root / ".git"
    if not dot_git.is_file():
        return repo_root
    try:
        text = dot_git.read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        return repo_root
    m = re.match(r"^gitdir:\s*(.+)$", text, flags=re.IGNORECASE)
    if not m:
        return repo_root
    gitdir = Path(m.group(1).strip())
    if not gitdir.is_absolute():
        gitdir = (repo_root / gitdir).resolve()
    else:
        gitdir = gitdir.resolve()
    parts = gitdir.parts
    for idx in range(len(parts) - 1, -1, -1):
        if parts[idx].lower() == "worktrees" and idx >= 2 and parts[idx - 1].lower() == ".git":
            return Path(*parts[: idx - 1]).resolve()
    return repo_root


def _resolve_state_path(
    repo_root: Path,
    raw_path: str,
    *,
    share_across_worktrees: bool = True,
    state_dir_override: Path | None = None,
    default_state_rel: str = ".agent-governor/state",
) -> Path:
    raw = (raw_path or "").strip()
    if state_dir_override is not None:
        base_override = Path(state_dir_override).expanduser().resolve()
        if not raw or raw == default_state_rel:
            return base_override
        norm_raw = to_posix(raw).lstrip("./")
        norm_def = to_posix(default_state_rel).lstrip("./").rstrip("/")
        if norm_def and (norm_raw == norm_def or norm_raw.startswith(norm_def + "/")):
            suffix = norm_raw[len(norm_def) :].lstrip("/")
            return (base_override / suffix).resolve() if suffix else base_override
    if not raw:
        raw = default_state_rel
    p = Path(raw).expanduser()
    if p.is_absolute():
        return p.resolve()
    anchor = resolve_main_repo_root(repo_root) if share_across_worktrees else repo_root
    return (anchor / p).resolve()


@dataclass(frozen=True)
class GovernorConfig:
    repo_root: Path
    manifest_path: Path
    project_id: str
    project_name: str
    state_dir: Path
    receipt_db: Path
    cache_dir: Path
    usage_log: Path
    misses_log: Path
    raw: dict[str, Any] = field(default_factory=dict)

    def _dict_sec(self, key: str) -> dict[str, Any]:
        val = self.raw.get(key)
        return val if isinstance(val, dict) else {}

    @property
    def sources(self) -> dict[str, Any]:
        return self._dict_sec("sources")

    @property
    def gates(self) -> dict[str, Any]:
        return self._dict_sec("gates")

    @property
    def routing(self) -> dict[str, Any]:
        return self._dict_sec("routing")

    @property
    def bypass_guards(self) -> list[dict[str, Any]]:
        val = self.raw.get("bypass_guards")
        return [x for x in val if isinstance(x, dict)] if isinstance(val, list) else []

    @property
    def diy_guard(self) -> dict[str, Any]:
        return self._dict_sec("diy_guard")

    @property
    def stop_checks(self) -> dict[str, Any]:
        return self._dict_sec("stop_checks")

    @property
    def telemetry(self) -> dict[str, Any]:
        return self._dict_sec("telemetry")

    @property
    def evals(self) -> dict[str, Any]:
        return self._dict_sec("evals")


def validate_manifest_dict(data: dict[str, Any]) -> list[str]:
    """Validate raw governor.yaml mapping and return list of schema error messages."""
    errs: list[str] = []
    if not isinstance(data, dict):
        return ["governor.yaml root must be a YAML mapping"]
    if int(data.get("schema_version") or 0) != 1:
        errs.append(f"schema_version must be 1 (got {data.get('schema_version')!r})")
    proj = data.get("project")
    if not isinstance(proj, dict) or not str(proj.get("id") or "").strip():
        errs.append("project.id is required")

    gates = data.get("gates")
    if gates is not None:
        if not isinstance(gates, dict):
            errs.append("gates must be a mapping")
        else:
            dmode = str(gates.get("default_mode") or "warn_only").strip().lower()
            if dmode not in VALID_GATE_MODES:
                errs.append(f"gates.default_mode invalid: {dmode!r} (allowed: {VALID_GATE_MODES})")
            rules = gates.get("rules") or []
            if not isinstance(rules, list):
                errs.append("gates.rules must be a list")
            else:
                seen_ids: set[str] = set()
                for idx, rule in enumerate(rules):
                    if not isinstance(rule, dict):
                        errs.append(f"gates.rules[{idx}] must be a mapping")
                        continue
                    rid = str(rule.get("id") or "").strip()
                    if not rid:
                        errs.append(f"gates.rules[{idx}] missing id")
                    elif rid in seen_ids:
                        errs.append(f"gates.rules duplicate id: {rid}")
                    seen_ids.add(rid)
                    rmode = str(rule.get("mode") or dmode).strip().lower()
                    if rmode not in VALID_GATE_MODES:
                        errs.append(f"gates.rules[{rid}].mode invalid: {rmode!r}")
                    reqs = rule.get("required_receipts")
                    if not isinstance(reqs, list) or not reqs:
                        errs.append(f"gates.rules[{rid}] requires non-empty required_receipts list")
                    else:
                        for rj, req in enumerate(reqs):
                            if not isinstance(req, dict) or not str(req.get("kind") or "").strip():
                                errs.append(f"gates.rules[{rid}].required_receipts[{rj}] missing kind")

    bguards = data.get("bypass_guards")
    if bguards is not None:
        if not isinstance(bguards, list):
            errs.append("bypass_guards must be a list")
        else:
            for idx, bg in enumerate(bguards):
                if not isinstance(bg, dict):
                    errs.append(f"bypass_guards[{idx}] must be a mapping")
                    continue
                bid = str(bg.get("id") or f"idx:{idx}").strip()
                bmode = str(bg.get("mode") or "warn_only").strip().lower()
                if bmode not in VALID_BYPASS_MODES:
                    errs.append(f"bypass_guards[{bid}].mode invalid: {bmode!r}")
                pat = str(bg.get("pattern") or "").strip()
                if pat:
                    try:
                        re.compile(pat)
                    except re.error as exc:
                        errs.append(f"bypass_guards[{bid}].pattern invalid regex: {exc}")
                scopes = bg.get("scope")
                if scopes is not None:
                    if not isinstance(scopes, list) or not scopes:
                        errs.append(f"bypass_guards[{bid}].scope must be a non-empty list")
                    else:
                        for sc in scopes:
                            sc_s = str(sc or "").strip().lower()
                            if sc_s not in VALID_BYPASS_SCOPES:
                                errs.append(f"bypass_guards[{bid}].scope invalid: {sc!r} (allowed: {VALID_BYPASS_SCOPES})")
                exts = bg.get("extensions")
                if exts is not None and (not isinstance(exts, list) or not all(isinstance(x, str) for x in exts)):
                    errs.append(f"bypass_guards[{bid}].extensions must be a list of strings")

    routing = data.get("routing")
    if routing is not None:
        if not isinstance(routing, dict):
            errs.append("routing must be a mapping")
        else:
            ca = routing.get("concept_aliases")
            if ca is not None:
                if isinstance(ca, dict):
                    for k, v in ca.items():
                        if not isinstance(k, str) or not k.strip():
                            errs.append("routing.concept_aliases keys must be non-empty strings")
                        elif isinstance(v, str):
                            if not v.strip():
                                errs.append(f"routing.concept_aliases[{k!r}] string value must be non-empty")
                        elif isinstance(v, list):
                            if not all(isinstance(a, str) and a.strip() for a in v):
                                errs.append(f"routing.concept_aliases[{k!r}] list must contain non-empty strings")
                        else:
                            errs.append(f"routing.concept_aliases[{k!r}] must be a string or list of strings")
                elif isinstance(ca, list):
                    for idx, item in enumerate(ca):
                        if not isinstance(item, dict):
                            errs.append(f"routing.concept_aliases[{idx}] must be a mapping")
                            continue
                        canon = item.get("canonical") or item.get("target") or item.get("term")
                        als = item.get("aliases") or item.get("synonyms") or item.get("alias") or item.get("from")
                        if not isinstance(canon, str) or not canon.strip():
                            errs.append(f"routing.concept_aliases[{idx}] missing non-empty canonical")
                        if isinstance(als, str):
                            if not als.strip():
                                errs.append(f"routing.concept_aliases[{idx}].aliases string must be non-empty")
                        elif isinstance(als, list):
                            if not als or not all(isinstance(a, str) and a.strip() for a in als):
                                errs.append(f"routing.concept_aliases[{idx}].aliases must be a non-empty list of strings")
                        else:
                            errs.append(f"routing.concept_aliases[{idx}] requires aliases (string or list of strings)")
                else:
                    errs.append("routing.concept_aliases must be a mapping or list")

            pt = routing.get("path_triggers")
            if pt is not None:
                if not isinstance(pt, list):
                    errs.append("routing.path_triggers must be a list")
                else:
                    for idx, item in enumerate(pt):
                        if not isinstance(item, dict):
                            errs.append(f"routing.path_triggers[{idx}] must be a mapping")
                            continue
                        pid = str(item.get("id") or item.get("route_id") or item.get("domain") or "").strip()
                        if not pid:
                            errs.append(f"routing.path_triggers[{idx}] requires id, route_id, or domain")
                        pats = item.get("patterns") if item.get("patterns") is not None else item.get("globs")
                        if not isinstance(pats, list) or not pats or not all(isinstance(p, str) and p.strip() for p in pats):
                            errs.append(f"routing.path_triggers[{pid or idx}] requires non-empty patterns list of strings")
                        else:
                            for p_str in pats:
                                if p_str.startswith(("regex:", "re:")):
                                    raw_re = p_str.split(":", 1)[1]
                                    try:
                                        re.compile(raw_re)
                                    except re.error as exc:
                                        errs.append(f"routing.path_triggers[{pid or idx}] invalid regex {p_str!r}: {exc}")
                        ops = item.get("operations")
                        if ops is not None:
                            if not isinstance(ops, list) or not all(str(o).strip().lower() in VALID_PATH_OPS for o in ops):
                                errs.append(f"routing.path_triggers[{pid or idx}].operations must be subset of {VALID_PATH_OPS}")

    dg = data.get("diy_guard")
    if dg is not None:
        if not isinstance(dg, dict):
            errs.append("diy_guard must be a mapping")
        else:
            dmode = str(dg.get("mode") or "deny").strip().lower()
            if dmode not in VALID_DIY_MODES:
                errs.append(f"diy_guard.mode invalid: {dmode!r} (allowed: {VALID_DIY_MODES})")
            for list_key in ("target_globs", "extensions", "allow_ephemeral_globs", "allow_paths"):
                lv = dg.get(list_key)
                if lv is not None and (not isinstance(lv, list) or not all(isinstance(x, str) and x.strip() for x in lv)):
                    errs.append(f"diy_guard.{list_key} must be a list of non-empty strings")
            if "top_k" in dg:
                try:
                    if int(dg["top_k"]) < 1:
                        errs.append("diy_guard.top_k must be >= 1")
                except (TypeError, ValueError):
                    errs.append("diy_guard.top_k must be an integer")

    return errs


def load_config(
    repo: str | Path | None = None,
    *,
    state_dir_override: str | Path | None = None,
    allow_missing: bool = False,
) -> GovernorConfig:
    """Load and validate `.agent-governor/governor.yaml` for a repository."""
    repo_root = resolve_repo_root(repo)
    mpath = repo_root / MANIFEST_REL
    if not mpath.is_file():
        if not allow_missing:
            raise FileNotFoundError(f"Missing governor manifest: {mpath} (run `agov init --repo .`)")
        raw: dict[str, Any] = {
            "schema_version": 1,
            "project": {"id": repo_root.name, "name": repo_root.name},
        }
    else:
        st = mpath.stat()
        m_sig = f"{st.st_mtime_ns}:{st.st_size}"
        proj_wt_root = resolve_main_repo_root(repo_root)
        dot_git_dir = proj_wt_root / ".git"
        fast_cache = (
            (dot_git_dir / "agov-manifest-cache.json")
            if dot_git_dir.is_dir()
            else (proj_wt_root / ".agent-governor" / "state" / ".manifest-cache.json")
        )
        cached_raw: dict[str, Any] | None = None
        if fast_cache.is_file():
            try:
                c_obj = json.loads(fast_cache.read_text(encoding="utf-8"))
                if (
                    isinstance(c_obj, dict)
                    and c_obj.get("manifest_path") == to_posix(mpath)
                    and c_obj.get("sig") == m_sig
                    and isinstance(c_obj.get("raw"), dict)
                ):
                    cached_raw = c_obj["raw"]
            except (OSError, json.JSONDecodeError):
                cached_raw = None
        if cached_raw is not None:
            raw = cached_raw
        else:
            parsed = yaml.safe_load(mpath.read_text(encoding="utf-8-sig"))
            if not isinstance(parsed, dict):
                raise ValueError(f"Invalid YAML mapping in {mpath}")
            errs = validate_manifest_dict(parsed)
            if errs:
                raise ValueError(f"Invalid {mpath}: " + "; ".join(errs))
            raw = parsed
            try:
                if fast_cache.parent.is_dir():
                    tmp_fc = fast_cache.with_suffix(".json.tmp")
                    tmp_fc.write_text(
                        json.dumps({"manifest_path": to_posix(mpath), "sig": m_sig, "raw": raw}, ensure_ascii=False),
                        encoding="utf-8",
                    )
                    os.replace(tmp_fc, fast_cache)
            except OSError:
                pass

    proj = raw.get("project") if isinstance(raw.get("project"), dict) else {}
    tel = raw.get("telemetry") if isinstance(raw.get("telemetry"), dict) else {}
    share_wt = bool(proj.get("share_state_across_worktrees", True))
    state_rel = str(proj.get("state_dir") or ".agent-governor/state").strip()
    env_state = (os.environ.get("AGOV_STATE_DIR") or "").strip()
    eff_override = Path(state_dir_override).expanduser().resolve() if state_dir_override else (Path(env_state).expanduser().resolve() if env_state else None)

    state_dir = _resolve_state_path(
        repo_root,
        state_rel,
        share_across_worktrees=share_wt,
        state_dir_override=eff_override,
        default_state_rel=state_rel,
    )
    receipt_db_raw = str(proj.get("receipt_db") or f"{state_rel}/governor.db").strip()
    cache_dir_raw = str(proj.get("cache_dir") or f"{state_rel}/governor").strip()
    usage_raw = str(tel.get("usage_log") or f"{cache_dir_raw}/capability-usage.jsonl").strip()
    misses_raw = str(tel.get("misses_log") or f"{cache_dir_raw}/capability-misses.jsonl").strip()

    return GovernorConfig(
        repo_root=repo_root, manifest_path=mpath,
        project_id=str(proj.get("id") or repo_root.name).strip(),
        project_name=str(proj.get("name") or proj.get("id") or repo_root.name).strip(),
        state_dir=state_dir,
        receipt_db=_resolve_state_path(repo_root, receipt_db_raw, share_across_worktrees=share_wt, state_dir_override=eff_override, default_state_rel=state_rel),
        cache_dir=_resolve_state_path(repo_root, cache_dir_raw, share_across_worktrees=share_wt, state_dir_override=eff_override, default_state_rel=state_rel),
        usage_log=_resolve_state_path(repo_root, usage_raw, share_across_worktrees=share_wt, state_dir_override=eff_override, default_state_rel=state_rel),
        misses_log=_resolve_state_path(repo_root, misses_raw, share_across_worktrees=share_wt, state_dir_override=eff_override, default_state_rel=state_rel),
        raw=raw,
    )


def scaffold_governor_yaml(project_id: str, project_name: str = "") -> str:
    """Return a clean minimal `.agent-governor/governor.yaml` starter template."""
    pid = re.sub(r"[^a-zA-Z0-9._-]+", "-", (project_id or "my-project").strip()).strip("-") or "my-project"
    pname = (project_name or pid).strip()
    return (
        f"schema_version: 1\nproject:\n  id: {pid}\n  name: {pname}\n"
        "  state_dir: .agent-governor/state\n  receipt_db: .agent-governor/state/governor.db\n"
        "  cache_dir: .agent-governor/state\n  share_state_across_worktrees: true\n\n"
        "sources:\n  skills:\n    project_dirs: [.agents/skills]\n    include_global: true\n    ignore_names: []\n"
        "  external_tools: []\n\ngates:\n  default_mode: warn_only\n  emergency_override_env: AGOV_EMERGENCY_OVERRIDE\n  rules: []\n\n"
        "routing:\n  max_session_start_bytes: 1200\n  max_turn_inject_bytes: 800\n  turn_intent_min_score: 2.5\n"
        "  dedup_window_turns: 8\n  domain_routes: []\n\nbypass_guards: []\n\n"
        "stop_checks:\n  enabled: true\n  max_continuations_per_turn: 1\n  rules: []\n\n"
        "telemetry:\n  zero_hit_stale_days: 60\n  ephemeral_promote_threshold: 3\n"
    )

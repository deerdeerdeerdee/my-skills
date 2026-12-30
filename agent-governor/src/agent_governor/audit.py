"""Anti-drift governance auditor, routing eval runner, and 4-host doctor."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shlex
import shutil
import sys
from typing import Any

from .compiler import compile_index, load_or_compile_index
from .config import (
    DEFAULT_EXPOSE_KINDS,
    GovernorConfig,
    VALID_ENFORCEMENTS,
    to_posix,
    validate_manifest_dict,
)
from .router import find_capabilities, route_turn_intent

_ABS_USER_PATH_RE = re.compile(r"(?:[A-Za-z]:\\Users\\|/Users/|/home/)[^\s\"']+")
_ADD_PARSER_RE = re.compile(r"""add_parser\(\s*['"]([a-zA-Z0-9_-]+)['"]""")
_CLI_SCRIPT_RE = re.compile(r"""(?:^|\s)((?:scripts/)?[A-Za-z0-9_./-]+\.(?:py|mjs|js))(?:\s+([a-z][a-z0-9_-]*))?""")


def _resolve_binary(name: str) -> str | None:
    if sys.platform == "win32":
        for cand in (f"{name}.cmd", f"{name}.exe", name):
            if found := shutil.which(cand):
                return found
        return None
    return shutil.which(name)


def _check_canonical_cmd_subcommand(repo_root: Path, script_rel: str, canonical_cmd: str) -> str | None:
    if not canonical_cmd:
        return None
    m = _CLI_SCRIPT_RE.search(canonical_cmd)
    if not m:
        return None
    cmd_script = to_posix(m.group(1)).lstrip("./")
    if cmd_script != script_rel and not cmd_script.endswith("/" + Path(script_rel).name):
        return f"canonical_cmd targets {cmd_script!r} instead of {script_rel!r}"
    subcmd = (m.group(2) or "").strip()
    if not subcmd or subcmd.startswith("-") or not script_rel.endswith(".py"):
        return None
    fp = repo_root / script_rel
    if not fp.is_file():
        return f"script missing on disk: {script_rel}"
    src = fp.read_text(encoding="utf-8-sig", errors="replace")
    parsers = set(_ADD_PARSER_RE.findall(src))
    if parsers and subcmd not in parsers:
        return f"canonical_cmd subcommand {subcmd!r} not found in add_parser() choices of {script_rel}"
    if "--json" in canonical_cmd and ('"--json"' not in src and "'--json'" not in src):
        return f"canonical_cmd specifies `--json`, but {script_rel} does not define a `--json` CLI flag"
    return None


def run_routing_eval(
    cfg: GovernorConfig,
    index: dict[str, Any],
    eval_path: Path,
) -> dict[str, Any]:
    """Run deterministic offline routing evals (JSONL cases)."""
    cases: list[dict[str, Any]] = []
    for ln in eval_path.read_text(encoding="utf-8-sig").splitlines():
        s = ln.strip()
        if s and not s.startswith("#"):
            cases.append(json.loads(s))

    passed = 0
    failed_cases: list[dict[str, Any]] = []
    positive_total = 0
    positive_hits = 0
    negative_total = 0
    negative_fp = 0

    for c in cases:
        cid = str(c.get("id") or "case")
        query = str(c.get("query") or "")
        expect_match = bool(c.get("expect_match", True))
        expect_any = [str(x) for x in (c.get("expect_any") or [])]

        if expect_match:
            positive_total += 1
            eval_mode = str(c.get("eval_mode") or "turn_intent").strip().lower()
            rres = route_turn_intent(cfg, index, query)
            item_ids = set(rres.get("item_ids") or [])
            short_from_items = {x.split(":", 1)[1] for x in item_ids if ":" in x}
            found_ids = set(rres.get("route_ids") or []) | item_ids | short_from_items
            if eval_mode == "find":
                fres = find_capabilities(index, query, cfg=cfg, top_k=int(c.get("top_k") or 5), min_score=1.0)
                found_ids |= {m["id"] for m in fres.get("matches") or []} | {m["short_id"] for m in fres.get("matches") or []}
                ok = bool(fres.get("matches")) and (not expect_any or any(e in found_ids for e in expect_any))
            else:
                ok = bool(rres.get("matched")) and (not expect_any or any(e in found_ids for e in expect_any))
            if ok:
                passed += 1
                positive_hits += 1
            else:
                failed_cases.append({"id": cid, "query": query, "expect_any": expect_any, "got": sorted(found_ids)[:8]})
        else:
            negative_total += 1
            rres = route_turn_intent(cfg, index, query)
            ok = not bool(rres.get("matched"))
            if ok:
                passed += 1
            else:
                negative_fp += 1
                failed_cases.append({"id": cid, "query": query, "unexpected_match": rres.get("route_ids") or rres.get("item_ids")})

    hit_rate = round(positive_hits / positive_total, 4) if positive_total else 1.0
    fp_rate = round(negative_fp / negative_total, 4) if negative_total else 0.0
    return {
        "ok": len(failed_cases) == 0,
        "total": len(cases),
        "passed": passed,
        "failed": len(failed_cases),
        "positive_hit_rate": hit_rate,
        "negative_fp_rate": fp_rate,
        "failures": failed_cases[:15],
    }


def audit_repo(
    cfg: GovernorConfig,
    *,
    check_routing_eval: bool = True,
    include_global_skills: bool = False,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Audit governor.yaml, script governance fields, dangling refs, hook portability, and routing evals."""
    errors: list[str] = []
    warnings: list[str] = []

    errors.extend(validate_manifest_dict(cfg.raw))

    # 1. Script registry governance coverage
    sr_cfg = cfg.sources.get("script_registry") if isinstance(cfg.sources.get("script_registry"), dict) else {}
    sr_rel = str(sr_cfg.get("path") or "").strip()
    exposed_count = 0
    retired_scripts: set[str] = set()
    if sr_rel:
        reg_p = cfg.repo_root / sr_rel
        if not reg_p.is_file():
            errors.append(f"sources.script_registry.path missing: {sr_rel}")
        else:
            reg_data = json.loads(reg_p.read_text(encoding="utf-8-sig"))
            expose_kinds = set(sr_cfg.get("expose_kinds") or DEFAULT_EXPOSE_KINDS)
            req_fields = bool(sr_cfg.get("require_governance_fields_for_exposed", False))
            for entry in reg_data.get("scripts") or []:
                if not isinstance(entry, dict):
                    continue
                rel = to_posix(str(entry.get("path") or "").strip()).lstrip("./")
                lifecycle = str(entry.get("lifecycle") or entry.get("status") or "active").strip().lower()
                if lifecycle in {"retired", "deprecated", "archived"}:
                    if rel:
                        retired_scripts.add(rel)
                    continue
                kind_raw = str(entry.get("kind") or "cli_module").strip()
                explicit = entry.get("expose_to_agent")
                exposed = bool(explicit) if explicit is not None else (kind_raw in expose_kinds)
                if not exposed:
                    continue
                exposed_count += 1
                enf = str(entry.get("enforcement") or "").strip()
                cmd = str(entry.get("canonical_cmd") or "").strip()
                tags = entry.get("intent_tags") or []
                if enf and enf not in VALID_ENFORCEMENTS:
                    errors.append(f"{rel}: invalid enforcement={enf!r}")
                if req_fields:
                    if not enf:
                        errors.append(f"{rel}: missing governance field `enforcement`")
                    if not cmd:
                        errors.append(f"{rel}: missing governance field `canonical_cmd`")
                    if not tags:
                        errors.append(f"{rel}: missing governance field `intent_tags`")
                cmd_err = _check_canonical_cmd_subcommand(cfg.repo_root, rel, cmd)
                if cmd_err:
                    errors.append(f"{rel}: {cmd_err}")

    # 2. Check `.agents/hooks.json` portability (no machine-local user paths)
    agy_hooks = cfg.repo_root / ".agents" / "hooks.json"
    if agy_hooks.is_file():
        raw_text = agy_hooks.read_text(encoding="utf-8-sig", errors="replace")
        try:
            json.loads(raw_text)
        except json.JSONDecodeError as exc:
            errors.append(f".agents/hooks.json invalid JSON: {exc}")
        if _ABS_USER_PATH_RE.search(raw_text):
            errors.append(".agents/hooks.json contains machine-specific absolute user path")

    # 3. Compile index & validate domain_routes boost_ids against index
    index = compile_index(
        cfg,
        include_global_skills=include_global_skills,
        home_dir=home_dir,
        write_cache=False,
    )
    all_item_ids = {it["id"] for it in index.get("items") or []} | {it["short_id"] for it in index.get("items") or []}
    for rt in cfg.routing.get("domain_routes") or []:
        if not isinstance(rt, dict):
            continue
        rid = str(rt.get("id") or "")
        for bid in rt.get("boost_ids") or []:
            if str(bid) not in all_item_ids:
                warnings.append(f"routing.domain_routes[{rid}] boost_id not in active repo index: {bid}")

    # 3b. Dangling script references in gates.rules fix_hint_template & bypass_guards allow_paths
    for rule in cfg.gates.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        rid = str(rule.get("id") or "")
        templates = [str(rule.get("fix_hint_template") or "")] + [
            str(rq.get("fix_hint_template") or "") for rq in (rule.get("required_receipts") or []) if isinstance(rq, dict)
        ]
        for tpl in templates:
            m = _CLI_SCRIPT_RE.search(tpl)
            if m:
                srel = to_posix(m.group(1)).lstrip("./")
                if srel in retired_scripts or not (cfg.repo_root / srel).is_file():
                    errors.append(f"gates.rules[{rid}] fix_hint_template references missing/retired script: {srel}")

    for bg in cfg.bypass_guards:
        bid = str(bg.get("id") or "")
        for ap in bg.get("allow_paths") or []:
            ap_s = to_posix(str(ap or "")).lstrip("./")
            if "*" in ap_s or "?" in ap_s:
                continue
            if ap_s.endswith((".py", ".mjs", ".js")) and (ap_s in retired_scripts or not (cfg.repo_root / ap_s).is_file()):
                errors.append(f"bypass_guards[{bid}] allow_paths references missing/retired script: {ap_s}")

    # 4. Optional offline routing eval benchmark
    eval_report: dict[str, Any] | None = None
    eval_rel = str(cfg.evals.get("routing_cases") or "").strip()
    if check_routing_eval and eval_rel:
        ep = cfg.repo_root / eval_rel
        if not ep.is_file():
            errors.append(f"evals.routing_cases missing: {eval_rel}")
        else:
            eval_report = run_routing_eval(cfg, index, ep)
            min_hit = float(cfg.evals.get("min_hit_rate", 0.90))
            max_fp = float(cfg.evals.get("max_fp_rate", 0.05))
            if eval_report["positive_hit_rate"] < min_hit:
                errors.append(
                    f"routing eval hit rate {eval_report['positive_hit_rate']:.2%} < {min_hit:.0%} ({eval_report['failed']} failed)"
                )
            if eval_report["negative_fp_rate"] > max_fp:
                errors.append(
                    f"routing eval false-positive rate {eval_report['negative_fp_rate']:.2%} > {max_fp:.0%}"
                )

    return {
        "ok": len(errors) == 0, "project_id": cfg.project_id, "exposed_scripts": exposed_count,
        "index_counts": index.get("counts", {}), "errors": errors, "warnings": warnings, "routing_eval": eval_report,
    }


def doctor_repo(
    cfg: GovernorConfig,
    *,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Check 4-host CLIs, hook sync status, skills parity, external tools, and receipt DB."""
    agents = {ag: bool(_resolve_binary(ag)) for ag in ("agy", "claude", "codex", "dsh")}
    agov_bin = _resolve_binary("agov") or _resolve_binary("agent-governor")
    agy_hooks_ok = (cfg.repo_root / ".agents" / "hooks.json").is_file()
    claude_hooks_ok = (cfg.repo_root / ".claude" / "settings.json").is_file()

    # Skills parity check (.agents/skills vs .claude/skills)
    ag_sk_dir = cfg.repo_root / ".agents" / "skills"
    cl_sk_dir = cfg.repo_root / ".claude" / "skills"
    ag_skills = sorted(p.name for p in ag_sk_dir.iterdir() if p.is_dir() and (p / "SKILL.md").is_file()) if ag_sk_dir.is_dir() else []
    cl_skills = sorted(p.name for p in cl_sk_dir.iterdir() if p.is_dir() and (p / "SKILL.md").is_file()) if cl_sk_dir.is_dir() else []
    missing_claude_skills = sorted(set(ag_skills) - set(cl_skills))

    ext_status: dict[str, bool] = {}
    for ext in cfg.sources.get("external_tools") or []:
        if isinstance(ext, dict) and ext.get("id"):
            b = str(ext.get("binary") or "").strip()
            ext_status[str(ext["id"])] = bool(_resolve_binary(b)) if b else True

    index = load_or_compile_index(cfg, home_dir=home_dir)
    issues: list[str] = []
    if not agov_bin:
        issues.append("`agov` binary not found on PATH (install via `uv tool install`)")
    if not agy_hooks_ok:
        issues.append("Missing `.agents/hooks.json` (run `agov sync --repo .`)")
    if not claude_hooks_ok:
        issues.append("Missing `.claude/settings.json` (run `agov sync --repo .`)")
    if missing_claude_skills:
        issues.append(f".claude/skills missing project skill mirrors: {missing_claude_skills}")

    return {
        "ok": len(issues) == 0, "project_id": cfg.project_id, "repo_root": to_posix(cfg.repo_root),
        "agov_binary": agov_bin or "", "agents_cli": agents, "hooks": {"agy": agy_hooks_ok, "claude": claude_hooks_ok},
        "skills_parity": {"project_count": len(ag_skills), "missing_in_claude": missing_claude_skills},
        "external_tools": ext_status, "index_counts": index.get("counts", {}),
        "receipt_db_exists": cfg.receipt_db.is_file(), "issues": issues,
    }

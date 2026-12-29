#!/usr/bin/env python3
"""Zero-dependency cross-host global skill synchronizer and lossless cold-archive manager.

Keeps ~/.gemini/config/skills, ~/.agents/skills, and ~/.claude/skills 100% aligned
with a high-signal active allowlist, while archiving unused/overlapping skills
losslessly under ~/.agent-skills-archive/ for 1-command per-project or global restore.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

DEFAULT_ACTIVE_SKILLS: list[str] = [
    "agent-governor",
    "agent-hands",
    "agent-web-gateway",
    "agent-contact-gateway",
    "multi-agent-scheduler",
    "video-knowledge-ingest",
    "knowledge-kit-bootstrap",
    "skill-creator",
    "deep-research",
    "soho-opportunity-discovery",
    "layered-documentation-governance",
    "docker-expert",
    "agent-browser",
    "cua-driver",
    "impeccable",
    "modern-web-guidance",
    "ui-ux-pro-max",
]

IGNORE_NAMES = frozenset({"__pycache__", ".venv", ".pytest_cache", ".skill-evals", ".git"})


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def global_skill_roots(home_dir: Path | None = None) -> dict[str, Path]:
    home = Path(home_dir).resolve() if home_dir else Path.home()
    return {
        "gemini": home / ".gemini" / "config" / "skills",
        "agents": home / ".agents" / "skills",
        "claude": home / ".claude" / "skills",
    }


def default_archive_dir(home_dir: Path | None = None) -> Path:
    home = Path(home_dir).resolve() if home_dir else Path.home()
    return home / ".agent-skills-archive"


def default_policy_path(home_dir: Path | None = None) -> Path:
    home = Path(home_dir).resolve() if home_dir else Path.home()
    return home / ".agent-hands" / "global-skills-policy.json"


def _remove_path(target: Path) -> None:
    """Safely remove a directory, file, symlink, or Windows NTFS junction without following it."""
    if not target.exists() and not target.is_symlink():
        return
    is_junc = hasattr(os.path, "isjunction") and os.path.isjunction(target)
    if target.is_symlink() or is_junc:
        try:
            target.unlink()
        except OSError:
            os.rmdir(target)
    elif target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()


def _copy_skill_tree(src: Path, dst: Path) -> None:
    _remove_path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        src,
        dst,
        symlinks=False,
        ignore=lambda _d, names: [
            n for n in names if n in IGNORE_NAMES or n.endswith(".pyc")
        ],
    )


def _dir_digest(skill_dir: Path) -> str:
    if not skill_dir.is_dir():
        return ""
    h = hashlib.sha256()
    for p in sorted(skill_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(skill_dir)
        if any(part in IGNORE_NAMES for part in rel.parts) or p.suffix == ".pyc":
            continue
        h.update(rel.as_posix().encode("utf-8"))
        h.update(b"\x00")
        h.update(p.read_bytes())
        h.update(b"\x00")
    return h.hexdigest()


def _newest_mtime(skill_dir: Path) -> float:
    best = 0.0
    if not skill_dir.is_dir():
        return best
    for p in skill_dir.rglob("*"):
        if p.is_file():
            rel = p.relative_to(skill_dir)
            if any(part in IGNORE_NAMES for part in rel.parts) or p.suffix == ".pyc":
                continue
            mt = p.stat().st_mtime
            if mt > best:
                best = mt
    return best


def _list_skills_in_dir(root: Path) -> dict[str, Path]:
    if not root.is_dir():
        return {}
    return {
        p.name: p
        for p in sorted(root.iterdir())
        if p.is_dir() and (p / "SKILL.md").is_file()
    }


def load_policy(policy_path: Path) -> dict[str, Any]:
    if policy_path.is_file():
        data = json.loads(policy_path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict) and isinstance(data.get("active"), list):
            return {
                "schema_version": int(data.get("schema_version") or 1),
                "active": sorted({str(x).strip() for x in data["active"] if str(x).strip()}),
                "archive_note": str(data.get("archive_note") or "Non-active skills are archived losslessly."),
            }
    return {
        "schema_version": 1,
        "active": sorted(DEFAULT_ACTIVE_SKILLS),
        "archive_note": "Non-active skills are archived losslessly under ~/.agent-skills-archive/.",
    }


def save_policy(policy_path: Path, policy: dict[str, Any]) -> Path:
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = policy_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(policy, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(policy_path)
    return policy_path


def _resolve_best_source(
    name: str,
    roots: dict[str, Path],
    archive_dir: Path,
    source_repo: Path | None = None,
) -> Path | None:
    if source_repo is not None:
        cand = source_repo / name
        if cand.is_dir() and (cand / "SKILL.md").is_file():
            return cand
    cands: list[Path] = []
    for d in roots.values():
        p = d / name
        if p.is_dir() and (p / "SKILL.md").is_file():
            cands.append(p)
    arch = archive_dir / name
    if arch.is_dir() and (arch / "SKILL.md").is_file():
        cands.append(arch)
    if not cands:
        return None
    return max(cands, key=_newest_mtime)


def inspect_status(
    *,
    home_dir: Path | None = None,
    policy_path: Path | None = None,
    archive_dir: Path | None = None,
    source_repo: Path | None = None,
) -> dict[str, Any]:
    roots = global_skill_roots(home_dir)
    arch = Path(archive_dir).resolve() if archive_dir else default_archive_dir(home_dir)
    ppath = Path(policy_path).resolve() if policy_path else default_policy_path(home_dir)
    pol = load_policy(ppath)
    active_set = set(pol["active"])

    by_root = {k: _list_skills_in_dir(d) for k, d in roots.items()}
    archived = _list_skills_in_dir(arch)
    all_present = sorted({nm for m in by_root.values() for nm in m})

    missing_active: dict[str, list[str]] = {}
    drifted_active: list[str] = []
    unexpected_global: list[str] = []

    for nm in sorted(active_set):
        present_roots = [k for k, m in by_root.items() if nm in m]
        absent_roots = [k for k in roots if k not in present_roots]
        if absent_roots:
            missing_active[nm] = absent_roots
        digests = {_dir_digest(by_root[k][nm]) for k in present_roots}
        if source_repo is not None:
            sc = source_repo / nm
            if sc.is_dir() and (sc / "SKILL.md").is_file():
                digests.add(_dir_digest(sc))
        if len(digests) > 1:
            drifted_active.append(nm)

    for nm in all_present:
        if nm not in active_set:
            unexpected_global.append(nm)

    in_sync = (not missing_active) and (not drifted_active) and (not unexpected_global)
    return {
        "ok": True,
        "in_sync": in_sync,
        "policy_path": str(ppath),
        "policy_exists": ppath.is_file(),
        "archive_dir": str(arch),
        "active_expected_count": len(active_set),
        "counts_by_root": {k: len(m) for k, m in by_root.items()},
        "archived_count": len(archived),
        "missing_active": missing_active,
        "drifted_active": sorted(drifted_active),
        "unexpected_global": sorted(unexpected_global),
        "archived_skills": sorted(archived),
    }


def apply_policy(
    *,
    home_dir: Path | None = None,
    policy_path: Path | None = None,
    archive_dir: Path | None = None,
    source_repo: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    roots = global_skill_roots(home_dir)
    arch = Path(archive_dir).resolve() if archive_dir else default_archive_dir(home_dir)
    ppath = Path(policy_path).resolve() if policy_path else default_policy_path(home_dir)
    pol = load_policy(ppath)
    active_set = set(pol["active"])

    by_root = {k: _list_skills_in_dir(d) for k, d in roots.items()}
    all_present = sorted({nm for m in by_root.values() for nm in m})

    archived_now: list[str] = []
    synced_active: list[str] = []
    missing_sources: list[str] = []

    # 1. Losslessly archive every non-active global skill before removing from global roots
    for nm in all_present:
        if nm in active_set:
            continue
        best = _resolve_best_source(nm, roots, arch, source_repo=None)
        if best is not None and not dry_run:
            arch_dst = arch / nm
            if not arch_dst.is_dir() or _dir_digest(best) != _dir_digest(arch_dst):
                _copy_skill_tree(best, arch_dst)
            for d in roots.values():
                target = d / nm
                if target.exists() or target.is_symlink():
                    _remove_path(target)
        archived_now.append(nm)

    # 2. Mirror every active skill identically across all 3 global roots
    for nm in sorted(active_set):
        best = _resolve_best_source(nm, roots, arch, source_repo=source_repo)
        if best is None:
            missing_sources.append(nm)
            continue
        best_digest = _dir_digest(best)
        needs_sync = False
        for k, d in roots.items():
            dst = d / nm
            if not dst.is_dir() or _dir_digest(dst) != best_digest:
                needs_sync = True
                if not dry_run:
                    _copy_skill_tree(best, dst)
        if needs_sync:
            synced_active.append(nm)

    if not dry_run and not ppath.is_file():
        save_policy(ppath, pol)

    return {
        "ok": len(missing_sources) == 0,
        "dry_run": dry_run,
        "archived_skills": archived_now,
        "synced_active_skills": synced_active,
        "missing_sources": missing_sources,
        "status_after": inspect_status(
            home_dir=home_dir,
            policy_path=ppath,
            archive_dir=arch,
            source_repo=source_repo,
        )
        if not dry_run
        else None,
    }


def restore_skill(
    name: str,
    *,
    to_project: Path | None = None,
    to_global: bool = False,
    home_dir: Path | None = None,
    policy_path: Path | None = None,
    archive_dir: Path | None = None,
) -> dict[str, Any]:
    clean = (name or "").strip()
    if not clean:
        return {"ok": False, "error": "Skill name is required."}
    if not to_project and not to_global:
        return {"ok": False, "error": "Specify either --to-project <dir> or --global."}
    roots = global_skill_roots(home_dir)
    arch = Path(archive_dir).resolve() if archive_dir else default_archive_dir(home_dir)
    ppath = Path(policy_path).resolve() if policy_path else default_policy_path(home_dir)
    src = _resolve_best_source(clean, roots, arch, source_repo=None)
    if src is None:
        return {"ok": False, "error": f"Skill '{clean}' not found in archive ({arch}) or global roots."}

    written: list[str] = []
    if to_project is not None:
        proj = Path(to_project).resolve()
        dst_ag = proj / ".agents" / "skills" / clean
        _copy_skill_tree(src, dst_ag)
        written.append(str(dst_ag))
        if (proj / ".claude" / "skills").is_dir():
            dst_cl = proj / ".claude" / "skills" / clean
            _copy_skill_tree(src, dst_cl)
            written.append(str(dst_cl))
        return {"ok": True, "mode": "project", "skill": clean, "written": written}

    for d in roots.values():
        dst = d / clean
        _copy_skill_tree(src, dst)
        written.append(str(dst))
    pol = load_policy(ppath)
    if clean not in pol["active"]:
        pol["active"] = sorted(set(pol["active"]) | {clean})
    save_policy(ppath, pol)
    return {"ok": True, "mode": "global", "skill": clean, "written": written, "policy_path": str(ppath)}


def archive_one_skill(
    name: str,
    *,
    home_dir: Path | None = None,
    policy_path: Path | None = None,
    archive_dir: Path | None = None,
) -> dict[str, Any]:
    clean = (name or "").strip()
    if not clean:
        return {"ok": False, "error": "Skill name is required."}
    roots = global_skill_roots(home_dir)
    arch = Path(archive_dir).resolve() if archive_dir else default_archive_dir(home_dir)
    ppath = Path(policy_path).resolve() if policy_path else default_policy_path(home_dir)
    src = _resolve_best_source(clean, roots, arch, source_repo=None)
    if src is None:
        return {"ok": False, "error": f"Skill '{clean}' not found in any global root or archive."}
    arch_dst = arch / clean
    if not arch_dst.is_dir() or _dir_digest(src) != _dir_digest(arch_dst):
        _copy_skill_tree(src, arch_dst)
    removed: list[str] = []
    for d in roots.values():
        target = d / clean
        if target.exists() or target.is_symlink():
            _remove_path(target)
            removed.append(str(target))
    pol = load_policy(ppath)
    pol["active"] = sorted(x for x in pol["active"] if x != clean)
    save_policy(ppath, pol)
    return {"ok": True, "skill": clean, "archived_to": str(arch_dst), "removed_from": removed}


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(description="Manage & sync global AI agent skills losslessly across 3 host roots.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--home", default="", help="Override home directory (for testing)")
    common.add_argument("--policy-path", default="", help="Override global-skills-policy.json path")
    common.add_argument("--archive-dir", default="", help="Override ~/.agent-skills-archive directory")
    common.add_argument("--source-repo", default="", help="Optional my-skills repo root to pull freshest copies from")
    common.add_argument("--json", action="store_true", help="Emit JSON output")

    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", parents=[common], help="Write default active policy to ~/.agent-hands/global-skills-policy.json")
    sub.add_parser("status", parents=[common], help="Inspect drift, missing active skills, and archived count")
    p_app = sub.add_parser("apply", parents=[common], help="Archive non-active skills losslessly and sync active skills across 3 roots")
    p_app.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files")
    p_res = sub.add_parser("restore", parents=[common], help="Restore a skill from archive to a project or back to global roots")
    p_res.add_argument("name", help="Skill directory name")
    p_res.add_argument("--to-project", default="", help="Restore into <project>/.agents/skills/<name> (recommended)")
    p_res.add_argument("--global", dest="to_global", action="store_true", help="Restore into all 3 global roots and allowlist")
    p_arc = sub.add_parser("archive", parents=[common], help="Move one global skill into lossless archive")
    p_arc.add_argument("name", help="Skill directory name")

    args = parser.parse_args(argv)
    home = Path(args.home) if args.home else None
    ppath = Path(args.policy_path) if args.policy_path else None
    adir = Path(args.archive_dir) if args.archive_dir else None
    srepo = Path(args.source_repo).resolve() if args.source_repo else None

    if args.cmd == "init":
        target = ppath or default_policy_path(home)
        pol = load_policy(target)
        saved = save_policy(target, pol)
        res = {"ok": True, "policy_path": str(saved), "active_count": len(pol["active"]), "active": pol["active"]}
    elif args.cmd == "status":
        res = inspect_status(home_dir=home, policy_path=ppath, archive_dir=adir, source_repo=srepo)
    elif args.cmd == "apply":
        res = apply_policy(home_dir=home, policy_path=ppath, archive_dir=adir, source_repo=srepo, dry_run=args.dry_run)
    elif args.cmd == "restore":
        res = restore_skill(
            args.name,
            to_project=Path(args.to_project) if args.to_project else None,
            to_global=bool(args.to_global),
            home_dir=home,
            policy_path=ppath,
            archive_dir=adir,
        )
    else:
        res = archive_one_skill(args.name, home_dir=home, policy_path=ppath, archive_dir=adir)

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

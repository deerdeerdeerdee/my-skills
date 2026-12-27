"""Cross-agent capability alignment check (`doctor`) and `.agents/skills` -> `.claude/skills` sync."""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .adapters import AgentAdapter, build_adapters
from .schema import (
    SUPPORTED_AGENTS,
    load_machine_config,
    load_repo_config,
    resolve_model_alias,
)


def sync_project_skills(
    repo_root: str | Path,
    *,
    dry_run: bool = False,
    target_dirs: tuple[str, ...] = (".claude/skills",),
) -> dict[str, Any]:
    """Mirror `<repo>/.agents/skills/<name>` into any secondary adapter-declared skill roots."""
    root = Path(repo_root).expanduser().resolve()
    src_root = root / ".agents" / "skills"
    if not src_root.is_dir():
        return {"ok": True, "source_exists": False, "synced": [], "drifted": []}

    src_skills = sorted(p.name for p in src_root.iterdir() if p.is_dir() and (p / "SKILL.md").is_file())
    drifted_set: set[str] = set()
    synced_set: set[str] = set()

    for rel_target in target_dirs:
        dst_root = (root / rel_target).resolve()
        if dst_root == src_root.resolve():
            continue
        for name in src_skills:
            s_dir = src_root / name
            d_dir = dst_root / name
            if _dirs_differ(s_dir, d_dir):
                drifted_set.add(name)
                if not dry_run:
                    if d_dir.exists():
                        shutil.rmtree(d_dir)
                    dst_root.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(s_dir, d_dir)
                    synced_set.add(name)
    return {
        "ok": True,
        "source_exists": True,
        "skills_count": len(src_skills),
        "drifted": sorted(drifted_set),
        "synced": sorted(synced_set),
        "dry_run": dry_run,
    }


def _dirs_differ(src: Path, dst: Path) -> bool:
    if not dst.is_dir():
        return True
    src_files = {p.relative_to(src).as_posix(): p for p in src.rglob("*") if p.is_file()}
    dst_files = {p.relative_to(dst).as_posix(): p for p in dst.rglob("*") if p.is_file()}
    if set(src_files.keys()) != set(dst_files.keys()):
        return True
    for rel, sp in src_files.items():
        if sp.read_bytes() != dst_files[rel].read_bytes():
            return True
    return False


def run_doctor(
    *,
    home_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
    sync_skills: bool = False,
    adapters: dict[str, AgentAdapter] | None = None,
    user_home: Path | None = None,
) -> dict[str, Any]:
    """Audit 4-agent binaries, live model catalogs, repo tier references, MCP matrix, and skill parity."""
    m_cfg = load_machine_config(home_dir).data
    adapter_map = adapters or build_adapters(m_cfg, user_home=user_home)
    agents_cfg = m_cfg.get("agents") or {}

    agents_report: dict[str, Any] = {}
    models_by_agent: dict[str, set[str]] = {}
    mcps_by_agent: dict[str, set[str]] = {}
    warnings: list[str] = []
    errors: list[str] = []

    for name in SUPPORTED_AGENTS:
        acfg = agents_cfg.get(name) or {}
        override = str(acfg.get("binary") or "").strip()
        adapter = adapter_map[name]
        probe = adapter.probe(override)
        models = adapter.list_models(override) if probe.get("available") else []
        mcps = adapter.list_mcps(override)
        models_by_agent[name] = {m.id for m in models}
        mcps_by_agent[name] = set(mcps)
        agents_report[name] = {
            "enabled": acfg.get("enabled", True) is not False,
            "available": bool(probe.get("available")),
            "binary": probe.get("binary", ""),
            "max_concurrency": int(acfg.get("max_concurrency") or 4),
            "models_count": len(models),
            "mcps": mcps,
        }
        if acfg.get("enabled", True) is not False and not probe.get("available"):
            warnings.append(f"Agent '{name}' is enabled in config.yaml but binary was not found.")

    repo_report: dict[str, Any] = {}
    if repo_root is not None:
        root = Path(repo_root).expanduser().resolve()
        r_cfg = load_repo_config(root).data

        # 1. Verify every enabled tier step references a valid available model on that agent
        invalid_models: list[dict[str, str]] = []
        for tid, tcfg in (r_cfg.get("tiers") or {}).items():
            for st in tcfg.get("steps") or []:
                if st.get("enabled", True) is False:
                    continue
                ag = str(st["agent"]).strip().lower()
                raw_mod = str(st["model"]).strip()
                resolved = resolve_model_alias(m_cfg, raw_mod)
                known = models_by_agent.get(ag) or set()
                if known and resolved not in known:
                    invalid_models.append({"tier": tid, "agent": ag, "model": resolved})
                    warnings.append(f"Tier '{tid}' references '{ag}:{resolved}', not found in live model list.")

        # 2. Check required_mcps across agents used by each task's tier
        mcp_gaps: list[dict[str, Any]] = []
        tiers = r_cfg.get("tiers") or {}
        for task in r_cfg.get("tasks") or []:
            req_mcps = [str(m).strip() for m in (task.get("required_mcps") or []) if str(m).strip()]
            if not req_mcps:
                continue
            tname = str(task.get("tier") or "")
            used_agents = sorted({str(s["agent"]) for s in ((tiers.get(tname) or {}).get("steps") or []) if s.get("enabled", True) is not False})
            for ag in used_agents:
                missing = [m for m in req_mcps if m not in (mcps_by_agent.get(ag) or set())]
                if missing:
                    mcp_gaps.append({"task_id": task["id"], "agent": ag, "missing_mcps": missing})
                    warnings.append(f"Task '{task['id']}' requires MCP {missing}, missing on agent '{ag}'.")

        # 3. Check or sync skills dynamically across adapter-declared secondary skills_dir roots
        sec_dirs = tuple(sorted({
            (adapter_map[ag].capabilities().skills_dir if hasattr(adapter_map[ag], "capabilities") else ".agents/skills")
            for ag in SUPPORTED_AGENTS
        } - {".agents/skills"})) or (".claude/skills",)
        skill_parity = sync_project_skills(root, dry_run=not sync_skills, target_dirs=sec_dirs)
        if skill_parity.get("drifted") and not sync_skills:
            warnings.append(
                f"Project skills drifted between .agents/skills and .claude/skills: {skill_parity['drifted']} "
                "(run `agent-scheduler doctor --repo . --sync-skills`)."
            )

        repo_report = {
            "repo_root": str(root),
            "project_id": (r_cfg.get("project") or {}).get("id", ""),
            "tiers_count": len(tiers),
            "tasks_count": len(r_cfg.get("tasks") or []),
            "invalid_models": invalid_models,
            "mcp_gaps": mcp_gaps,
            "skill_parity": skill_parity,
        }

    from . import __version__

    return {
        "ok": len(errors) == 0,
        "scheduler_version": __version__,
        "loaded_from": str(Path(__file__).resolve().parent),
        "errors": errors,
        "warnings": warnings,
        "agents": agents_report,
        "repo": repo_report,
        "next_action": "All checks passed." if not warnings and not errors else "Review warnings[] and align models/MCPs/skills.",
    }

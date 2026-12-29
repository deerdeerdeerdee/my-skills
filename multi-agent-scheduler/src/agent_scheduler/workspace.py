"""Workspace isolation (repo / isolated / worktree) and per-run artifact directories."""
from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class RunWorkspace:
    mode: str                 # "repo" | "isolated" | "worktree"
    repo_root: Path
    cwd: Path
    run_dir: Path
    input_path: Path
    output_path: Path
    artifacts_dir: Path
    trace_path: Path
    worktree_branch: str = ""


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "cwd": str(repo_root),
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 30,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(["git", *args], **kwargs)


def prepare_workspace(
    *,
    repo_root: str | Path,
    run_id: str,
    mode: str = "repo",
    input_data: Any = None,
    explicit_output_path: str | Path | None = None,
    explicit_cwd: str | Path | None = None,
) -> RunWorkspace:
    root = Path(repo_root).expanduser().resolve()
    safe_run_id = re.sub(r"[^A-Za-z0-9._-]+", "_", run_id).strip("_") or "run"
    run_dir = root / ".agent-scheduler" / "runs" / safe_run_id
    artifacts_dir = run_dir / "artifacts"
    run_dir.mkdir(parents=True, exist_ok=True)
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    input_path = run_dir / "input.json"
    if input_data is not None:
        if isinstance(input_data, (dict, list)):
            input_path.write_text(json.dumps(input_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        else:
            input_path.write_text(str(input_data), encoding="utf-8")

    output_path = Path(explicit_output_path).expanduser().resolve() if explicit_output_path else (run_dir / "output.json")
    trace_path = run_dir / "trace.json"

    worktree_branch = ""
    if mode == "isolated":
        cwd = Path(explicit_cwd).expanduser().resolve() if explicit_cwd else (run_dir / "work")
        cwd.mkdir(parents=True, exist_ok=True)
    elif mode == "worktree":
        cwd = run_dir / "worktree"
        worktree_branch = f"sched/{run_id}"
        res = _git(root, "worktree", "add", "-b", worktree_branch, str(cwd), "HEAD")
        if res.returncode != 0:
            raise RuntimeError(f"Failed to create git worktree at {cwd}: {(res.stderr or res.stdout).strip()}")
    else:
        cwd = Path(explicit_cwd).expanduser().resolve() if explicit_cwd else root

    return RunWorkspace(
        mode=mode,
        repo_root=root,
        cwd=cwd,
        run_dir=run_dir,
        input_path=input_path,
        output_path=output_path,
        artifacts_dir=artifacts_dir,
        trace_path=trace_path,
        worktree_branch=worktree_branch,
    )


def prepare_shard_workspace(
    *,
    parent_ws: RunWorkspace,
    step_id: str,
    shard_id: str,
    mode: str = "repo",
    input_data: Any = None,
) -> RunWorkspace:
    """Create a child shard/baton directory strictly inside `<parent_ws.run_dir>/shards/<step>/<shard>/`."""
    if mode == "worktree":
        raise ValueError("Shard workspace cannot use mode='worktree'; use parent relay workspace='worktree' instead.")
    safe_step = re.sub(r"[^A-Za-z0-9._-]+", "_", step_id).strip("_") or "step"
    safe_shard = re.sub(r"[^A-Za-z0-9._-]+", "_", shard_id).strip("_") or "shard"
    shard_dir = parent_ws.run_dir / "shards" / safe_step / safe_shard
    artifacts_dir = shard_dir / "artifacts"
    shard_dir.mkdir(parents=True, exist_ok=True)
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    input_path = shard_dir / "input.json"
    if input_data is not None:
        if isinstance(input_data, (dict, list)):
            input_path.write_text(json.dumps(input_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        else:
            input_path.write_text(str(input_data), encoding="utf-8")

    if mode == "isolated":
        cwd = shard_dir / "work"
        cwd.mkdir(parents=True, exist_ok=True)
    else:
        cwd = parent_ws.cwd

    return RunWorkspace(
        mode=mode,
        repo_root=parent_ws.repo_root,
        cwd=cwd,
        run_dir=shard_dir,
        input_path=input_path,
        output_path=shard_dir / "output.json",
        artifacts_dir=artifacts_dir,
        trace_path=shard_dir / "trace.json",
        worktree_branch="",
    )


def finalize_workspace(ws: RunWorkspace, *, cleanup_worktree: bool = False) -> dict[str, Any]:
    """Capture diff patch for worktree runs and optionally clean up the worktree checkout."""
    meta: dict[str, Any] = {"mode": ws.mode, "cwd": str(ws.cwd)}
    if ws.mode == "worktree" and ws.cwd.is_dir():
        diff_res = _git(ws.cwd, "diff", "HEAD")
        if diff_res.returncode == 0 and diff_res.stdout.strip():
            patch_path = ws.artifacts_dir / "diff.patch"
            patch_path.write_text(diff_res.stdout, encoding="utf-8")
            meta["diff_patch"] = str(patch_path)
        meta["branch"] = ws.worktree_branch
        if cleanup_worktree:
            _git(ws.repo_root, "worktree", "remove", "--force", str(ws.cwd))
    return meta


def write_trace(ws: RunWorkspace, payload: dict[str, Any]) -> None:
    ws.trace_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def prune_run_dirs(repo_root: str | Path, *, retention_days: int = 14, now_utc: dt.datetime | None = None) -> int:
    runs_root = Path(repo_root).expanduser().resolve() / ".agent-scheduler" / "runs"
    if not runs_root.is_dir():
        return 0
    now_ts = (now_utc or dt.datetime.now(dt.timezone.utc)).timestamp()
    cutoff_ts = now_ts - max(1, retention_days) * 86400
    removed = 0
    for child in runs_root.iterdir():
        if not child.is_dir():
            continue
        try:
            if child.stat().st_mtime < cutoff_ts:
                wt = child / "worktree"
                if wt.is_dir():
                    _git(Path(repo_root).resolve(), "worktree", "remove", "--force", str(wt))
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    if removed > 0:
        _git(Path(repo_root).resolve(), "worktree", "prune")
    return removed

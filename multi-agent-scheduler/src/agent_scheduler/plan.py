"""Workflow execution plan persistence, dynamic shard recovery, input fingerprinting, and parent deadline narrowing (FC-7)."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
from typing import Any

PLAN_FILENAME = "workflow-plan.json"


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", errors="ignore")).hexdigest()


def sha256_file(path: Path | None) -> str:
    if path is None or not path.is_file():
        return ""
    h = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def sha256_json(obj: Any) -> str:
    try:
        raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    except Exception:
        raw = str(obj)
    return sha256_text(raw)


def parse_utc_iso(raw: str | None) -> dt.datetime | None:
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        if txt.endswith("Z"):
            return dt.datetime.fromisoformat(txt[:-1] + "+00:00").astimezone(dt.timezone.utc)
        parsed = dt.datetime.fromisoformat(txt)
        return parsed.astimezone(dt.timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def resolve_parent_deadline(
    explicit: dt.datetime | None = None,
    *,
    timeout_seconds: int = 0,
    now_utc: dt.datetime | None = None,
) -> dt.datetime | None:
    """Resolve monotonic parent_deadline_utc from explicit arg, SCHED_DEADLINE_UTC env, and timeout_seconds."""
    now = now_utc or dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    cands: list[dt.datetime] = []
    if explicit is not None:
        cands.append(explicit.astimezone(dt.timezone.utc) if explicit.tzinfo else explicit.replace(tzinfo=dt.timezone.utc))
    env_dl = parse_utc_iso(os.environ.get("SCHED_DEADLINE_UTC"))
    if env_dl is not None:
        cands.append(env_dl)
    if timeout_seconds > 0:
        cands.append(now + dt.timedelta(seconds=int(timeout_seconds) + 30))
    return min(cands) if cands else None


def remaining_budget_seconds(
    parent_deadline_utc: dt.datetime | None,
    *,
    now_utc: dt.datetime | None = None,
    reserve_margin_seconds: float = 30.0,
) -> float | None:
    """Compute remaining seconds before parent_deadline_utc minus cleanup margin."""
    if parent_deadline_utc is None:
        return None
    now = now_utc or dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    dl = parent_deadline_utc.astimezone(dt.timezone.utc) if parent_deadline_utc.tzinfo else parent_deadline_utc.replace(tzinfo=dt.timezone.utc)
    return (dl - now).total_seconds() - max(0.0, float(reserve_margin_seconds))


def compute_step_input_fingerprint(
    *,
    step: dict[str, Any],
    prompt_text: str = "",
    shards: list[dict[str, Any]] | None = None,
    upstream_hashes: dict[str, str] | None = None,
) -> str:
    """Deterministic fingerprint over step spec, prompt, shard manifest, and upstream adopted output hashes."""
    stable_spec = {
        k: v
        for k, v in step.items()
        if k not in ("timeout_seconds", "idle_timeout_seconds", "liveness", "watch_paths")
    }
    payload = {
        "step": stable_spec,
        "prompt_sha256": sha256_text(prompt_text),
        "shard_manifest_sha256": sha256_json(shards) if shards else "",
        "upstream_hashes": dict(sorted((upstream_hashes or {}).items())),
    }
    return sha256_json(payload)


def plan_path_for(run_dir: str | Path) -> Path:
    return Path(run_dir) / PLAN_FILENAME


def load_workflow_plan(run_dir: str | Path | None) -> dict[str, Any]:
    if not run_dir:
        return {}
    p = plan_path_for(run_dir)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_workflow_plan(run_dir: str | Path, plan: dict[str, Any]) -> Path:
    p = plan_path_for(run_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".json.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p

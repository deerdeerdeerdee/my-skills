"""Project-agnostic workspace manifest, provenance ledger, owner-led risk notes, and budget/retry circuit breakers."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class GuardrailError(RuntimeError):
    """Raised when a hard budget or retry circuit breaker trips."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_job_id(prefix: str = "job") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


class WorkspaceManifest:
    SUBDIRS = ("raw", "locked", "candidates", "deliverables")

    def __init__(self, workspace_dir: str | Path, *, profile: str = "generic") -> None:
        self.root = Path(workspace_dir).resolve()
        self.path = self.root / "manifest.json"
        self.default_profile = profile
        self.data = self._load()

    def _load(self) -> dict[str, Any]:
        if self.path.exists():
            return json.loads(self.path.read_text(encoding="utf-8"))
        return {
            "schema_version": 2,
            "workspace": self.root.name,
            "profile": self.default_profile,
            "created_at": utc_now_iso(),
            "locked_assets": {},
            "total_est_cost_usd": 0.0,
            "jobs": [],
        }

    def init_dirs(self) -> dict[str, Any]:
        self.root.mkdir(parents=True, exist_ok=True)
        for sub in self.SUBDIRS:
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        self.save()
        return {
            "workspace_dir": str(self.root),
            "profile": self.data.get("profile"),
            "manifest_path": str(self.path),
        }

    def save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        total = sum(float(j.get("est_cost_usd", 0.0)) for j in self.data.get("jobs", []))
        self.data["total_est_cost_usd"] = round(total, 4)
        self.data["updated_at"] = utc_now_iso()
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def spent_usd(self) -> float:
        return round(sum(float(j.get("est_cost_usd", 0.0)) for j in self.data.get("jobs", [])), 4)

    def shot_attempts(self, shot_id: str) -> int:
        return sum(1 for j in self.data.get("jobs", []) if j.get("shot_id") == shot_id)

    def check_guardrails(
        self,
        *,
        est_cost_usd: float,
        max_budget_usd: float | None,
        shot_id: str | None = None,
        max_retries: int = 3,
    ) -> None:
        spent = self.spent_usd()
        if max_budget_usd is not None and (spent + est_cost_usd) > max_budget_usd + 1e-9:
            raise GuardrailError(
                f"Budget circuit breaker tripped: spent=${spent:.2f} + est=${est_cost_usd:.2f} "
                f"> max_budget=${max_budget_usd:.2f}. Stop and confirm with user."
            )
        if shot_id:
            attempts = self.shot_attempts(shot_id)
            if attempts >= max_retries:
                raise GuardrailError(
                    f"Retry circuit breaker tripped for shot '{shot_id}': {attempts} attempts "
                    f"(limit={max_retries}). Show comparison sheets to user before continuing."
                )

    def record_job(self, job: dict[str, Any]) -> dict[str, Any]:
        entry = {
            "job_id": job.get("job_id") or new_job_id(),
            "created_at": utc_now_iso(),
            "status": "pending",
            "risk_notes": "",
            **job,
        }
        self.data.setdefault("jobs", []).append(entry)
        self.save()
        return entry

    def update_job(self, job_id: str, **fields: Any) -> dict[str, Any]:
        for job in reversed(self.data.get("jobs", [])):
            if job.get("job_id") == job_id or job.get("remote_task_id") == job_id:
                job.update(fields)
                job["updated_at"] = utc_now_iso()
                self.save()
                return job
        raise KeyError(f"Job not found in manifest: {job_id}")

    def lock_asset(self, role: str, path_str: str) -> None:
        self.data.setdefault("locked_assets", {})[role] = path_str
        self.save()

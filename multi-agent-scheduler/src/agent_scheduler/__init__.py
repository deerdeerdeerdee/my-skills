"""Thin public Python API for agent-scheduler (identical backend to the CLI)."""
from __future__ import annotations

from .budget import (
    budget_scope_context,
    get_active_budget_scope_id,
    get_engine_fingerprint,
    mint_budget_scope_id,
    normalize_model_family,
    resolve_cost_pool,
)
from .cron import run_tick
from .doctor import run_doctor, sync_project_skills
from .executor import exec_single_prompt, exec_tier, invoke_role_step
from .monitor import WorkUnitProgressVerifier
from .pipeline import run_task, run_workflow_spec

__version__ = "3.6.0"
from .schema import (
    ConfigConflictError,
    ConfigError,
    load_machine_config,
    load_repo_config,
    save_machine_config,
    save_repo_config,
)
from .store import SchedulerStore

__all__ = [
    "__version__",
    "ConfigConflictError",
    "ConfigError",
    "SchedulerStore",
    "WorkUnitProgressVerifier",
    "budget_scope_context",
    "exec_single_prompt",
    "exec_tier",
    "get_active_budget_scope_id",
    "get_engine_fingerprint",
    "invoke_role_step",
    "load_machine_config",
    "load_repo_config",
    "mint_budget_scope_id",
    "normalize_model_family",
    "resolve_cost_pool",
    "run_doctor",
    "run_task",
    "run_tick",
    "run_workflow_spec",
    "save_machine_config",
    "save_repo_config",
    "sync_project_skills",
]

"""Agent Governor: cross-repo, cross-host agent capability governance kernel."""
from __future__ import annotations

__version__ = "1.0.0"

from .audit import audit_repo, doctor_repo
from .compiler import compile_index, load_or_compile_index
from .config import GovernorConfig, load_config, resolve_repo_root, scaffold_governor_yaml
from .hooks import handle_hook, render_agy_hooks_json, render_claude_settings_hooks, sync_host_hooks
from .receipts import (
    compute_content_hash,
    gc_receipts,
    hash_directory_tree,
    hash_file,
    issue_receipt,
    list_receipts,
    verify_receipt,
)
from .router import check_tool_bypass, find_capabilities, route_task_prefetch, route_turn_intent
from .telemetry import build_telemetry_report, record_miss, record_usage

__all__ = [
    "__version__",
    "GovernorConfig",
    "audit_repo",
    "build_telemetry_report",
    "check_tool_bypass",
    "compile_index",
    "compute_content_hash",
    "doctor_repo",
    "find_capabilities",
    "gc_receipts",
    "handle_hook",
    "hash_directory_tree",
    "hash_file",
    "issue_receipt",
    "list_receipts",
    "load_config",
    "load_or_compile_index",
    "record_miss",
    "record_usage",
    "render_agy_hooks_json",
    "render_claude_settings_hooks",
    "resolve_repo_root",
    "route_task_prefetch",
    "route_turn_intent",
    "scaffold_governor_yaml",
    "sync_host_hooks",
    "verify_receipt",
]

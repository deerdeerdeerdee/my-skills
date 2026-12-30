"""Agent Governor: cross-repo, cross-host agent capability governance kernel."""
from __future__ import annotations

__version__ = "2.0.0"

from .audit import audit_repo, doctor_repo
from .compiler import compile_index, load_or_compile_index
from .config import GovernorConfig, load_config, resolve_repo_root, scaffold_governor_yaml
from .guards import check_diy_guard, check_tool_bypass
from .hooks import (
    handle_hook,
    mark_agov_find_called,
    render_agy_hooks_json,
    render_claude_settings_hooks,
    render_codex_hooks_json,
    sync_host_hooks,
)
from .host_adapters import inspect_dsh_profiles, resolve_dsh_plugin_dir, sync_dsh_plugin
from .reachability import analyze_static_reachability
from .receipts import (
    compute_content_hash,
    gc_receipts,
    hash_directory_tree,
    hash_file,
    issue_receipt,
    list_receipts,
    verify_receipt,
)
from .router import expand_concept_aliases, find_capabilities, route_path_trigger, route_task_prefetch, route_turn_intent
from .telemetry import build_telemetry_report, record_miss, record_usage

__all__ = [
    "__version__",
    "GovernorConfig",
    "analyze_static_reachability",
    "audit_repo",
    "build_telemetry_report",
    "check_diy_guard",
    "check_tool_bypass",
    "compile_index",
    "compute_content_hash",
    "doctor_repo",
    "expand_concept_aliases",
    "find_capabilities",
    "gc_receipts",
    "handle_hook",
    "hash_directory_tree",
    "hash_file",
    "inspect_dsh_profiles",
    "issue_receipt",
    "list_receipts",
    "load_config",
    "load_or_compile_index",
    "mark_agov_find_called",
    "record_miss",
    "record_usage",
    "render_agy_hooks_json",
    "render_claude_settings_hooks",
    "render_codex_hooks_json",
    "resolve_dsh_plugin_dir",
    "resolve_repo_root",
    "route_path_trigger",
    "route_task_prefetch",
    "route_turn_intent",
    "scaffold_governor_yaml",
    "sync_dsh_plugin",
    "sync_host_hooks",
    "verify_receipt",
]

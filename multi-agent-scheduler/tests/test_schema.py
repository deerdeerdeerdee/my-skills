"""Unit tests for strict YAML schema validation, atomic saves, and conflict detection."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_scheduler.schema import (
    ConfigConflictError,
    ConfigError,
    default_machine_config,
    default_repo_config,
    load_machine_config,
    load_repo_config,
    resolve_model_alias,
    save_machine_config,
    save_repo_config,
)


class SchemaTests(unittest.TestCase):
    def test_machine_config_roundtrip_and_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = default_machine_config()
            cfg["model_aliases"] = {"group/m1": "m1"}
            saved = save_machine_config(cfg, td)
            loaded = load_machine_config(td)
            self.assertEqual(resolve_model_alias(loaded.data, "group/m1"), "m1")
            self.assertEqual(resolve_model_alias(loaded.data, "other"), "other")

            with self.assertRaises(ConfigConflictError):
                save_machine_config(cfg, td, expected_mtime=saved.mtime - 10.0)

    def test_repo_config_strict_validation_no_silent_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rcfg = default_repo_config("demo-repo", "Demo", "Asia/Shanghai")
            rcfg["tiers"]["bulk"] = {
                "name": "Bulk",
                "steps": [{"agent": "dsh", "model": "m-fast", "effort": "high", "enabled": True}],
            }
            rcfg["tasks"].append(
                {
                    "id": "job-1",
                    "tier": "bulk",
                    "steps": [{"id": "s1", "kind": "agent", "prompt": "Say OK"}],
                }
            )
            save_repo_config(td, rcfg)
            loaded = load_repo_config(td)
            self.assertEqual(loaded.data["project"]["id"], "demo-repo")

            # Unknown tier reference must raise ConfigError (never silently fix)
            bad = default_repo_config("demo-repo")
            bad["tasks"].append({"id": "bad-job", "tier": "missing", "steps": [{"id": "s1", "kind": "shell", "cmd": "echo 1"}]})
            with self.assertRaises(ConfigError):
                save_repo_config(td, bad)

            # Unsupported agent must raise ConfigError
            bad2 = default_repo_config("demo-repo")
            bad2["tiers"]["default"]["steps"] = [{"agent": "unknown_agent", "model": "x"}]
            with self.assertRaises(ConfigError):
                save_repo_config(td, bad2)


if __name__ == "__main__":
    unittest.main()

"""Unit tests for `doctor` 4-agent model validation, MCP gap detection, and `.agents/skills` sync."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_scheduler.adapters.base import ModelOption, RunRequest, RunResult
from agent_scheduler.doctor import run_doctor
from agent_scheduler.schema import default_machine_config, default_repo_config, save_machine_config, save_repo_config


class _StubAdapter:
    def __init__(self, name: str, models: list[str], mcps: list[str]) -> None:
        self.name = name
        self._models = models
        self._mcps = mcps

    def resolve_binary(self, override: str = "") -> str:
        return f"/bin/{self.name}"

    def probe(self, binary_override: str = "") -> dict[str, object]:
        return {"agent": self.name, "available": True, "binary": f"/bin/{self.name}"}

    def list_models(self, binary_override: str = "") -> list[ModelOption]:
        return [ModelOption(id=m, label=m) for m in self._models]

    def list_mcps(self, binary_override: str = "") -> list[str]:
        return list(self._mcps)

    def run(self, req: RunRequest, binary_override: str = "") -> RunResult:
        return RunResult(True, "{}", "", 0, 0.1)


class DoctorTests(unittest.TestCase):
    def test_doctor_detects_model_and_mcp_gaps_and_syncs_skills(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, repo = Path(td) / "home", Path(td) / "repo"
            repo.mkdir()
            sk = repo / ".agents" / "skills" / "demo-ops"
            sk.mkdir(parents=True)
            (sk / "SKILL.md").write_text("# Demo Ops\n", encoding="utf-8")

            m = default_machine_config()
            save_machine_config(m, home)
            r = default_repo_config("demo")
            r["tiers"]["bulk"] = {
                "name": "Bulk",
                "steps": [
                    {"agent": "dsh", "model": "bad-model", "effort": "high", "enabled": True},
                    {"agent": "codex", "model": "good-sol", "effort": "medium", "enabled": True},
                ],
            }
            r["tasks"].append(
                {
                    "id": "t1",
                    "tier": "bulk",
                    "required_mcps": ["web-gateway"],
                    "steps": [{"id": "s1", "kind": "agent", "prompt": "hi"}],
                }
            )
            save_repo_config(repo, r)

            adapters = {
                "agy": _StubAdapter("agy", ["g4"], ["web-gateway"]),
                "claude": _StubAdapter("claude", ["c5"], ["web-gateway"]),
                "codex": _StubAdapter("codex", ["good-sol"], ["web-gateway"]),
                "dsh": _StubAdapter("dsh", ["real-flash"], []),  # missing web-gateway & bad-model
            }

            rep = run_doctor(home_dir=home, repo_root=repo, sync_skills=False, adapters=adapters)
            self.assertEqual(len(rep["repo"]["invalid_models"]), 1)
            self.assertEqual(rep["repo"]["invalid_models"][0]["model"], "bad-model")
            self.assertEqual(len(rep["repo"]["mcp_gaps"]), 1)
            self.assertEqual(rep["repo"]["mcp_gaps"][0]["agent"], "dsh")
            self.assertEqual(rep["repo"]["skill_parity"]["drifted"], ["demo-ops"])
            self.assertFalse((repo / ".claude" / "skills" / "demo-ops" / "SKILL.md").exists())

            rep2 = run_doctor(home_dir=home, repo_root=repo, sync_skills=True, adapters=adapters)
            self.assertEqual(rep2["repo"]["skill_parity"]["synced"], ["demo-ops"])
            self.assertTrue((repo / ".claude" / "skills" / "demo-ops" / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()

"""Unit tests for the 7-verb CLI and localhost YAML-backed Web console."""
from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from agent_scheduler.cli import main as cli_main
from agent_scheduler.schema import load_repo_config
from agent_scheduler.web.server import create_server


class CliAndWebTests(unittest.TestCase):
    def _run_cli(self, *args: str) -> tuple[int, dict]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(list(args))
        return rc, json.loads(buf.getvalue())

    def test_cli_init_dry_run_and_web_direct_yaml_save(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, repo = Path(td) / "home", Path(td) / "repo"
            repo.mkdir()

            rc, out = self._run_cli("--home", str(home), "init", "--repo", str(repo), "--id", "demo", "--json")
            self.assertEqual(rc, 0)
            self.assertTrue(out["ok"])
            self.assertTrue((repo / ".agent-scheduler" / "scheduler.yaml").is_file())
            self.assertIn(".agent-scheduler/runs/", (repo / ".gitignore").read_text(encoding="utf-8"))

            rc2, dry = self._run_cli("--home", str(home), "exec", "--repo", str(repo), "--tier", "default", "--prompt", "hi", "--dry-run", "--json")
            self.assertEqual(rc2, 0)
            self.assertTrue(dry["dry_run"])

            # Start localhost Web server on ephemeral port 0
            server, token = create_server(home_dir=home, host="127.0.0.1", port=0)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                # Unauthorized request must return 401
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state")
                self.assertEqual(ctx.exception.code, 401)

                # Authorized GET /api/state
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/state?repo=demo", headers={"X-Scheduler-Token": token})
                state = json.loads(urllib.request.urlopen(req).read().decode("utf-8"))
                self.assertTrue(state["ok"])
                self.assertEqual(state["repo_id"], "demo")

                # Edit tier via POST /api/repo/save -> must atomically write scheduler.yaml on disk
                cfg = state["repo"]
                cfg["tiers"]["fast"] = {
                    "name": "Fast Tier",
                    "description": "Quick run",
                    "prompt_hint": "Keep it short",
                    "steps": [{"agent": "dsh", "model": "m-flash", "effort": "high", "enabled": True}],
                }
                body = json.dumps({"repo_id": "demo", "config": cfg, "expected_mtime": state["repo_mtime"]}).encode("utf-8")
                req_save = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/repo/save",
                    data=body,
                    headers={"X-Scheduler-Token": token, "Content-Type": "application/json"},
                    method="POST",
                )
                saved = json.loads(urllib.request.urlopen(req_save).read().decode("utf-8"))
                self.assertTrue(saved["ok"])
                reloaded = load_repo_config(repo).data
                self.assertIn("fast", reloaded["tiers"])
                self.assertEqual(reloaded["tiers"]["fast"]["prompt_hint"], "Keep it short")

                # Surgical patch with stale mtime must return 409 Conflict (never silent overwrite)
                patch_stale = json.dumps({
                    "repo_id": "demo", "op": "update_tier",
                    "payload": {"tier_id": "fast", "tier": reloaded["tiers"]["fast"]},
                    "expected_mtime": state["repo_mtime"],  # stale!
                }).encode("utf-8")
                with self.assertRaises(urllib.error.HTTPError) as ctx409:
                    urllib.request.urlopen(urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/repo/patch",
                        data=patch_stale,
                        headers={"X-Scheduler-Token": token, "Content-Type": "application/json"},
                        method="POST",
                    ))
                self.assertEqual(ctx409.exception.code, 409)

                # Surgical patch with fresh mtime succeeds
                patch_ok = json.dumps({
                    "repo_id": "demo", "op": "update_defaults",
                    "payload": {"first_attempt_budget_ratio": 0.7},
                    "expected_mtime": saved["repo_mtime"],
                }).encode("utf-8")
                patched = json.loads(urllib.request.urlopen(urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/repo/patch",
                    data=patch_ok,
                    headers={"X-Scheduler-Token": token, "Content-Type": "application/json"},
                    method="POST",
                )).read().decode("utf-8"))
                self.assertTrue(patched["ok"])
                self.assertEqual(patched["repo"]["defaults"]["first_attempt_budget_ratio"], 0.7)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()

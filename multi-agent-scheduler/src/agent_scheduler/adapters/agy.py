"""Adapter for the `agy` CLI (native `agy models` and stream-json execution)."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from .base import ModelOption, RunRequest, RunResult, classify_error, first_meaningful_error, run_process_tree


class AgyAdapter:
    name = "agy"

    def __init__(self, *, user_home: Path | None = None) -> None:
        self._user_home = user_home or Path.home()

    def resolve_binary(self, override: str = "") -> str:
        if override and Path(override).is_file():
            return override
        found = shutil.which("agy")
        if found:
            return found
        fallback = self._user_home / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
        return str(fallback) if fallback.is_file() else ""

    def probe(self, binary_override: str = "") -> dict[str, Any]:
        binary = self.resolve_binary(binary_override)
        return {"agent": self.name, "available": bool(binary), "binary": binary}

    def list_models(self, binary_override: str = "") -> list[ModelOption]:
        binary = self.resolve_binary(binary_override)
        if not binary:
            return []
        rc, stdout, _, timed_out, _ = run_process_tree([binary, "models"], cwd=self._user_home, timeout_seconds=15)
        if rc != 0 or timed_out:
            return []
        options: list[ModelOption] = []
        for line in stdout.splitlines():
            raw = line.strip()
            if not raw:
                continue
            parts = raw.split("\t", 1) if "\t" in raw else raw.split(None, 1)
            mid = parts[0].strip()
            label = parts[1].strip() if len(parts) > 1 else mid
            if mid:
                options.append(ModelOption(id=mid, label=label, efforts=()))
        return options

    def list_mcps(self, binary_override: str = "") -> list[str]:
        candidates = [
            self._user_home / ".gemini" / "config" / "mcp_config.json",
            self._user_home / ".gemini" / "antigravity" / "mcp_config.json",
        ]
        for path in candidates:
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError):
                continue
            servers = data.get("mcpServers") if isinstance(data, dict) else None
            if isinstance(servers, dict):
                return sorted(str(k) for k in servers.keys())
        return []

    def run(self, req: RunRequest, binary_override: str = "") -> RunResult:
        binary = self.resolve_binary(binary_override)
        if not binary:
            return RunResult(ok=False, output_text="", session_id="", exit_code=127, elapsed_seconds=0.0, error_kind="cli_error", raw_error="agy binary not found")

        cmd = [
            binary,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--mode", "accept-edits",
            "--print-timeout", f"{int(req.timeout_seconds)}s",
            "--dangerously-skip-permissions",
        ]
        if req.model:
            cmd.extend(["--model", req.model])
        if req.effort and "orchestrator" not in req.model.lower() and not any(
            req.model.lower().endswith(f"-{lvl}") for lvl in ("low", "medium", "high", "xhigh", "max")
        ):
            cmd.extend(["--effort", req.effort])

        stdin_payload = json.dumps({"event": "user", "message": {"content": req.prompt}}, ensure_ascii=False) + "\n"
        rc, stdout, stderr, timed_out, elapsed = run_process_tree(
            cmd,
            cwd=req.cwd,
            timeout_seconds=req.timeout_seconds,
            stdin_text=stdin_payload,
            log_path=req.output_dir / "attempt.log",
        )
        conv_id, status, response_text, err_text = _parse_stream(stdout)
        ok = (rc == 0) and (not timed_out) and status in {"SUCCESS", ""}
        if not ok:
            raw_err = err_text or first_meaningful_error(stderr, stdout, f"agy exit={rc}")
            return RunResult(
                ok=False,
                output_text=response_text,
                session_id=conv_id,
                exit_code=rc,
                elapsed_seconds=elapsed,
                error_kind=classify_error(raw_err, timed_out=timed_out),
                raw_error=raw_err,
            )
        return RunResult(ok=True, output_text=response_text, session_id=conv_id, exit_code=0, elapsed_seconds=elapsed)


def _parse_stream(stdout_text: str) -> tuple[str, str, str, str]:
    conv_id = status = response = err = ""
    for line in (stdout_text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("event") == "init":
            conv_id = str(ev.get("conversation_id") or conv_id)
        elif ev.get("event") == "result":
            res = ev.get("result") or {}
            conv_id = str(res.get("conversation_id") or conv_id)
            status = str(res.get("status") or "")
            response = str(res.get("response") or "")
            err = str(res.get("error") or "")
    return conv_id, status, response, err

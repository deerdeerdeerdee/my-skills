"""Adapter for the `claude` CLI (reads native settings modelPicker & runs `-p`)."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from .base import ModelOption, RunRequest, RunResult, classify_error, first_meaningful_error, run_process_tree

_DEFAULT_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "max")
_BUILTIN_FALLBACKS: tuple[ModelOption, ...] = (
    ModelOption(id="sonnet", label="Claude Sonnet", efforts=_DEFAULT_EFFORTS),
    ModelOption(id="opus", label="Claude Opus", efforts=_DEFAULT_EFFORTS),
    ModelOption(id="haiku", label="Claude Haiku", efforts=("low", "medium", "high")),
)


class ClaudeAdapter:
    name = "claude"

    def __init__(self, *, user_home: Path | None = None) -> None:
        self._user_home = user_home or Path.home()

    def resolve_binary(self, override: str = "") -> str:
        if override and Path(override).is_file():
            return override
        found = shutil.which("claude")
        if found:
            return found
        fallback = self._user_home / ".local" / "bin" / "claude.exe"
        return str(fallback) if fallback.is_file() else ""

    def probe(self, binary_override: str = "") -> dict[str, Any]:
        binary = self.resolve_binary(binary_override)
        return {"agent": self.name, "available": bool(binary), "binary": binary}

    def list_models(self, binary_override: str = "") -> list[ModelOption]:
        settings_path = self._user_home / ".claude" / "settings.json"
        if settings_path.is_file():
            try:
                data = json.loads(settings_path.read_text(encoding="utf-8-sig"))
                opts = ((data.get("modelPicker") or {}).get("options") or []) if isinstance(data, dict) else []
                parsed: list[ModelOption] = []
                for item in opts:
                    if not isinstance(item, dict):
                        continue
                    mid = str(item.get("model") or "").strip()
                    if not mid:
                        continue
                    label = str(item.get("label") or mid).strip()
                    desc = str(item.get("description") or "").strip()
                    parsed.append(ModelOption(id=mid, label=label, efforts=_DEFAULT_EFFORTS, description=desc))
                if parsed:
                    return parsed
            except (OSError, json.JSONDecodeError):
                pass
        return list(_BUILTIN_FALLBACKS)

    def list_mcps(self, binary_override: str = "") -> list[str]:
        cfg = self._user_home / ".claude.json"
        if not cfg.is_file():
            return []
        try:
            data = json.loads(cfg.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return []
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        return sorted(str(k) for k in servers.keys()) if isinstance(servers, dict) else []

    def run(self, req: RunRequest, binary_override: str = "") -> RunResult:
        binary = self.resolve_binary(binary_override)
        if not binary:
            return RunResult(ok=False, output_text="", session_id="", exit_code=127, elapsed_seconds=0.0, error_kind="cli_error", raw_error="claude binary not found")

        cmd = [
            binary,
            "-p",
            "--output-format", "stream-json",
            "--verbose",
            "--permission-mode", "bypassPermissions",
        ]
        if req.model:
            cmd.extend(["--model", req.model])
        if req.effort:
            cmd.extend(["--effort", req.effort])

        rc, stdout, stderr, timed_out, elapsed = run_process_tree(
            cmd,
            cwd=req.cwd,
            timeout_seconds=req.timeout_seconds,
            stdin_text=req.prompt,
            log_path=req.output_dir / "attempt.log",
        )
        sid, is_err, response_text, err_text = _parse_stream(stdout)
        ok = (rc == 0) and (not timed_out) and (not is_err)
        if not ok:
            raw_err = err_text or first_meaningful_error(stderr, stdout, f"claude exit={rc}")
            return RunResult(
                ok=False,
                output_text=response_text,
                session_id=sid,
                exit_code=rc,
                elapsed_seconds=elapsed,
                error_kind=classify_error(raw_err, timed_out=timed_out),
                raw_error=raw_err,
            )
        return RunResult(ok=True, output_text=response_text, session_id=sid, exit_code=0, elapsed_seconds=elapsed)


def _parse_stream(stdout_text: str) -> tuple[str, bool, str, str]:
    sid = response = err = ""
    is_err = False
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
        if ev.get("session_id"):
            sid = str(ev["session_id"])
        if ev.get("type") == "result":
            is_err = bool(ev.get("is_error"))
            result_val = str(ev.get("result") or "")
            if is_err:
                err = result_val
            else:
                response = result_val
    return sid, is_err, response, err

"""Common protocol, data structures, and safe process-tree runner for agent adapters."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class ModelOption:
    id: str
    label: str
    efforts: tuple[str, ...] = ()
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "efforts": list(self.efforts),
            "description": self.description,
        }


@dataclass(frozen=True)
class RunRequest:
    model: str
    effort: str
    prompt: str
    cwd: Path
    timeout_seconds: int
    output_dir: Path


@dataclass(frozen=True)
class RunResult:
    ok: bool
    output_text: str
    session_id: str
    exit_code: int
    elapsed_seconds: float
    error_kind: str = ""
    raw_error: str = ""


class AgentAdapter(Protocol):
    name: str

    def resolve_binary(self, override: str = "") -> str: ...
    def probe(self, binary_override: str = "") -> dict[str, Any]: ...
    def list_models(self, binary_override: str = "") -> list[ModelOption]: ...
    def list_mcps(self, binary_override: str = "") -> list[str]: ...
    def run(self, req: RunRequest, binary_override: str = "") -> RunResult: ...


_AUTH_OR_QUOTA_RE = re.compile(
    r"(insufficient_quota|quota\s+exceeded|rate\s*limit|429|unauthorized|401|403|额度不足|余额不足|credits?\s+exhausted)",
    re.IGNORECASE,
)
_MODEL_INVALID_RE = re.compile(
    r"(invalid\s+model|model\s+not\s+found|unknown\s+model|not\s+supported|unsupported_reasoning_effort)",
    re.IGNORECASE,
)


def classify_error(text: str, *, timed_out: bool = False) -> str:
    if timed_out:
        return "timeout"
    if _MODEL_INVALID_RE.search(text or ""):
        return "model_invalid"
    if _AUTH_OR_QUOTA_RE.search(text or ""):
        return "auth_or_quota"
    return "cli_error"


def terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


def run_process_tree(
    cmd: list[str],
    *,
    cwd: Path,
    timeout_seconds: int,
    stdin_text: str | None = None,
) -> tuple[int, str, str, bool, float]:
    """Execute a CLI command without console flash and kill the entire process tree on timeout."""
    t0 = time.monotonic()
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **kwargs)
    try:
        stdout, stderr = proc.communicate(input=stdin_text, timeout=max(5, int(timeout_seconds)))
        return proc.returncode, stdout or "", stderr or "", False, time.monotonic() - t0
    except subprocess.TimeoutExpired:
        terminate_process_tree(proc)
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except Exception:
            stdout, stderr = "", ""
        return -1, stdout or "", stderr or f"timed out after {timeout_seconds}s", True, time.monotonic() - t0


def first_meaningful_error(stderr: str, stdout: str, fallback: str) -> str:
    for blob in (stderr, stdout):
        for line in (blob or "").splitlines():
            s = line.strip()
            if s:
                return s[:500]
    return fallback[:500]

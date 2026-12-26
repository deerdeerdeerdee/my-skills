"""Adapter for the `codex` CLI (native model catalog & `codex exec --effort`)."""
from __future__ import annotations

import json
import shutil
import tomllib
from pathlib import Path
from typing import Any

from .base import ModelOption, RunRequest, RunResult, classify_error, first_meaningful_error, run_process_tree


class CodexAdapter:
    name = "codex"

    def __init__(self, *, user_home: Path | None = None) -> None:
        self._user_home = user_home or Path.home()

    def resolve_binary(self, override: str = "") -> str:
        if override and Path(override).is_file():
            return override
        return shutil.which("codex") or ""

    def probe(self, binary_override: str = "") -> dict[str, Any]:
        binary = self.resolve_binary(binary_override)
        return {"agent": self.name, "available": bool(binary), "binary": binary}

    def _load_toml(self) -> dict[str, Any]:
        cfg = self._user_home / ".codex" / "config.toml"
        if not cfg.is_file():
            return {}
        try:
            return tomllib.loads(cfg.read_text(encoding="utf-8-sig"))
        except (OSError, tomllib.TOMLDecodeError):
            return {}

    def list_models(self, binary_override: str = "") -> list[ModelOption]:
        cfg = self._load_toml()
        cat_ref = str(cfg.get("model_catalog_json") or "").strip()
        if cat_ref:
            cat_path = Path(cat_ref) if Path(cat_ref).is_absolute() else (self._user_home / ".codex" / cat_ref)
            if cat_path.is_file():
                try:
                    raw = json.loads(cat_path.read_text(encoding="utf-8-sig"))
                    parsed: list[ModelOption] = []
                    for item in raw.get("models") or []:
                        if not isinstance(item, dict) or item.get("visibility") == "hide":
                            continue
                        slug = str(item.get("slug") or "").strip()
                        if not slug:
                            continue
                        label = str(item.get("display_name") or slug).strip()
                        levels = tuple(
                            str(lv.get("effort") if isinstance(lv, dict) else lv).strip()
                            for lv in (item.get("supported_reasoning_levels") or [])
                            if (lv.get("effort") if isinstance(lv, dict) else lv)
                        )
                        desc = str(item.get("description") or "").strip()
                        parsed.append(ModelOption(id=slug, label=label, efforts=levels, description=desc))
                    if parsed:
                        return parsed
                except (OSError, json.JSONDecodeError):
                    pass
        default_model = str(cfg.get("model") or "").strip()
        return [ModelOption(id=default_model, label=default_model, efforts=("low", "medium", "high"))] if default_model else []

    def list_mcps(self, binary_override: str = "") -> list[str]:
        servers = self._load_toml().get("mcp_servers")
        if not isinstance(servers, dict):
            return []
        return sorted(str(k) for k, v in servers.items() if not (isinstance(v, dict) and v.get("enabled") is False))

    def run(self, req: RunRequest, binary_override: str = "") -> RunResult:
        binary = self.resolve_binary(binary_override)
        if not binary:
            return RunResult(ok=False, output_text="", session_id="", exit_code=127, elapsed_seconds=0.0, error_kind="cli_error", raw_error="codex binary not found")

        req.output_dir.mkdir(parents=True, exist_ok=True)
        last_msg = req.output_dir / "codex-last.txt"
        cmd = [
            binary, "exec", "--json",
            "--dangerously-bypass-approvals-and-sandbox",
            "--disable", "memories",
            "-c", "mcp_servers.node_repl.enabled=false",
        ]
        if req.model:
            cmd.extend(["-m", req.model])
        if req.effort:
            cmd.extend(["--effort", req.effort])
        cmd.extend(["-C", str(req.cwd), "-o", str(last_msg), "-"])

        rc, stdout, stderr, timed_out, elapsed = run_process_tree(
            cmd,
            cwd=req.cwd,
            timeout_seconds=req.timeout_seconds,
            stdin_text=req.prompt,
            log_path=req.output_dir / "attempt.log",
        )
        sid, err_text, response_text = _parse_stream(stdout, last_msg)
        ok = (rc == 0) and (not timed_out) and (not err_text)
        if not ok:
            raw_err = err_text or first_meaningful_error(stderr, stdout, f"codex exit={rc}")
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


def _parse_stream(stdout_text: str, last_msg_path: Path) -> tuple[str, str, str]:
    sid = err = ""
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
        if ev.get("thread_id") or ev.get("session_id"):
            sid = str(ev.get("thread_id") or ev.get("session_id"))
        if ev.get("type") == "error" or ev.get("error"):
            err = str(ev.get("message") or ev.get("error") or err)
    last_text = last_msg_path.read_text(encoding="utf-8", errors="replace").strip() if last_msg_path.is_file() else ""
    return sid, err, last_text or stdout_text

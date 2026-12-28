"""Adapter for the `agy` CLI (native `agy models` and stream-json execution)."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from ..monitor import StreamEvent, StreamMonitor, short_args_hash
from .base import (
    AgentCapabilities,
    ModelOption,
    RunRequest,
    RunResult,
    classify_error,
    estimate_cost_usd,
    first_meaningful_error,
    probe_cli_version,
    run_process_tree,
)


class AgyAdapter:
    name = "agy"

    def __init__(self, *, user_home: Path | None = None) -> None:
        self._user_home = user_home or Path.home()

    def capabilities(self) -> AgentCapabilities:
        return AgentCapabilities(supports_stream_events=True, skills_dir=".agents/skills", extra_settings=())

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

    def version(self, binary_override: str = "") -> str:
        return probe_cli_version(self.resolve_binary(binary_override), cwd=self._user_home)

    def contract_check(self, binary_override: str = "") -> dict[str, Any]:
        binary = self.resolve_binary(binary_override)
        if not binary:
            return {"ok": False, "version": "", "models_count": 0, "error": "agy binary not found"}
        ver = self.version(binary_override)
        mods = self.list_models(binary_override)
        return {"ok": len(mods) > 0, "version": ver, "models_count": len(mods), "error": "" if mods else "agy models returned empty list"}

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

    def parse_stream_line(self, line: str) -> StreamEvent | None:
        s = (line or "").strip()
        if not s or not s.startswith("{"):
            return None
        try:
            ev = json.loads(s)
        except json.JSONDecodeError:
            return None
        if not isinstance(ev, dict):
            return None
        ename = str(ev.get("event") or ev.get("type") or "").lower()
        if ename in ("tool_call", "tool_use"):
            tname = str(ev.get("name") or ev.get("tool") or "tool")
            return StreamEvent(kind="tool_call", tool=tname, args_hash=short_args_hash(ev.get("arguments") or ev.get("input") or ""))
        if ename == "tool_result":
            return StreamEvent(kind="tool_result", is_error=bool(ev.get("is_error") or ev.get("error")))
        if ename == "result":
            res = ev.get("result") or {}
            st = str(res.get("status") or "")
            return StreamEvent(kind="error" if (st and st != "SUCCESS") else "final", detail=str(res.get("error") or ""))
        return StreamEvent(kind="heartbeat")

    def run(self, req: RunRequest, binary_override: str = "") -> RunResult:
        binary = self.resolve_binary(binary_override)
        if not binary:
            return RunResult(ok=False, output_text="", session_id="", exit_code=127, elapsed_seconds=0.0, error_kind="cli_error", raw_error="agy binary not found")

        cmd = [
            binary, "--input-format", "stream-json", "--output-format", "stream-json",
            "--mode", "accept-edits", "--print-timeout", f"{int(req.timeout_seconds)}s", "--dangerously-skip-permissions",
        ]
        if req.model:
            cmd.extend(["--model", req.model])
        if req.effort and "orchestrator" not in req.model.lower() and not any(
            req.model.lower().endswith(f"-{lvl}") for lvl in ("low", "medium", "high", "xhigh", "max")
        ):
            cmd.extend(["--effort", req.effort])

        stdin_payload = json.dumps({"event": "user", "message": {"content": req.prompt}}, ensure_ascii=False) + "\n"
        mon = StreamMonitor(
            idle_timeout_seconds=req.idle_timeout_seconds,
            loop_repeat_threshold=req.loop_repeat_threshold,
            loop_error_threshold=req.loop_error_threshold,
            on_progress=req.on_progress,
        )
        rc, stdout, stderr, timed_out, elapsed = run_process_tree(
            cmd, cwd=req.cwd, timeout_seconds=req.timeout_seconds, stdin_text=stdin_payload,
            log_path=req.output_dir / "attempt.log",
            on_stdout_line=lambda ln: mon.feed(self.parse_stream_line(ln)) if ln.strip().startswith("{") else mon.touch(),
            abort_check=mon.check_abort,
        )
        conv_id, status, response_text, err_text, in_tok, out_tok, ca_tok, rep_cost = _parse_stream(stdout)
        est_cost = estimate_cost_usd(req.model, in_tok, out_tok, ca_tok, rep_cost)
        ok = (rc == 0) and (not timed_out) and (not mon.stop_reason) and status in {"SUCCESS", ""}
        if not ok:
            raw_err = mon.stop_detail or (f"timed out after {elapsed:.0f}s" if timed_out else (err_text or first_meaningful_error(stderr, stdout, f"agy exit={rc}")))
            return RunResult(
                ok=False, output_text=response_text, session_id=conv_id, exit_code=rc, elapsed_seconds=elapsed,
                error_kind=classify_error(raw_err, timed_out=timed_out, stop_reason=mon.stop_reason), raw_error=raw_err,
                input_tokens=in_tok, output_tokens=out_tok, cache_read_tokens=ca_tok, est_cost_usd=est_cost,
            )
        return RunResult(
            ok=True, output_text=response_text, session_id=conv_id, exit_code=0, elapsed_seconds=elapsed,
            input_tokens=in_tok, output_tokens=out_tok, cache_read_tokens=ca_tok, est_cost_usd=est_cost,
        )


def _parse_stream(stdout_text: str) -> tuple[str, str, str, str, int, int, int, float]:
    conv_id = status = response = err = ""
    in_tok = out_tok = ca_tok = 0
    rep_cost = 0.0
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
            u = res.get("usage") if isinstance(res.get("usage"), dict) else (ev.get("usage") if isinstance(ev.get("usage"), dict) else {})
            if u:
                in_tok = int(u.get("input_tokens") or u.get("inputTokens") or in_tok)
                out_tok = int(u.get("output_tokens") or u.get("outputTokens") or out_tok)
                ca_tok = int(u.get("cache_read_tokens") or u.get("cacheReadTokens") or ca_tok)
            rep_cost = float(res.get("total_cost_usd") or res.get("cost_usd") or rep_cost)
    return conv_id, status, response, err, in_tok, out_tok, ca_tok, rep_cost

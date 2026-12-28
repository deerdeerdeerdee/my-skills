"""Adapter for the `claude` CLI (reads native settings modelPicker & runs `-p`)."""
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

_STD_EFFORTS: tuple[str, ...] = ("low", "medium", "high")
_MAX_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "max")
_BUILTIN_FALLBACKS: tuple[ModelOption, ...] = (
    ModelOption(id="sonnet", label="Claude Sonnet", efforts=_MAX_EFFORTS),
    ModelOption(id="opus", label="Claude Opus", efforts=_MAX_EFFORTS),
    ModelOption(id="haiku", label="Claude Haiku", efforts=_STD_EFFORTS),
)


def _efforts_for_option(item: dict[str, Any], mid: str) -> tuple[str, ...]:
    raw_eff = item.get("efforts") or item.get("supported_reasoning_levels") or item.get("reasoningEfforts")
    if isinstance(raw_eff, list) and raw_eff:
        vals = tuple(str(x.get("effort") if isinstance(x, dict) else x).strip() for x in raw_eff if x)
        if vals:
            return vals
    if isinstance(raw_eff, dict) and raw_eff:
        return tuple(("off" if k is False else str(k)) for k in raw_eff.keys())
    low = mid.lower()
    if any(k in low for k in ("haiku", "glm", "kimi", "minimax", "mimo")):
        return _STD_EFFORTS
    return _MAX_EFFORTS


class ClaudeAdapter:
    name = "claude"

    def __init__(self, *, user_home: Path | None = None) -> None:
        self._user_home = user_home or Path.home()

    def capabilities(self) -> AgentCapabilities:
        return AgentCapabilities(supports_stream_events=True, skills_dir=".claude/skills", extra_settings=())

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

    def version(self, binary_override: str = "") -> str:
        return probe_cli_version(self.resolve_binary(binary_override), cwd=self._user_home)

    def contract_check(self, binary_override: str = "") -> dict[str, Any]:
        binary = self.resolve_binary(binary_override)
        if not binary:
            return {"ok": False, "version": "", "models_count": 0, "error": "claude binary not found"}
        ver = self.version(binary_override)
        mods = self.list_models(binary_override)
        return {"ok": bool(ver) and len(mods) > 0, "version": ver, "models_count": len(mods), "error": "" if ver else "claude --version failed"}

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
                    parsed.append(ModelOption(
                        id=mid,
                        label=str(item.get("label") or mid).strip(),
                        efforts=_efforts_for_option(item, mid),
                        description=str(item.get("description") or "").strip(),
                    ))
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
        etype = str(ev.get("type") or "").lower()
        if etype == "assistant":
            blocks = ((ev.get("message") or {}).get("content") or []) if isinstance(ev.get("message"), dict) else []
            for blk in blocks:
                if isinstance(blk, dict) and blk.get("type") == "tool_use":
                    return StreamEvent(kind="tool_call", tool=str(blk.get("name") or "tool"), args_hash=short_args_hash(blk.get("input") or ""))
        elif etype == "user":
            blocks = ((ev.get("message") or {}).get("content") or []) if isinstance(ev.get("message"), dict) else []
            for blk in blocks:
                if isinstance(blk, dict) and blk.get("type") == "tool_result":
                    return StreamEvent(kind="tool_result", is_error=bool(blk.get("is_error")))
        elif etype == "result":
            return StreamEvent(kind="error" if ev.get("is_error") else "final", detail=str(ev.get("result") or ""))
        return StreamEvent(kind="heartbeat")

    def run(self, req: RunRequest, binary_override: str = "") -> RunResult:
        binary = self.resolve_binary(binary_override)
        if not binary:
            return RunResult(ok=False, output_text="", session_id="", exit_code=127, elapsed_seconds=0.0, error_kind="cli_error", raw_error="claude binary not found")

        cmd = [binary, "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "bypassPermissions"]
        if req.allowed_mcps is not None:
            allowed = {m.strip() for m in req.allowed_mcps if m.strip()}
            servers: dict[str, Any] = {}
            cfg_p = self._user_home / ".claude.json"
            if cfg_p.is_file():
                try:
                    raw_cfg = json.loads(cfg_p.read_text(encoding="utf-8-sig"))
                    if isinstance(raw_cfg, dict) and isinstance(raw_cfg.get("mcpServers"), dict):
                        servers = {k: v for k, v in raw_cfg["mcpServers"].items() if str(k) in allowed}
                except (OSError, json.JSONDecodeError):
                    pass
            req.output_dir.mkdir(parents=True, exist_ok=True)
            mcp_path = req.output_dir / "claude-mcp.json"
            mcp_path.write_text(json.dumps({"mcpServers": servers}, ensure_ascii=False, indent=2), encoding="utf-8")
            cmd.extend(["--strict-mcp-config", "--mcp-config", str(mcp_path)])
        if req.model:
            cmd.extend(["--model", req.model])
        if req.effort:
            cmd.extend(["--effort", req.effort])

        mon = StreamMonitor(
            idle_timeout_seconds=req.idle_timeout_seconds,
            loop_repeat_threshold=req.loop_repeat_threshold,
            loop_error_threshold=req.loop_error_threshold,
            on_progress=req.on_progress,
        )
        rc, stdout, stderr, timed_out, elapsed = run_process_tree(
            cmd, cwd=req.cwd, timeout_seconds=req.timeout_seconds, stdin_text=req.prompt,
            log_path=req.output_dir / "attempt.log",
            on_stdout_line=lambda ln: mon.feed(self.parse_stream_line(ln)) if ln.strip().startswith("{") else mon.touch(),
            abort_check=mon.check_abort,
        )
        sid, is_err, response_text, err_text, in_tok, out_tok, ca_tok, rep_cost = _parse_stream(stdout)
        est_cost = estimate_cost_usd(req.model, in_tok, out_tok, ca_tok, rep_cost)
        ok = (rc == 0) and (not timed_out) and (not mon.stop_reason) and (not is_err)
        if not ok:
            raw_err = mon.stop_detail or (f"timed out after {elapsed:.0f}s" if timed_out else (err_text or first_meaningful_error(stderr, stdout, f"claude exit={rc}")))
            return RunResult(
                ok=False, output_text=response_text, session_id=sid, exit_code=rc, elapsed_seconds=elapsed,
                error_kind=classify_error(raw_err, timed_out=timed_out, stop_reason=mon.stop_reason), raw_error=raw_err,
                input_tokens=in_tok, output_tokens=out_tok, cache_read_tokens=ca_tok, est_cost_usd=est_cost,
            )
        return RunResult(
            ok=True, output_text=response_text, session_id=sid, exit_code=0, elapsed_seconds=elapsed,
            input_tokens=in_tok, output_tokens=out_tok, cache_read_tokens=ca_tok, est_cost_usd=est_cost,
        )


def _parse_stream(stdout_text: str) -> tuple[str, bool, str, str, int, int, int, float]:
    sid = response = err = ""
    is_err = False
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
        if ev.get("session_id"):
            sid = str(ev["session_id"])
        if ev.get("type") == "result":
            is_err = bool(ev.get("is_error"))
            result_val = str(ev.get("result") or "")
            if is_err:
                err = result_val
            else:
                response = result_val
            rep_cost = float(ev.get("total_cost_usd") or ev.get("cost_usd") or rep_cost)
            u = ev.get("usage")
            if isinstance(u, dict):
                in_tok = int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
                out_tok = int(u.get("output_tokens") or 0)
                ca_tok = int(u.get("cache_read_input_tokens") or 0)
    return sid, is_err, response, err, in_tok, out_tok, ca_tok, rep_cost

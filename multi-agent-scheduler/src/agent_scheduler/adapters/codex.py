"""Adapter for the `codex` CLI (native model catalog & `codex exec --effort`)."""
from __future__ import annotations

import json
import re
import shutil
import tomllib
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


class CodexAdapter:
    name = "codex"

    def __init__(self, *, user_home: Path | None = None) -> None:
        self._user_home = user_home or Path.home()

    def capabilities(self) -> AgentCapabilities:
        return AgentCapabilities(supports_stream_events=True, skills_dir=".agents/skills", extra_settings=())

    def resolve_binary(self, override: str = "") -> str:
        if override and Path(override).is_file():
            return override
        return shutil.which("codex") or ""

    def probe(self, binary_override: str = "") -> dict[str, Any]:
        binary = self.resolve_binary(binary_override)
        return {"agent": self.name, "available": bool(binary), "binary": binary}

    def version(self, binary_override: str = "") -> str:
        return probe_cli_version(self.resolve_binary(binary_override), cwd=self._user_home)

    def contract_check(self, binary_override: str = "") -> dict[str, Any]:
        binary = self.resolve_binary(binary_override)
        if not binary:
            return {"ok": False, "version": "", "models_count": 0, "error": "codex binary not found"}
        ver = self.version(binary_override)
        mods = self.list_models(binary_override)
        return {"ok": bool(ver) and len(mods) > 0, "version": ver, "models_count": len(mods), "error": "" if ver else "codex --version failed"}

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
                        levels = tuple(
                            str(lv.get("effort") if isinstance(lv, dict) else lv).strip()
                            for lv in (item.get("supported_reasoning_levels") or [])
                            if (lv.get("effort") if isinstance(lv, dict) else lv)
                        )
                        parsed.append(ModelOption(
                            id=slug, label=str(item.get("display_name") or slug).strip(),
                            efforts=levels, description=str(item.get("description") or "").strip(),
                        ))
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
        item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
        itype = str(item.get("type") or "").lower()
        if etype in ("item.started", "item.completed") and itype in ("command_execution", "mcp_tool_call", "function_call"):
            tname = str(item.get("tool") or item.get("name") or itype)
            if etype == "item.started":
                return StreamEvent(kind="tool_call", tool=tname, args_hash=short_args_hash(item.get("command") or item.get("arguments") or ""))
            ec = item.get("exit_code")
            is_err = bool(item.get("status") == "failed" or (isinstance(ec, int) and ec != 0))
            return StreamEvent(kind="tool_result", tool=tname, is_error=is_err)
        if etype == "error" or ev.get("error"):
            return StreamEvent(kind="error", detail=str(ev.get("message") or ev.get("error") or ""))
        if etype == "turn.completed":
            return StreamEvent(kind="final")
        return StreamEvent(kind="heartbeat")

    def run(self, req: RunRequest, binary_override: str = "") -> RunResult:
        binary = self.resolve_binary(binary_override)
        if not binary:
            return RunResult(ok=False, output_text="", session_id="", exit_code=127, elapsed_seconds=0.0, error_kind="cli_error", raw_error="codex binary not found")

        req.output_dir.mkdir(parents=True, exist_ok=True)
        last_msg = req.output_dir / "codex-last.txt"
        cmd = [
            binary, "exec", "--json", "--dangerously-bypass-approvals-and-sandbox",
            "--disable", "memories", "-c", "mcp_servers.node_repl.enabled=false",
        ]
        if req.allowed_mcps is not None:
            allowed = {m.strip() for m in req.allowed_mcps if m.strip()}
            for m_name in self.list_mcps(binary_override):
                if m_name not in allowed and m_name != "node_repl":
                    key = m_name if re.fullmatch(r"[A-Za-z0-9_-]+", m_name) else f'"{m_name}"'
                    cmd.extend(["-c", f"mcp_servers.{key}.enabled=false"])
        if req.model:
            cmd.extend(["-m", req.model])
        if req.effort:
            cmd.extend(["--effort", req.effort])
        cmd.extend(["-C", str(req.cwd), "-o", str(last_msg), "-"])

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
        sid, err_text, response_text, in_tok, out_tok, ca_tok, rep_cost = _parse_stream(stdout, last_msg)
        est_cost = estimate_cost_usd(req.model, in_tok, out_tok, ca_tok, rep_cost)
        ok = (rc == 0) and (not timed_out) and (not mon.stop_reason) and (not err_text)
        if not ok:
            raw_err = mon.stop_detail or (f"timed out after {elapsed:.0f}s" if timed_out else (err_text or first_meaningful_error(stderr, stdout, f"codex exit={rc}")))
            return RunResult(
                ok=False, output_text=response_text, session_id=sid, exit_code=rc, elapsed_seconds=elapsed,
                error_kind=classify_error(raw_err, timed_out=timed_out, stop_reason=mon.stop_reason), raw_error=raw_err,
                input_tokens=in_tok, output_tokens=out_tok, cache_read_tokens=ca_tok, est_cost_usd=est_cost,
            )
        return RunResult(
            ok=True, output_text=response_text, session_id=sid, exit_code=0, elapsed_seconds=elapsed,
            input_tokens=in_tok, output_tokens=out_tok, cache_read_tokens=ca_tok, est_cost_usd=est_cost,
        )


def _parse_stream(stdout_text: str, last_msg_path: Path) -> tuple[str, str, str, int, int, int, float]:
    sid = err = ""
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
        if ev.get("thread_id") or ev.get("session_id"):
            sid = str(ev.get("thread_id") or ev.get("session_id"))
        if ev.get("type") == "turn.completed" and isinstance(ev.get("usage"), dict):
            u = ev["usage"]
            tot_in = int(u.get("input_tokens") or 0)
            cached = int(u.get("cached_input_tokens") or u.get("cache_read_input_tokens") or 0)
            in_tok += max(0, tot_in - cached)
            ca_tok += cached
            out_tok += int(u.get("output_tokens") or 0)
            rep_cost += float(u.get("cost_usd") or ev.get("cost_usd") or 0.0)
        if ev.get("type") == "error" or ev.get("error"):
            err = str(ev.get("message") or ev.get("error") or err)
    last_text = last_msg_path.read_text(encoding="utf-8", errors="replace").strip() if last_msg_path.is_file() else ""
    return sid, err, last_text or stdout_text, in_tok, out_tok, ca_tok, rep_cost

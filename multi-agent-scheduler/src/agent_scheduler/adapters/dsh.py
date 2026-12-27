"""Adapter for the `dsh` CLI (native `--dump-config` discovery & minimal `--patch` selection)."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

import yaml

from ..monitor import StreamEvent, StreamMonitor, short_args_hash
from .base import (
    AgentCapabilities,
    ModelOption,
    RunRequest,
    RunResult,
    classify_error,
    first_meaningful_error,
    probe_cli_version,
    run_process_tree,
)


class _PermissiveLoader(yaml.SafeLoader):
    """Tolerate custom Cordis YAML tags like `!!js` returned by `dsh --dump-config`."""


_PermissiveLoader.add_multi_constructor("!", lambda loader, suffix, node: str(node.value))
_PermissiveLoader.add_multi_constructor("tag:yaml.org,2002:", lambda loader, suffix, node: str(node.value))


class DshAdapter:
    name = "dsh"

    def __init__(self, *, user_home: Path | None = None, profile: str = "headless") -> None:
        self._user_home = user_home or Path.home()
        self._profile = profile or "headless"

    def capabilities(self) -> AgentCapabilities:
        return AgentCapabilities(
            supports_stream_events=True,
            skills_dir=".agents/skills",
            extra_settings=({"key": "profile", "label": "运行 Profile", "default": "headless", "placeholder": "headless"},),
        )

    def resolve_binary(self, override: str = "") -> str:
        if override and Path(override).is_file():
            return override
        for n in (("dsh.cmd", "dsh") if sys.platform == "win32" else ("dsh",)):
            found = shutil.which(n)
            if found:
                return found
        return ""

    def probe(self, binary_override: str = "") -> dict[str, Any]:
        binary = self.resolve_binary(binary_override)
        return {"agent": self.name, "available": bool(binary), "binary": binary, "profile": self._profile}

    def version(self, binary_override: str = "") -> str:
        return probe_cli_version(self.resolve_binary(binary_override), cwd=self._user_home)

    def contract_check(self, binary_override: str = "") -> dict[str, Any]:
        binary = self.resolve_binary(binary_override)
        if not binary:
            return {"ok": False, "version": "", "models_count": 0, "error": "dsh binary not found"}
        ver = self.version(binary_override)
        mods = self.list_models(binary_override)
        return {"ok": len(mods) > 0, "version": ver, "models_count": len(mods), "error": "" if mods else "dsh --dump-config returned no models"}

    def _dump_entries(self, binary_override: str = "") -> list[dict[str, Any]]:
        binary = self.resolve_binary(binary_override)
        if not binary:
            return []
        rc, stdout, _, timed_out, _ = run_process_tree([binary, self._profile, "--dump-config"], cwd=self._user_home, timeout_seconds=15)
        if rc != 0 or timed_out or not stdout.strip():
            return []
        try:
            loaded = yaml.load(stdout, Loader=_PermissiveLoader)
            return [e for e in loaded if isinstance(e, dict)] if isinstance(loaded, list) else []
        except yaml.YAMLError:
            return []

    def _extract_provider_models(self, entries: list[dict[str, Any]]) -> list[tuple[str, ModelOption]]:
        found, seen = [], set()
        for entry in entries:
            if entry.get("id") != "llm-pi-ai":
                continue
            provs = (entry.get("config") or {}).get("providers") or {}
            if not isinstance(provs, dict):
                continue
            for prov_name, prov_cfg in provs.items():
                if not isinstance(prov_cfg, dict):
                    continue
                for mod in prov_cfg.get("models") or []:
                    if not isinstance(mod, dict):
                        continue
                    mid = str(mod.get("id") or "").strip()
                    if not mid or mid in seen:
                        continue
                    seen.add(mid)
                    eff_map = mod.get("reasoningEfforts")
                    efforts = tuple(("off" if k is False else str(k)) for k in eff_map.keys()) if isinstance(eff_map, dict) else ()
                    found.append((str(prov_name), ModelOption(id=mid, label=str(mod.get("name") or mid).strip(), efforts=efforts)))
        return found

    def list_models(self, binary_override: str = "") -> list[ModelOption]:
        return [opt for _, opt in self._extract_provider_models(self._dump_entries(binary_override))]

    def list_mcps(self, binary_override: str = "") -> list[str]:
        mcps: set[str] = set()
        for entry in self._dump_entries(binary_override):
            if entry.get("disabled") is True:
                continue
            cfg = entry.get("config")
            if isinstance(cfg, dict) and str(cfg.get("serverName") or "").strip():
                mcps.add(str(cfg["serverName"]).strip())
        return sorted(mcps)

    def _resolve_provider_for_model(self, model: str, binary_override: str = "") -> str:
        for prov_name, opt in self._extract_provider_models(self._dump_entries(binary_override)):
            if opt.id == model:
                return prov_name
        return ""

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
        step = int(ev["step"]) if isinstance(ev.get("step"), int) else 0
        etype = str(ev.get("type") or "").lower()
        if etype in ("tool_call", "tool_use"):
            tname = str(ev.get("tool") or ev.get("name") or "tool")
            return StreamEvent(kind="tool_call", step=step, tool=tname, args_hash=short_args_hash(ev.get("input") or ev.get("arguments") or ""))
        if etype in ("tool_result", "tool_error"):
            is_err = bool(etype == "tool_error" or ev.get("is_error") or ev.get("status") == "error" or ev.get("error"))
            return StreamEvent(kind="tool_result", step=step, is_error=is_err)
        if etype == "final":
            return StreamEvent(kind="error" if ev.get("error") else "final", step=step, detail=str(ev.get("error") or ""))
        if etype == "error":
            return StreamEvent(kind="error", step=step, detail=str(ev.get("message") or ev.get("error") or ""))
        return StreamEvent(kind="heartbeat", step=step)

    def run(self, req: RunRequest, binary_override: str = "") -> RunResult:
        binary = self.resolve_binary(binary_override)
        if not binary:
            return RunResult(ok=False, output_text="", session_id="", exit_code=127, elapsed_seconds=0.0, error_kind="cli_error", raw_error="dsh binary not found")

        cmd = [binary, "--profile", self._profile]
        if req.model:
            req.output_dir.mkdir(parents=True, exist_ok=True)
            prov = self._resolve_provider_for_model(req.model, binary_override)
            patch_cfg: dict[str, Any] = {"model": req.model}
            if prov:
                patch_cfg["provider"] = prov
            if req.effort:
                patch_cfg["reasoningEffort"] = req.effort
            patch_path = req.output_dir / "dsh-model-patch.json"
            patch_path.write_text(json.dumps([{"id": "agent-default-model", "config": patch_cfg}], ensure_ascii=False, indent=2), encoding="utf-8")
            cmd.extend(["--patch", str(patch_path)])
        cmd.extend(["--json", "--permission-mode", "danger-full-access", "-"])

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
        sid, saw_final, response_text, err_text, last_step, last_tool = _parse_stream(stdout)
        ok = (rc == 0) and (not timed_out) and (not mon.stop_reason) and (saw_final or not err_text)
        if not ok:
            if mon.stop_detail:
                raw_err = mon.stop_detail
            elif timed_out:
                step_hint = f" at step {last_step}" if last_step > 0 else ""
                tool_hint = f" ({last_tool})" if last_tool else ""
                raw_err = f"timed out after {elapsed:.0f}s{step_hint}{tool_hint}"
            else:
                raw_err = err_text or first_meaningful_error(stderr, stdout, f"dsh exit={rc}")
            return RunResult(
                ok=False, output_text=response_text, session_id=sid, exit_code=rc, elapsed_seconds=elapsed,
                error_kind=classify_error(raw_err, timed_out=timed_out, stop_reason=mon.stop_reason), raw_error=raw_err,
            )
        return RunResult(ok=True, output_text=response_text, session_id=sid, exit_code=0, elapsed_seconds=elapsed)


def _parse_stream(stdout_text: str) -> tuple[str, bool, str, str, int, str]:
    sid = final_text = err = last_tool = ""
    parts, saw_final, last_step = [], False, 0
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
        if ev.get("sessionId") or ev.get("session_id"):
            sid = str(ev.get("sessionId") or ev.get("session_id"))
        if isinstance(ev.get("step"), int) and ev["step"] > last_step:
            last_step = int(ev["step"])
        etype = str(ev.get("type") or "").lower()
        if etype in {"tool_call", "tool_use"} and (ev.get("tool") or ev.get("name")):
            last_tool = str(ev.get("tool") or ev.get("name")).strip()
        if etype == "final" and not ev.get("error"):
            saw_final, err = True, ""
        elif ev.get("error") and etype not in {"tool", "tool_result", "tool_error", "tool_call", "tool_use"}:
            err = str(ev.get("error"))
        elif etype == "error" and ev.get("message"):
            err = str(ev.get("message"))
        for k in ("text", "response", "content", "final_message"):
            val = ev.get(k)
            if isinstance(val, str) and val.strip():
                if etype == "final":
                    final_text = val
                else:
                    parts.append(val)
    return sid, saw_final, final_text or "\n".join(parts) or stdout_text, err, last_step, last_tool

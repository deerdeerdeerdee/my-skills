"""Zero-dependency stdlib thin client speaking JSON-RPC 2.0 to the global `web-gateway mcp` binary.

Business repos can embed or import this thin client so EVERY script on the machine
automatically runs the single global `uv tool` version of `agent-web-gateway` with <1ms IPC
overhead across batch loops and zero duplicated gateway engine code.
"""
from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Any, Callable


def _win_no_window_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


class WebGatewayClient:
    """Thread-safe persistent JSON-RPC 2.0 client over the single global `web-gateway` CLI binary."""

    def __init__(
        self,
        *,
        binary: str | None = None,
        state_dir: str | Path | None = None,
        caller_host: str = "python-client",
        rpc_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self._binary = binary
        self._state_dir = Path(state_dir) if state_dir else None
        self._caller_host = caller_host
        self._rpc_fn = rpc_fn
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._req_id = 0
        atexit.register(self.close)

    def _resolve_binary(self) -> str:
        if self._binary:
            return self._binary
        found = shutil.which("web-gateway") or shutil.which("wgate")
        if not found:
            raise RuntimeError("Global `web-gateway` CLI not found in PATH (install via `uv tool install`).")
        return found

    def _ensure_worker(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        exe = self._resolve_binary()
        cmd = [exe]
        if self._state_dir is not None:
            cmd.extend(["--state-dir", str(self._state_dir)])
        cmd.append("mcp")
        env = dict(os.environ)
        env.setdefault("WEB_GATEWAY_HOST", self._caller_host)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            **_win_no_window_kwargs(),
        )
        self._proc = proc
        # MCP initialize handshake
        self._send_raw(proc, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": self._caller_host, "version": "1.0"}})
        return proc

    def _send_raw(self, proc: subprocess.Popen[str], method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert proc.stdin is not None and proc.stdout is not None
        self._req_id += 1
        req = {"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params}
        proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("web-gateway MCP worker exited unexpectedly")
        return json.loads(line)

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._rpc_fn is not None:
            return self._rpc_fn(tool_name, arguments)
        last_err = ""
        with self._lock:
            for attempt in range(2):
                try:
                    proc = self._ensure_worker()
                    resp = self._send_raw(proc, "tools/call", {"name": tool_name, "arguments": arguments})
                    result = resp.get("result") or {}
                    content = result.get("content") or []
                    text = content[0].get("text", "{}") if content and isinstance(content[0], dict) else "{}"
                    parsed = json.loads(text)
                    return parsed if isinstance(parsed, dict) else {"ok": False, "items": [], "urls": [], "markdown": "", "contacts": {}, "error": "invalid tool payload"}
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc)
                    self._terminate_unlocked()
                    if attempt == 1:
                        break
        return {
            "ok": False,
            "provider_used": "",
            "cache_hit": False,
            "items": [],
            "urls": [],
            "markdown": "",
            "contacts": {},
            "error": f"web_gateway_rpc_unavailable: {last_err or 'failed'}",
        }

    def _terminate_unlocked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
        try:
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            self._terminate_unlocked()

    def web_search(self, query: str = "", **kwargs: Any) -> dict[str, Any]:
        args = {"query": query, **{k: v for k, v in kwargs.items() if v is not None}}
        return self.call_tool("gw_search", args)

    def web_fetch(self, url: str = "", **kwargs: Any) -> dict[str, Any]:
        args = {"url": url, **{k: v for k, v in kwargs.items() if v is not None}}
        return self.call_tool("gw_fetch", args)

    def web_map(self, url: str, **kwargs: Any) -> dict[str, Any]:
        args = {"url": url, **{k: v for k, v in kwargs.items() if v is not None}}
        return self.call_tool("gw_map", args)

    def web_maps_search(self, query: str, **kwargs: Any) -> dict[str, Any]:
        args = {"query": query, **{k: v for k, v in kwargs.items() if v is not None}}
        return self.call_tool("gw_maps_search", args)

    def web_quota_status(self, *, month_utc: str | None = None) -> dict[str, Any]:
        args = {"month_utc": month_utc} if month_utc else {}
        return self.call_tool("gw_quota_status", args)

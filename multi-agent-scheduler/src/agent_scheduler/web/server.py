"""Localhost token-gated HTTP server for the Web console (direct atomic YAML read/write)."""
from __future__ import annotations

import json
import secrets
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..adapters import build_adapters
from ..doctor import run_doctor
from ..pipeline import run_task
from ..schema import (
    ConfigConflictError,
    ConfigError,
    SUPPORTED_AGENTS,
    load_machine_config,
    load_repo_config,
    save_machine_config,
    save_repo_config,
)
from ..store import SchedulerStore

_INDEX_HTML = Path(__file__).parent / "index.html"


def create_server(
    *,
    home_dir: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8787,
    token: str | None = None,
) -> tuple[ThreadingHTTPServer, str]:
    auth_token = token or secrets.token_urlsafe(20)
    shutdown_flag = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, payload: dict[str, Any], code: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, html: str) -> None:
            raw = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            hdr = self.headers.get("X-Scheduler-Token") or ""
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            qtok = (qs.get("token") or [""])[0]
            return secrets.compare_digest(hdr or qtok, auth_token)

        def _read_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def _resolve_repo_path(self, repo_id: str) -> Path:
            m_cfg = load_machine_config(home_dir).data
            meta = (m_cfg.get("repos") or {}).get(repo_id)
            if not isinstance(meta, dict) or not meta.get("path"):
                raise KeyError(f"Unknown repo_id: {repo_id}")
            return Path(str(meta["path"])).expanduser().resolve()

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            path = parsed.path

            if path == "/" or path == "/index.html":
                if not self._check_auth():
                    self._send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                    return
                html = _INDEX_HTML.read_text(encoding="utf-8").replace("__AUTH_TOKEN__", auth_token)
                self._send_html(html)
                return

            if not self._check_auth():
                self._send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                return

            try:
                if path == "/api/state":
                    m_loaded = load_machine_config(home_dir)
                    store = SchedulerStore(home_dir)
                    repos = m_loaded.data.get("repos") or {}
                    repo_id = (qs.get("repo") or [next(iter(repos.keys()), "")])[0]
                    repo_cfg_obj: dict[str, Any] | None = None
                    repo_mtime = 0.0
                    if repo_id and repo_id in repos:
                        r_loaded = load_repo_config(self._resolve_repo_path(repo_id))
                        repo_cfg_obj = r_loaded.data
                        repo_mtime = r_loaded.mtime
                    self._send_json(
                        {
                            "ok": True,
                            "machine": m_loaded.data,
                            "machine_mtime": m_loaded.mtime,
                            "repo_id": repo_id,
                            "repo": repo_cfg_obj,
                            "repo_mtime": repo_mtime,
                            "runs": store.list_runs(repo_id=repo_id, limit=40),
                            "oneshots": store.list_oneshots(repo_id=repo_id, include_finished=True),
                        }
                    )
                elif path == "/api/models":
                    m_cfg = load_machine_config(home_dir).data
                    adapters = build_adapters(m_cfg)
                    models = {
                        ag: [m.to_dict() for m in adapters[ag].list_models(str(((m_cfg.get("agents") or {}).get(ag) or {}).get("binary") or ""))]
                        for ag in SUPPORTED_AGENTS
                    }
                    self._send_json({"ok": True, "models": models})
                elif path == "/api/doctor":
                    repo_id = (qs.get("repo") or [""])[0]
                    rpath = self._resolve_repo_path(repo_id) if repo_id else None
                    self._send_json(run_doctor(home_dir=home_dir, repo_root=rpath))
                elif path.startswith("/api/runs/"):
                    rid = urllib.parse.unquote(path.split("/api/runs/", 1)[1])
                    rec = SchedulerStore(home_dir).inspect_run(rid)
                    if not rec:
                        self._send_json({"ok": False, "error": "Not found"}, 404)
                    else:
                        self._send_json({"ok": True, "run": rec})
                else:
                    self._send_json({"ok": False, "error": "Not found"}, 404)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)

        def do_POST(self) -> None:
            if not self._check_auth():
                self._send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                return
            path = urllib.parse.urlparse(self.path).path
            try:
                body = self._read_body()
                if path == "/api/repo/save":
                    rpath = self._resolve_repo_path(str(body["repo_id"]))
                    saved = save_repo_config(rpath, body["config"], expected_mtime=body.get("expected_mtime"))
                    self._send_json({"ok": True, "repo_mtime": saved.mtime, "path": str(saved.path)})
                elif path == "/api/machine/save":
                    saved = save_machine_config(body["config"], home_dir, expected_mtime=body.get("expected_mtime"))
                    self._send_json({"ok": True, "machine_mtime": saved.mtime, "path": str(saved.path)})
                elif path == "/api/task/run":
                    rpath = self._resolve_repo_path(str(body["repo_id"]))
                    tid = str(body["task_id"])
                    threading.Thread(
                        target=run_task,
                        kwargs={"repo_root": rpath, "task_id": tid, "home_dir": home_dir, "trigger_kind": "manual"},
                        daemon=True,
                    ).start()
                    self._send_json({"ok": True, "status": "started", "task_id": tid})
                elif path == "/api/oneshot/cancel":
                    ok = SchedulerStore(home_dir).update_oneshot_status(str(body["job_id"]), "cancelled")
                    self._send_json({"ok": ok})
                elif path == "/api/shutdown":
                    self._send_json({"ok": True, "status": "shutting_down"})
                    shutdown_flag.set()
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                else:
                    self._send_json({"ok": False, "error": "Not found"}, 404)
            except ConfigConflictError as exc:
                self._send_json({"ok": False, "error": str(exc), "conflict": True}, 409)
            except (ConfigError, KeyError, ValueError) as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 500)

    class ReusableServer(ThreadingHTTPServer):
        allow_reuse_address = False

    server = ReusableServer((host, port), Handler)
    return server, auth_token


def serve_console(
    *,
    home_dir: str | Path | None = None,
    host: str | None = None,
    port: int | None = None,
    open_browser: bool = True,
) -> None:
    m_cfg = load_machine_config(home_dir).data
    rt = m_cfg.get("runtime") or {}
    bind_host = host or str(rt.get("ui_host") or "127.0.0.1")
    bind_port = int(port or rt.get("ui_port") or 8787)
    server, token = create_server(home_dir=home_dir, host=bind_host, port=bind_port)
    url = f"http://{bind_host}:{server.server_address[1]}/?token={token}"
    print(f"Agent Scheduler Console: {url}", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

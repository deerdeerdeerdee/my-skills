"""Localhost token-gated HTTP server for the Web console (direct atomic YAML read/write)."""
from __future__ import annotations

import json
import secrets
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..adapters import build_adapters
from ..cron import next_run_utc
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
from ..store import SchedulerStore, to_utc_iso, utc_now

_WEB_DIR = Path(__file__).parent
_INDEX_HTML = _WEB_DIR / "index.html"
_ASSETS_DIR = _WEB_DIR / "assets"
_MIME = {".css": "text/css; charset=utf-8", ".js": "application/javascript; charset=utf-8", ".svg": "image/svg+xml"}


class _ModelCache:
    """Thread-safe TTL cache for live 4-agent capability, model, and version probes."""

    def __init__(self, ttl_seconds: int = 300) -> None:
        self._ttl, self._lock, self._data, self._at_mono, self._at_iso, self._loading = ttl_seconds, threading.Lock(), None, 0.0, "", False

    def peek(self) -> dict[str, Any] | None:
        with self._lock:
            return None if self._data is None else {"agents": self._data, "cached_at_utc": self._at_iso, "stale": (time.monotonic() - self._at_mono) > self._ttl, "loading": self._loading}

    def get_or_refresh(self, home_dir: str | Path | None, *, force: bool = False) -> dict[str, Any]:
        with self._lock:
            if not force and self._data is not None and (time.monotonic() - self._at_mono) <= self._ttl:
                return {"agents": self._data, "cached_at_utc": self._at_iso, "stale": False, "loading": False}
            self._loading = True
        try:
            m_cfg = load_machine_config(home_dir).data
            store, adapters, agents_cfg, catalog = SchedulerStore(home_dir), build_adapters(m_cfg), m_cfg.get("agents") or {}, {}
            for ag in SUPPORTED_AGENTS:
                acfg = agents_cfg.get(ag) or {}
                bov = str(acfg.get("binary") or "").strip()
                ad = adapters[ag]
                probe = ad.probe(bov)
                avail = bool(probe.get("available"))
                mods = [m.to_dict() for m in ad.list_models(bov)] if avail else []
                ver = ad.version(bov) if (avail and hasattr(ad, "version")) else ""
                ver_changed = False
                if avail and ver:
                    ver_changed = store.record_agent_version(ag, ver, str(probe.get("binary") or ""), contract_ok=len(mods) > 0, contract_error="" if mods else "empty model list")
                catalog[ag] = {
                    "enabled": acfg.get("enabled", True) is not False, "available": avail, "binary": probe.get("binary", ""),
                    "version": ver, "version_changed": ver_changed,
                    "max_concurrency": int(acfg.get("max_concurrency") or 4),
                    "capabilities": ad.capabilities().to_dict() if hasattr(ad, "capabilities") else {},
                    "mcps": ad.list_mcps(bov) if avail else [],
                    "models": mods,
                }
            now_iso = to_utc_iso()
            with self._lock:
                self._data, self._at_mono, self._at_iso, self._loading = catalog, time.monotonic(), now_iso, False
            return {"agents": catalog, "cached_at_utc": now_iso, "stale": False, "loading": False}
        except Exception:
            with self._lock:
                self._loading = False
            raise


def _prompt_ref(task: dict[str, Any]) -> tuple[str, str]:
    if str(task.get("prompt_file") or "").strip():
        return "file", str(task["prompt_file"]).strip()
    for st in task.get("steps") or []:
        if isinstance(st, dict) and str(st.get("prompt_file") or "").strip():
            return "file", str(st["prompt_file"]).strip()
        if isinstance(st, dict) and str(st.get("prompt") or "").strip():
            return "inline", str(st["prompt"])
    cmds = [str(st.get("cmd") or "").strip() for st in (task.get("steps") or []) if isinstance(st, dict) and st.get("cmd")]
    return ("shell", "\n".join(cmds)) if cmds else ("", "")


def _apply_repo_patch(cfg: dict[str, Any], op: str, payload: dict[str, Any]) -> dict[str, Any]:
    tasks, tiers = cfg.setdefault("tasks", []), cfg.setdefault("tiers", {})
    if op == "toggle_task":
        for t in tasks:
            if t.get("id") == str(payload["task_id"]):
                t["enabled"] = bool(payload["enabled"])
                return cfg
        raise KeyError(f"Task not found: {payload['task_id']}")
    if op == "update_task":
        allowed = {"name", "description", "category", "schedule", "schedule_label", "timezone", "tier", "escalate_tier", "timeout_seconds", "enabled", "workspace", "prompt_file"}
        for t in tasks:
            if t.get("id") == str(payload["task_id"]):
                for k, v in (payload.get("changes") or {}).items():
                    if k in allowed:
                        t.pop(k, None) if (k == "escalate_tier" and not v) else t.__setitem__(k, v)
                return cfg
        raise KeyError(f"Task not found: {payload['task_id']}")
    if op == "update_tier":
        tid = str(payload["tier_id"]).strip()
        if not tid:
            raise ValueError("tier_id is required")
        tiers[tid] = payload["tier"]
        return cfg
    if op == "delete_tier":
        tid = str(payload["tier_id"]).strip()
        in_use = [t["id"] for t in tasks if t.get("tier") == tid or t.get("escalate_tier") == tid]
        if in_use:
            raise ValueError(f"Tier '{tid}' is referenced by tasks: {', '.join(in_use[:5])}")
        tiers.pop(tid, None)
        return cfg
    if op == "update_defaults":
        defaults = cfg.setdefault("defaults", {})
        for k in ("workspace", "first_attempt_budget_ratio", "consecutive_failures_alert", "on_failure_cmd"):
            if k in payload:
                defaults[k] = payload[k]
        return cfg
    raise ValueError(f"Unknown patch op: {op}")


def create_server(
    *,
    home_dir: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8787,
    token: str | None = None,
    prewarm_models: bool = False,
) -> tuple[ThreadingHTTPServer, str]:
    auth_token, shutdown_flag, model_cache = token or secrets.token_urlsafe(20), threading.Event(), _ModelCache(300)
    if prewarm_models:
        threading.Thread(target=lambda: model_cache.get_or_refresh(home_dir, force=True), daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, raw: bytes, ctype: str, code: int = 200) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _json(self, payload: dict[str, Any], code: int = 200) -> None:
            self._send(json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", code)

        def _auth(self) -> bool:
            hdr = self.headers.get("X-Scheduler-Token") or ""
            qtok = (urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("token") or [""])[0]
            return secrets.compare_digest(hdr or qtok, auth_token)

        def _body(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(n).decode("utf-8") if n > 0 else "{}")
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def _repo_path(self, repo_id: str) -> Path:
            meta = (load_machine_config(home_dir).data.get("repos") or {}).get(repo_id)
            if not isinstance(meta, dict) or not meta.get("path"):
                raise KeyError(f"Unknown repo_id: {repo_id}")
            return Path(str(meta["path"])).expanduser().resolve()

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs, path = urllib.parse.parse_qs(parsed.query), parsed.path
            if path.startswith("/assets/"):
                asset = (_ASSETS_DIR / Path(path.removeprefix("/assets/")).name).resolve()
                if asset.is_file() and asset.is_relative_to(_ASSETS_DIR.resolve()) and asset.suffix in _MIME:
                    return self._send(asset.read_bytes(), _MIME[asset.suffix])
                return self._json({"ok": False, "error": "Asset not found"}, 404)
            if not self._auth():
                return self._json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
            if path in ("/", "/index.html"):
                return self._send(_INDEX_HTML.read_text(encoding="utf-8").replace("__AUTH_TOKEN__", auth_token).encode("utf-8"), "text/html; charset=utf-8")
            try:
                if path == "/api/state":
                    m_loaded, store, now = load_machine_config(home_dir), SchedulerStore(home_dir), utc_now()
                    repos = m_loaded.data.get("repos") or {}
                    repo_id = (qs.get("repo") or [next(iter(repos.keys()), "")])[0]
                    repo_cfg_obj, repo_mtime, task_meta = None, 0.0, {}
                    if repo_id and repo_id in repos:
                        r_loaded = load_repo_config(self._repo_path(repo_id))
                        repo_cfg_obj, repo_mtime = r_loaded.data, r_loaded.mtime
                        def_tz = str((repo_cfg_obj.get("project") or {}).get("timezone") or "UTC")
                        latest = store.latest_run_by_task(repo_id)
                        for t in repo_cfg_obj.get("tasks") or []:
                            tid, sched = str(t.get("id") or ""), str(t.get("schedule") or "")
                            pkind, pref = _prompt_ref(t)
                            task_meta[tid] = {
                                "next_run_utc": next_run_utc(sched, str(t.get("timezone") or def_tz), after_utc=now) if (sched and t.get("enabled", True) is not False) else "",
                                "last_run": latest.get(tid), "prompt_kind": pkind, "prompt_ref": pref if pkind == "file" else "",
                            }
                    locks = store.list_locks(now_utc=now)
                    agent_busy = {ag: 0 for ag in SUPPORTED_AGENTS}
                    for lk in locks:
                        parts = str(lk.get("lock_name") or "").split(":")
                        if len(parts) >= 2 and parts[0] == "agent" and parts[1] in agent_busy:
                            agent_busy[parts[1]] += 1
                    adapters = build_adapters(m_loaded.data)
                    agent_caps = {ag: adapters[ag].capabilities().to_dict() for ag in SUPPORTED_AGENTS}
                    self._json({
                        "ok": True, "server_now_utc": to_utc_iso(now), "machine": m_loaded.data, "machine_mtime": m_loaded.mtime,
                        "repo_id": repo_id, "repo": repo_cfg_obj, "repo_mtime": repo_mtime, "task_meta": task_meta,
                        "locks": locks, "agent_busy": agent_busy, "agent_caps": agent_caps,
                        "breakers": store.list_breakers(now_utc=now), "versions": store.list_agent_versions(),
                        "runs": store.list_runs(repo_id=repo_id, limit=30),
                        "oneshots": store.list_oneshots(repo_id=repo_id, include_finished=True), "models_cache": model_cache.peek(),
                    })
                elif path == "/api/runs":
                    store = SchedulerStore(home_dir)
                    res = store.list_runs_paginated(
                        repo_id=(qs.get("repo") or [""])[0],
                        task_id=(qs.get("task") or [""])[0],
                        status=(qs.get("status") or [""])[0],
                        trigger_kind=(qs.get("trigger") or [""])[0],
                        query=(qs.get("q") or [""])[0],
                        page=int((qs.get("page") or ["1"])[0] or 1),
                        page_size=int((qs.get("page_size") or ["25"])[0] or 25),
                    )
                    self._json({"ok": True, **res})
                elif path == "/api/models":
                    snap = model_cache.get_or_refresh(home_dir, force=(qs.get("refresh") or ["0"])[0] in ("1", "true", "yes"))
                    self._json({"ok": True, "models": {ag: info["models"] for ag, info in snap["agents"].items()}, "agents": snap["agents"], "cached_at_utc": snap["cached_at_utc"]})
                elif path == "/api/prompt":
                    rpath = self._repo_path((qs.get("repo") or [""])[0])
                    task = next((t for t in (load_repo_config(rpath).data.get("tasks") or []) if t.get("id") == (qs.get("task") or [""])[0]), None)
                    if not isinstance(task, dict):
                        return self._json({"ok": False, "error": "Task not found"}, 404)
                    pkind, pref = _prompt_ref(task)
                    if pkind == "file":
                        full = (rpath / pref).resolve()
                        if not full.is_relative_to(rpath) or not full.is_file():
                            return self._json({"ok": False, "error": f"Prompt file unavailable: {pref}"}, 404)
                        return self._json({"ok": True, "kind": "file", "path": pref, "content": full.read_text(encoding="utf-8-sig", errors="replace")[:32000]})
                    self._json({"ok": True, "kind": pkind or "none", "path": "", "content": pref})
                elif path == "/api/doctor":
                    rid = (qs.get("repo") or [""])[0]
                    self._json(run_doctor(home_dir=home_dir, repo_root=self._repo_path(rid) if rid else None))
                elif path.startswith("/api/runs/"):
                    rec = SchedulerStore(home_dir).inspect_run(urllib.parse.unquote(path.split("/api/runs/", 1)[1]))
                    if not rec:
                        return self._json({"ok": False, "error": "Not found"}, 404)
                    op = str(rec.get("output_path") or "")
                    rec["output_preview"] = Path(op).read_text(encoding="utf-8-sig", errors="replace")[:16000] if (op and Path(op).is_file()) else ""
                    self._json({"ok": True, "run": rec})
                else:
                    self._json({"ok": False, "error": "Not found"}, 404)
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 400)

        def do_POST(self) -> None:
            if not self._auth():
                return self._json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
            path = urllib.parse.urlparse(self.path).path
            try:
                body = self._body()
                if path == "/api/repo/save":
                    saved = save_repo_config(self._repo_path(str(body["repo_id"])), body["config"], expected_mtime=body.get("expected_mtime"))
                    self._json({"ok": True, "repo_mtime": saved.mtime, "path": str(saved.path)})
                elif path == "/api/repo/patch":
                    rpath = self._repo_path(str(body["repo_id"]))
                    loaded = load_repo_config(rpath)
                    exp = body.get("expected_mtime")
                    if exp is not None and abs(loaded.mtime - float(exp)) > 1e-4:
                        raise ConfigConflictError("Config file changed on disk; refresh before saving.")
                    saved = save_repo_config(rpath, _apply_repo_patch(loaded.data, str(body["op"]), body.get("payload") or {}), expected_mtime=loaded.mtime)
                    self._json({"ok": True, "repo_mtime": saved.mtime, "repo": saved.data, "path": str(saved.path)})
                elif path == "/api/machine/save":
                    saved = save_machine_config(body["config"], home_dir, expected_mtime=body.get("expected_mtime"))
                    self._json({"ok": True, "machine_mtime": saved.mtime, "path": str(saved.path)})
                elif path == "/api/breakers/reset":
                    cnt = SchedulerStore(home_dir).reset_breaker(str(body.get("target_key") or ""))
                    self._json({"ok": True, "cleared": cnt})
                elif path == "/api/agent/check":
                    m_cfg, store = load_machine_config(home_dir).data, SchedulerStore(home_dir)
                    adapters, agents_cfg = build_adapters(m_cfg), m_cfg.get("agents") or {}
                    targets = [str(body["agent"])] if body.get("agent") in SUPPORTED_AGENTS else list(SUPPORTED_AGENTS)
                    results: dict[str, Any] = {}
                    for ag in targets:
                        bov = str((agents_cfg.get(ag) or {}).get("binary") or "").strip()
                        chk = adapters[ag].contract_check(bov)
                        store.record_agent_version(ag, str(chk.get("version") or ""), adapters[ag].resolve_binary(bov), contract_ok=bool(chk.get("ok")), contract_error=str(chk.get("error") or ""))
                        results[ag] = chk
                    self._json({"ok": True, "results": results, "versions": store.list_agent_versions()})
                elif path == "/api/task/run":
                    rpath, tid = self._repo_path(str(body["repo_id"])), str(body["task_id"])
                    threading.Thread(target=run_task, kwargs={"repo_root": rpath, "task_id": tid, "home_dir": home_dir, "trigger_kind": "manual"}, daemon=True).start()
                    self._json({"ok": True, "status": "started", "task_id": tid})
                elif path == "/api/oneshot/cancel":
                    self._json({"ok": SchedulerStore(home_dir).update_oneshot_status(str(body["job_id"]), "cancelled")})
                elif path == "/api/shutdown":
                    self._json({"ok": True, "status": "shutting_down"})
                    shutdown_flag.set()
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                else:
                    self._json({"ok": False, "error": "Not found"}, 404)
            except ConfigConflictError as exc:
                self._json({"ok": False, "error": str(exc), "conflict": True}, 409)
            except (ConfigError, KeyError, ValueError) as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)

    class ReusableServer(ThreadingHTTPServer):
        allow_reuse_address = False

    return ReusableServer((host, port), Handler), auth_token


def serve_console(
    *,
    home_dir: str | Path | None = None,
    host: str | None = None,
    port: int | None = None,
    open_browser: bool = True,
) -> None:
    rt = (load_machine_config(home_dir).data.get("runtime") or {})
    bind_host, bind_port = host or str(rt.get("ui_host") or "127.0.0.1"), int(port or rt.get("ui_port") or 8787)
    server, token = create_server(home_dir=home_dir, host=bind_host, port=bind_port, prewarm_models=True)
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

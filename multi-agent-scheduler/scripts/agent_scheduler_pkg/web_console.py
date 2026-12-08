"""Zero-dependency local HTTP console server (127.0.0.1 + session token) for multi-agent-scheduler."""
from __future__ import annotations

import copy
from functools import partial
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import socket
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse
import webbrowser

from .config_store import (
    load_global_config,
    list_config_snapshots,
    normalize_agy_model_name,
    register_repo,
    resolve_global_dir,
    rollback_global_config,
    save_global_config,
    set_canary_task,
    set_global_mode,
    set_task_route,
    unregister_repo,
)
from .quality_gate import build_profile_scorecard, list_audit_runs, record_l3_spot_audit
from .repo_adapter import (
    add_repo_task,
    edit_repo_task,
    inspect_repo,
    retire_repo_task,
    set_repo_paused,
    toggle_repo_task,
    trigger_repo_task,
)
from .runner_engine import (
    get_provider_health,
    list_active_provider_slots,
    record_provider_outcome,
    reset_provider_health,
    reset_task_breaker,
    set_provider_manual_status,
)

DEFAULT_PORT = 8787
MAX_PORT_SCAN = 20

TOKEN_GATE_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Agent Scheduler · 访问口令验证</title>
<style>
  body { margin:0; font-family:"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; background:#f7f6f2; color:#18181b; display:grid; place-items:center; min-height:100vh; }
  .gate { background:#fff; border:1px solid #e5e3dc; border-radius:12px; padding:28px; width:min(420px,92vw); box-shadow:0 2px 12px rgba(24,24,27,.06); }
  h1 { margin:0 0 8px; font-size:18px; font-weight:600; }
  p { margin:0 0 18px; font-size:13px; color:#57534e; line-height:1.5; }
  input { width:100%; box-sizing:border-box; padding:10px 12px; border:1px solid #d6d3cb; border-radius:8px; font-family:monospace; font-size:13px; margin-bottom:12px; }
  button { width:100%; padding:10px 14px; border:0; border-radius:8px; background:#0f766e; color:#fff; font-weight:600; cursor:pointer; }
  button:hover { background:#115e59; }
</style>
</head>
<body>
  <form class="gate" method="get" action="/">
    <h1>需要本地控制台访问令牌</h1>
    <p>为保护本机多 Agent 配置安全，请粘贴终端启动时显示的一次性 <code>token</code>。</p>
    <input type="password" name="token" placeholder="粘贴 session token..." autocomplete="off" required>
    <button type="submit">进入控制台</button>
  </form>
</body>
</html>
"""


def _read_console_template() -> str:
    html_path = Path(__file__).with_name("console_ui.html")
    return html_path.read_text(encoding="utf-8")


def _default_discover_dsh(dsh_home: Path | None = None) -> dict[str, Any]:
    import scheduler_ctl

    return scheduler_ctl.discover_dsh_providers(dsh_home=dsh_home)


def _configured_model(global_cfg: dict[str, Any], runner: str, fallback: str) -> str:
    profiles = global_cfg.get("profiles") or {}
    prim = str(global_cfg.get("single_primary_profile") or "all-agy")
    order = ([prim] if prim in profiles else []) + [k for k in profiles if k != prim]
    for only_enabled in (True, False):
        for pname in order:
            for tgt in (profiles.get(pname) or {}).get("targets") or []:
                if not isinstance(tgt, dict) or str(tgt.get("agent") or "").lower() != runner:
                    continue
                if only_enabled and not tgt.get("enabled", True):
                    continue
                mod = str(tgt.get("model") or "").strip()
                if mod:
                    return mod
    return fallback


CHEAP_SMOKE_MODELS: dict[str, str] = {
    "agy": "gemini-4-hydrogen",
    "claude": "haiku",
    "dsh": "deepseek-v4.1-flash",
    "codex": "gpt-6.1-sol",
}


def _pick_cheap_smoke_model(runner: str, provider: str, global_cfg: dict[str, Any]) -> str:
    key = (runner or "").strip().lower()
    if key == "agy":
        return "gemini-4-hydrogen"
    if key == "claude":
        return "haiku"
    if key == "dsh":
        return "deepseek-flash" if provider == "deepseek-official" else "deepseek-v4.1-flash"
    return CHEAP_SMOKE_MODELS.get(key) or _configured_model(global_cfg, key, "")


def _default_smoke_probe(runner: str, provider: str, global_cfg: dict[str, Any]) -> dict[str, Any]:
    import tempfile
    import scheduler_ctl

    t0 = time.monotonic()
    binary = scheduler_ctl.resolve_runner_binary(runner)
    if not binary:
        return {"ok": False, "runner": runner, "provider": provider, "model": "", "elapsed_sec": 0.0, "error": f"binary not found: {runner}"}

    prompt = "Reply with the exact single word: OK"
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        try:
            if runner == "dsh" and provider:
                dsh_model = _pick_cheap_smoke_model("dsh", provider, global_cfg)
                prof = {"profile": "headless", "default_model": dsh_model, "default_effort": "low"}
                overlay, _ = scheduler_ctl._build_dsh_overlay_patch(
                    tmp_dir,
                    profile="headless",
                    provider=provider,
                    model=dsh_model,
                    reasoning_effort="low",
                )
                cmd, stdin_text, hint = scheduler_ctl.build_runner_invocation(
                    "dsh", binary, prompt, tmp_dir, 35, profile_cfg=prof, overlay_path=overlay
                )
                proc = scheduler_ctl._default_subprocess_runner(cmd, stdin_text, tmp_dir, 35)
                parsed = scheduler_ctl._parse_runner_output("dsh", proc, default_hint=hint)
                return {
                    "ok": bool(parsed.get("ok")),
                    "runner": "dsh",
                    "provider": provider,
                    "model": dsh_model,
                    "elapsed_sec": round(time.monotonic() - t0, 2),
                    "error": str(parsed.get("error") or ""),
                }

            if runner == "agy":
                raw_mod = _pick_cheap_smoke_model("agy", provider, global_cfg)
                norm_mod = normalize_agy_model_name(raw_mod, "low")
                prof = {"mode": "accept-edits", "model": norm_mod, "effort": "low", "skip_permissions": True}
                cmd, stdin_text, hint = scheduler_ctl.build_runner_invocation(
                    "agy", binary, prompt, tmp_dir, 45, profile_cfg=prof
                )
                proc = scheduler_ctl._default_subprocess_runner(cmd, stdin_text, tmp_dir, 45)
                parsed = scheduler_ctl._parse_runner_output("agy", proc, default_hint=hint)
                return {
                    "ok": bool(parsed.get("ok")),
                    "runner": "agy",
                    "provider": provider or "native",
                    "model": norm_mod,
                    "elapsed_sec": round(time.monotonic() - t0, 2),
                    "error": str(parsed.get("error") or ""),
                }

            if runner == "claude":
                c_mod = _pick_cheap_smoke_model("claude", provider, global_cfg)
                prof = {
                    "model": c_mod,
                    "effort": "low",
                    "permission_mode": "bypassPermissions",
                    "allowed_tools": "Read",
                }
                cmd, stdin_text, hint = scheduler_ctl.build_runner_invocation(
                    "claude", binary, prompt, tmp_dir, 60, profile_cfg=prof
                )
                proc = scheduler_ctl._default_subprocess_runner(cmd, stdin_text, tmp_dir, 60)
                parsed = scheduler_ctl._parse_runner_output("claude", proc, default_hint=hint)
                return {
                    "ok": bool(parsed.get("ok")),
                    "runner": "claude",
                    "provider": provider or "cc-switch",
                    "model": c_mod,
                    "elapsed_sec": round(time.monotonic() - t0, 2),
                    "error": str(parsed.get("error") or ""),
                }
        except Exception as exc:
            return {
                "ok": False,
                "runner": runner,
                "provider": provider or "default",
                "model": _pick_cheap_smoke_model(runner, provider, global_cfg),
                "elapsed_sec": round(time.monotonic() - t0, 2),
                "error": str(exc)[:300],
            }

        res = scheduler_ctl.smoke_test_runner(runner, repo_root=tmp_dir, state_dir=tmp_dir, timeout_seconds=45)
        return {
            "ok": bool(res.get("ok")),
            "runner": runner,
            "provider": provider or "default",
            "model": str(res.get("model") or ""),
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "error": str(res.get("error") or ""),
        }


def _sync_dsh_pool_into_global(
    global_dir: Path,
    *,
    dsh_home: Path | None = None,
    prune_missing: bool = True,
    actor: str = "web-ui",
) -> dict[str, Any]:
    import scheduler_ctl

    discovered = scheduler_ctl.discover_dsh_providers(dsh_home=dsh_home)
    disc_non_builtin = {k: v for k, v in discovered.items() if isinstance(v, dict) and not v.get("is_builtin")}
    cfg = load_global_config(global_dir, create_if_missing=True)
    pool = cfg.setdefault("provider_pools", {}).setdefault("dsh_default", {"auto_discover": True, "routes": []})
    old_routes = list(pool.get("routes") or [])

    new_routes: list[dict[str, Any]] = []
    seen: set[str] = set()
    removed: list[str] = []
    for rt in old_routes:
        if not isinstance(rt, dict):
            continue
        pname = str(rt.get("provider") or "").strip()
        if not pname or pname in seen:
            continue
        if pname == "deepseek-official" or pname in disc_non_builtin or not prune_missing:
            new_routes.append(copy.deepcopy(rt))
            seen.add(pname)
        else:
            removed.append(pname)

    added: list[str] = []
    for pname in sorted(disc_non_builtin):
        if pname not in seen:
            new_routes.append({"provider": pname, "enabled": True, "max_concurrency": 2, "priority": len(new_routes) + 1})
            seen.add(pname)
            added.append(pname)

    for idx, rt in enumerate(new_routes, 1):
        if int(rt.get("priority", 0)) != 99:
            rt["priority"] = idx

    pool["routes"] = new_routes
    save_res = save_global_config(global_dir, cfg, actor=actor, reason="provider:sync_dsh")
    drift = scheduler_ctl.inspect_dsh_profile_drift(dsh_home=dsh_home)
    return {
        "ok": True,
        "added": added,
        "removed": removed,
        "snapshot_id": save_res["snapshot_id"],
        "dsh_drift": drift,
    }


class ConsoleContext:
    """Dependency-injectable state & operation container for HTTP requests."""

    def __init__(
        self,
        global_dir: Path,
        token: str,
        *,
        smoke_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
        run_task_fn: Callable[..., dict[str, Any]] | None = None,
        discover_dsh_fn: Callable[[], dict[str, Any]] | None = None,
        discover_models_fn: Callable[[dict[str, Any], bool], dict[str, list[str]]] | None = None,
        dsh_home: Path | None = None,
    ) -> None:
        self.global_dir = global_dir
        self.token = token
        self.smoke_fn = smoke_fn or _default_smoke_probe
        self.run_task_fn = run_task_fn
        self.discover_dsh_fn = discover_dsh_fn or partial(_default_discover_dsh, dsh_home=dsh_home)
        self.discover_models_fn = discover_models_fn
        self.dsh_home = dsh_home
        self._models_cache: dict[str, list[str]] | None = None
        self._models_lock = threading.Lock()
        self._bg_probe_started = False
        self.server: ThreadingHTTPServer | None = None

    def get_available_models(
        self,
        dsh_disc: dict[str, Any],
        *,
        force_refresh: bool = False,
    ) -> dict[str, list[str]]:
        if self.discover_models_fn is not None:
            models = self.discover_models_fn(dsh_disc, force_refresh)
            with self._models_lock:
                self._models_cache = copy.deepcopy(models)
            return models

        import scheduler_ctl

        if force_refresh:
            models = scheduler_ctl.discover_available_models(dsh_discovered=dsh_disc, probe_agy=True)
            with self._models_lock:
                self._models_cache = copy.deepcopy(models)
            return models

        with self._models_lock:
            if self._models_cache is not None:
                return copy.deepcopy(self._models_cache)
            fast = scheduler_ctl.discover_available_models(dsh_discovered=dsh_disc, probe_agy=False)
            self._models_cache = copy.deepcopy(fast)
            if not self._bg_probe_started:
                self._bg_probe_started = True

                def _bg() -> None:
                    try:
                        live = scheduler_ctl.discover_available_models(dsh_discovered=dsh_disc, probe_agy=True)
                        with self._models_lock:
                            self._models_cache = copy.deepcopy(live)
                    except Exception:
                        pass

                threading.Thread(target=_bg, daemon=True).start()
            return fast

    def build_state_payload(self, selected_slug: str = "") -> dict[str, Any]:
        import scheduler_ctl

        cfg = load_global_config(self.global_dir, create_if_missing=False)
        repos = cfg.get("repos") or {}
        chosen_slug = selected_slug if selected_slug in repos else (next(iter(repos), "") if repos else "")
        repo_snap = inspect_repo(repos[chosen_slug], cfg, self.global_dir) if chosen_slug else None
        try:
            dsh_disc = self.discover_dsh_fn()
        except Exception:
            dsh_disc = {}
        try:
            dsh_drift = scheduler_ctl.inspect_dsh_profile_drift(dsh_home=self.dsh_home)
        except Exception:
            dsh_drift = {"profiles_found": [], "in_sync": True, "drifted_providers": [], "missing_in": {}}
        return {
            "ok": True,
            "global_dir": str(self.global_dir),
            "global_config": cfg,
            "provider_health": get_provider_health(self.global_dir),
            "active_slots": list_active_provider_slots(self.global_dir),
            "dsh_discovered": dsh_disc,
            "dsh_drift": dsh_drift,
            "available_models": self.get_available_models(dsh_disc, force_refresh=False),
            "repos": repos,
            "selected_repo": chosen_slug,
            "repo_snapshot": repo_snap,
            "scorecard": build_profile_scorecard(self.global_dir, repo_slug=chosen_slug, days=7),
            "audit_runs": list_audit_runs(self.global_dir, repo_slug=chosen_slug, limit=40),
            "snapshots": list_config_snapshots(self.global_dir)[:15],
        }


def _make_handler(ctx: ConsoleContext):
    class ConsoleHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, status: int, html: str) -> None:
            body = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_api_token(self, query: dict[str, list[str]]) -> bool:
            hdr = (self.headers.get("X-Scheduler-Token") or "").strip()
            q_tok = (query.get("token") or [""])[0].strip()
            cand = hdr or q_tok
            return bool(cand) and hmac.compare_digest(cand, ctx.token)

        def _read_json_body(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 2_000_000)).decode("utf-8", errors="replace")
            obj = json.loads(raw) if raw.strip() else {}
            if not isinstance(obj, dict):
                raise ValueError("JSON body must be an object")
            return obj

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            if parsed.path in {"/", "/index.html"}:
                q_tok = (query.get("token") or [""])[0].strip()
                if not q_tok or not hmac.compare_digest(q_tok, ctx.token):
                    self._send_html(200, TOKEN_GATE_HTML)
                    return
                tpl = _read_console_template().replace(
                    "<!--ASCHED_TOKEN_META-->",
                    f'<meta name="asched-token" content="{ctx.token}">',
                )
                self._send_html(200, tpl)
                return

            if parsed.path.startswith("/api/"):
                if not self._check_api_token(query):
                    self._send_json(403, {"ok": False, "error": "Invalid or missing session token"})
                    return
                if parsed.path == "/api/state":
                    slug = (query.get("repo") or [""])[0].strip()
                    self._send_json(200, ctx.build_state_payload(slug))
                    return
                self._send_json(404, {"ok": False, "error": f"Unknown API endpoint: {parsed.path}"})
                return

            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            if not parsed.path.startswith("/api/"):
                self._send_json(404, {"ok": False, "error": "Not found"})
                return
            if not self._check_api_token(query):
                self._send_json(403, {"ok": False, "error": "Invalid or missing session token"})
                return
            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"Bad request JSON: {exc}"})
                return

            try:
                status, payload = self._dispatch_post(parsed.path, body)
            except ValueError as exc:
                status, payload = 400, {"ok": False, "error": str(exc)}
            except Exception as exc:
                status, payload = 500, {"ok": False, "error": str(exc)}
            self._send_json(status, payload)

        def _dispatch_post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            gdir = ctx.global_dir
            if path == "/api/mode":
                return 200, set_global_mode(
                    gdir,
                    str(body.get("mode") or ""),
                    primary_profile=str(body.get("primary_profile") or ""),
                    actor="web-ui",
                )

            if path == "/api/rollback":
                res = rollback_global_config(gdir, str(body.get("snapshot_id") or ""), actor="web-ui")
                return (200 if res.get("ok") else 400), res

            if path == "/api/repo/register":
                res = register_repo(
                    gdir,
                    str(body.get("path") or ""),
                    slug=str(body.get("slug") or ""),
                    adapter=str(body.get("adapter") or "standard"),
                    state_rel=str(body.get("state_rel") or ""),
                    actor="web-ui",
                )
                return 200, res

            if path == "/api/repo/unregister":
                res = unregister_repo(gdir, str(body.get("slug") or ""), actor="web-ui")
                return (200 if res.get("ok") else 404), res

            if path == "/api/repo/pause":
                cfg = load_global_config(gdir)
                slug = str(body.get("repo") or "")
                meta = (cfg.get("repos") or {}).get(slug)
                if not meta:
                    return 404, {"ok": False, "error": f"Unknown repo: {slug}"}
                return 200, set_repo_paused(meta, bool(body.get("paused_all")))

            if path.startswith("/api/task/"):
                cfg = load_global_config(gdir, create_if_missing=True)
                slug = str(body.get("repo") or "")
                meta = (cfg.get("repos") or {}).get(slug)
                if not meta:
                    return 404, {"ok": False, "error": f"Unknown repo: {slug}"}
                tid = str(body.get("task_id") or "").strip()

                if path == "/api/task/toggle":
                    res = toggle_repo_task(meta, tid, bool(body.get("enabled")))
                    return (200 if res.get("ok") else 404), res
                if path == "/api/task/route":
                    out: dict[str, Any] = {"ok": True}
                    if "profile" in body or "escalation_profile" in body:
                        out = set_task_route(
                            gdir,
                            slug,
                            tid,
                            profile=str(body.get("profile") or ""),
                            escalation_profile=str(body.get("escalation_profile") or ""),
                            actor="web-ui",
                        )
                    if "in_canary" in body:
                        out = set_canary_task(gdir, slug, tid, in_canary=bool(body.get("in_canary")), actor="web-ui")
                    return 200, out
                if path == "/api/task/breaker/reset":
                    return 200, reset_task_breaker(gdir, slug, tid)
                if path == "/api/task/add":
                    res = add_repo_task(
                        meta,
                        task_id=tid,
                        display_name=str(body.get("display_name") or tid),
                        cron=str(body.get("cron") or ""),
                        prompt_text=str(body.get("prompt_text") or ""),
                        default_profile=str(body.get("default_profile") or ""),
                        escalation_profile=str(body.get("escalation_profile") or ""),
                        verify_cmd=str(body.get("verify_cmd") or ""),
                    )
                    if str(body.get("default_profile") or "").strip() or str(body.get("escalation_profile") or "").strip():
                        set_task_route(
                            gdir,
                            slug,
                            res["task"]["id"],
                            profile=str(body.get("default_profile") or ""),
                            escalation_profile=str(body.get("escalation_profile") or ""),
                            actor="web-ui",
                        )
                    return 200, res
                if path == "/api/task/edit":
                    res = edit_repo_task(
                        meta,
                        tid,
                        cron=str(body.get("cron") or ""),
                        display_name=str(body.get("display_name") or ""),
                        purpose=str(body.get("purpose") or ""),
                    )
                    return (200 if res.get("ok") else 404), res
                if path == "/api/task/retire":
                    res = retire_repo_task(meta, tid, reason=str(body.get("reason") or ""))
                    return (200 if res.get("ok") else 404), res
                if path == "/api/task/run":
                    dry = bool(body.get("dry_run", True))
                    fprof = str(body.get("force_profile") or "")
                    if ctx.run_task_fn is not None:
                        res = ctx.run_task_fn(meta, tid, dry_run=dry, force_profile=fprof, global_dir=gdir)
                    else:
                        res = trigger_repo_task(meta, tid, dry_run=dry, force_profile=fprof, global_dir=gdir)
                    return (200 if res.get("ok") else 400), res

            if path == "/api/profile/save":
                cfg = load_global_config(gdir, create_if_missing=True)
                pname = str(body.get("name") or "").strip()
                if not pname:
                    return 400, {"ok": False, "error": "Profile name is required"}
                targets = body.get("targets")
                if not isinstance(targets, list) or not targets:
                    return 400, {"ok": False, "error": "targets must be a non-empty list"}
                profs = cfg.setdefault("profiles", {})
                old_desc = str((profs.get(pname) or {}).get("description") or pname)
                profs[pname] = {
                    "description": str(body.get("description") or old_desc),
                    "targets": targets,
                }
                res = save_global_config(gdir, cfg, actor="web-ui", reason=f"profile:save:{pname}")
                return 200, {"ok": True, "name": pname, "snapshot_id": res["snapshot_id"]}

            if path == "/api/provider/update":
                cfg = load_global_config(gdir, create_if_missing=True)
                if body.get("reset_all_health"):
                    cleared = reset_provider_health(gdir, str(body.get("provider_key") or ""))
                    return 200, {"ok": True, "cleared": cleared}
                pool_name = str(body.get("pool") or "dsh_default")
                routes = body.get("routes")
                snap_id = ""
                if isinstance(routes, list):
                    cfg.setdefault("provider_pools", {}).setdefault(pool_name, {"auto_discover": True, "routes": []})[
                        "routes"
                    ] = copy.deepcopy(routes)
                    res = save_global_config(gdir, cfg, actor="web-ui", reason=f"provider:pool:{pool_name}")
                    snap_id = res["snapshot_id"]
                    for rt in routes:
                        pname = str(rt.get("provider") or "")
                        if pname:
                            pkey = pname if ":" in pname else f"dsh:{pname}"
                            cur_h = get_provider_health(gdir).get(pkey) or {}
                            want_en = bool(rt.get("enabled", True))
                            if want_en and cur_h.get("status") in {"disabled_manual", "disabled_balance"}:
                                set_provider_manual_status(gdir, pkey, enabled=True)
                            elif not want_en and cur_h.get("status") != "disabled_balance":
                                set_provider_manual_status(gdir, pkey, enabled=False, reason=str(rt.get("disabled_reason") or "manual"))
                if body.get("manual_provider_key"):
                    set_provider_manual_status(
                        gdir,
                        str(body["manual_provider_key"]),
                        enabled=bool(body.get("enabled", True)),
                        reason=str(body.get("reason") or ""),
                    )
                return 200, {"ok": True, "snapshot_id": snap_id}

            if path == "/api/models/refresh":
                try:
                    dsh_disc = ctx.discover_dsh_fn()
                except Exception:
                    dsh_disc = {}
                models = ctx.get_available_models(dsh_disc, force_refresh=True)
                return 200, {"ok": True, "available_models": models}

            if path == "/api/provider/sync-dsh":
                res = _sync_dsh_pool_into_global(
                    gdir,
                    dsh_home=ctx.dsh_home,
                    prune_missing=bool(body.get("prune_missing", True)),
                    actor="web-ui",
                )
                return 200, res

            if path == "/api/provider/align-dsh":
                import scheduler_ctl

                source = str(body.get("source") or "").strip().lower()
                align_res = scheduler_ctl.align_dsh_profiles(source, dsh_home=ctx.dsh_home)
                sync_res = _sync_dsh_pool_into_global(gdir, dsh_home=ctx.dsh_home, prune_missing=True, actor="web-ui")
                return 200, {
                    "ok": True,
                    "source": align_res["source"],
                    "updated_profiles": align_res["updated_profiles"],
                    "backups": align_res["backups"],
                    "sync": {"added": sync_res["added"], "removed": sync_res["removed"]},
                    "dsh_drift": align_res["drift"],
                }

            if path == "/api/provider/smoke":
                cfg = load_global_config(gdir, create_if_missing=False)
                cd_rate = int(cfg.get("cooldown_minutes_rate_limit", 30))
                cd_err = int(cfg.get("cooldown_minutes_error", 15))
                targets = body.get("targets")
                probe_list: list[tuple[str, str]] = []
                if isinstance(targets, list) and targets:
                    for item in targets:
                        if isinstance(item, dict):
                            probe_list.append((str(item.get("runner") or ""), str(item.get("provider") or "")))
                else:
                    pool_routes = ((cfg.get("provider_pools") or {}).get("dsh_default") or {}).get("routes") or []
                    for rt in pool_routes:
                        if rt.get("enabled", True):
                            probe_list.append(("dsh", str(rt["provider"])))
                    for runner_name in ("agy", "claude"):
                        probe_list.append((runner_name, "native" if runner_name == "agy" else "cc-switch"))

                results: list[dict[str, Any]] = []
                for runner_name, prov in probe_list:
                    sr = ctx.smoke_fn(runner_name, prov, cfg)
                    pkey = f"{runner_name}:{prov}" if prov else runner_name
                    record_provider_outcome(
                        gdir,
                        pkey,
                        ok=bool(sr.get("ok")),
                        error_text=str(sr.get("error") or ""),
                        cooldown_minutes=cd_rate,
                        error_cooldown_minutes=cd_err,
                    )
                    results.append({**sr, "provider_key": pkey})
                return 200, {"ok": True, "results": results, "all_ok": all(r.get("ok") for r in results)}

            if path == "/api/audit/spot":
                res = record_l3_spot_audit(
                    gdir,
                    audit_run_id=str(body.get("audit_run_id") or ""),
                    repo_slug=str(body.get("repo") or ""),
                    task_id=str(body.get("task_id") or ""),
                    profile_used=str(body.get("profile_used") or ""),
                    reviewer_profile=str(body.get("reviewer_profile") or "all-agy"),
                    score=int(body.get("score") or 5),
                    notes=str(body.get("notes") or ""),
                )
                return 200, res

            if path == "/api/shutdown":
                if ctx.server is not None:
                    threading.Timer(0.1, ctx.server.shutdown).start()
                return 200, {"ok": True, "shutting_down": True}

            return 404, {"ok": False, "error": f"Unknown endpoint: {path}"}

    return ConsoleHandler


def _bind_server(host: str, port: int, handler_cls: Any, *, strict_port: bool) -> ThreadingHTTPServer:
    if strict_port or port == 0:
        return ThreadingHTTPServer((host, port), handler_cls)
    last_err: OSError | None = None
    for offset in range(MAX_PORT_SCAN + 1):
        cand = port + offset
        try:
            return ThreadingHTTPServer((host, cand), handler_cls)
        except OSError as exc:
            last_err = exc
    raise OSError(f"No free port found near {host}:{port}: {last_err}")


def create_console_server(
    global_dir: str | Path | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    strict_port: bool = False,
    token: str = "",
    smoke_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
    run_task_fn: Callable[..., dict[str, Any]] | None = None,
    discover_dsh_fn: Callable[[], dict[str, Any]] | None = None,
    discover_models_fn: Callable[[dict[str, Any], bool], dict[str, list[str]]] | None = None,
    dsh_home: Path | None = None,
) -> tuple[ThreadingHTTPServer, ConsoleContext, str]:
    gdir = resolve_global_dir(global_dir)
    load_global_config(gdir, create_if_missing=True)
    tok = (token or "").strip() or secrets.token_urlsafe(24)
    ctx = ConsoleContext(
        gdir,
        tok,
        smoke_fn=smoke_fn,
        run_task_fn=run_task_fn,
        discover_dsh_fn=discover_dsh_fn,
        discover_models_fn=discover_models_fn,
        dsh_home=dsh_home,
    )
    server = _bind_server(host, int(port), _make_handler(ctx), strict_port=strict_port)
    ctx.server = server
    bound_port = int(server.server_address[1])
    url = f"http://{host}:{bound_port}/?token={tok}"
    return server, ctx, url


def serve_console(
    global_dir: str | Path | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    strict_port: bool = False,
    open_browser: bool = True,
    token: str = "",
    as_json: bool = False,
) -> dict[str, Any]:
    server, ctx, url = create_console_server(
        global_dir,
        host=host,
        port=port,
        strict_port=strict_port,
        token=token,
    )
    info = {
        "ok": True,
        "url": url,
        "host": host,
        "port": int(server.server_address[1]),
        "global_dir": str(ctx.global_dir),
    }
    if as_json:
        print(json.dumps(info, ensure_ascii=False), flush=True)
    else:
        print(f"Agent Scheduler 控制台已启动: {url}", flush=True)
        print("按 Ctrl+C 或在界面右上角点「关闭控制台」退出。", flush=True)
    if open_browser:
        threading.Timer(0.35, partial(webbrowser.open, url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return info

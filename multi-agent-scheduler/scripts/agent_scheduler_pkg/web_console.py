"""Zero-dependency local HTTP console server (127.0.0.1 + session token) for multi-agent-scheduler."""
from __future__ import annotations

import copy
from functools import partial
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
from pathlib import Path
import secrets
import socket
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse
import webbrowser

from .config_store import (
    agy_model_supports_effort,
    clean_stale_canary_tasks,
    cleanup_task_global_refs,
    create_pool,
    create_profile,
    delete_pool,
    delete_profile,
    list_config_snapshots,
    load_global_config,
    normalize_agy_model_name,
    register_repo,
    resolve_effort_for_model,
    resolve_global_dir,
    resolve_model_in_catalog,
    rollback_global_config,
    save_global_config,
    set_canary_task,
    set_global_mode,
    set_pool_routes,
    set_provider_setting,
    set_task_route,
    unregister_repo,
)
from .oneshot_store import (
    add_repo_oneshot_job,
    cancel_repo_oneshot_job,
    dispatch_repo_oneshot_now,
    list_repo_oneshot_jobs,
    prune_repo_oneshot_jobs,
    read_repo_oneshot_log_tail,
)
from .quality_gate import build_profile_scorecard, count_audit_runs, list_audit_runs, prune_storage, record_l3_spot_audit
from .repo_adapter import (
    add_repo_task,
    bulk_toggle_repo_tasks,
    edit_repo_task,
    inspect_repo,
    inspect_repo_live,
    restore_repo_task,
    retire_repo_task,
    set_repo_paused,
    toggle_repo_task,
    trigger_repo_task,
)
from .runner_engine import (
    endpoint_health_key,
    get_provider_health,
    list_active_provider_slots,
    record_endpoint_outcome,
    reset_provider_health,
    reset_task_breaker,
    set_provider_manual_status,
    summarize_provider_health,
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
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  body { margin:0; font-family:"Segoe UI","PingFang SC","Microsoft YaHei",system-ui,sans-serif; background:#f6f7f9; color:#0f172a; display:grid; place-items:center; min-height:100vh; padding:16px; }
  .gate { background:#ffffff; border:1px solid #e2e5ec; border-radius:12px; padding:28px; width:min(420px,100%); box-shadow:0 4px 20px rgba(15,23,42,.06); }
  .mark { width:32px; height:32px; border-radius:8px; background:#0f172a; color:#fff; display:grid; place-items:center; font:700 12px/1 "Cascadia Code","JetBrains Mono",Consolas,monospace; margin-bottom:14px; }
  h1 { margin:0 0 6px; font-size:17px; font-weight:650; letter-spacing:-0.015em; }
  p { margin:0 0 18px; font-size:13px; color:#64748b; line-height:1.55; }
  code { font-family:"Cascadia Code","JetBrains Mono",Consolas,monospace; font-size:12px; background:#f1f3f6; padding:1px 5px; border-radius:4px; color:#334155; }
  input { width:100%; padding:10px 12px; border:1px solid #cbd2de; border-radius:8px; font-family:"Cascadia Code","JetBrains Mono",Consolas,monospace; font-size:13px; margin-bottom:12px; background:#f8fafc; color:#0f172a; transition:border-color 140ms ease-out, box-shadow 140ms ease-out; }
  input:focus-visible { outline:2px solid #2563eb; outline-offset:1px; border-color:#2563eb; background:#fff; }
  button { width:100%; padding:10px 14px; border:0; border-radius:8px; background:#2563eb; color:#fff; font-weight:600; font-size:13px; cursor:pointer; transition:background 140ms ease-out, scale 120ms ease-out; }
  button:hover { background:#1d4ed8; }
  button:active { scale:0.985; }
  button:focus-visible { outline:2px solid #2563eb; outline-offset:2px; }
</style>
</head>
<body>
  <form class="gate" method="get" action="/">
    <div class="mark">AS</div>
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


def _pick_cheap_smoke_model(
    runner: str,
    provider: str,
    global_cfg: dict[str, Any],
    *,
    explicit_model: str = "",
    dsh_discovered: dict[str, Any] | None = None,
) -> tuple[str, list[str] | bool | None]:
    clean = (explicit_model or "").strip()
    key = (runner or "").strip().lower()
    if key == "dsh":
        pmeta = (dsh_discovered or {}).get(provider) if isinstance(dsh_discovered, dict) else {}
        models_meta = list((pmeta or {}).get("models") or [])
        if clean:
            m_obj = next((m for m in models_meta if isinstance(m, dict) and m.get("id") == clean), None)
            return clean, (m_obj.get("efforts") if isinstance(m_obj, dict) else None)
        if provider == "deepseek-official":
            return "deepseek-flash", ["off", "low", "high", "max"]
        if models_meta:
            best_id = resolve_model_in_catalog("deepseek-v4.1-flash", models_meta, provider_name=provider, prefer_direct=True)
            m_obj = next((m for m in models_meta if isinstance(m, dict) and m.get("id") == best_id), None)
            if m_obj is None:
                best_id = str(models_meta[0].get("id") or "deepseek-v4.1-flash")
                m_obj = models_meta[0]
            return best_id, m_obj.get("efforts")
        return "deepseek-v4.1-flash", None

    if clean:
        if key == "agy" and not agy_model_supports_effort(clean):
            return clean, False
        return clean, None
    if key == "agy":
        return "gemini-4-hydrogen", ["low", "medium", "high", "xhigh"]
    if key == "claude":
        return "haiku", ["off", "low", "medium", "high", "max"]
    return (CHEAP_SMOKE_MODELS.get(key) or _configured_model(global_cfg, key, "")), None


def _default_smoke_probe(
    runner: str,
    provider: str,
    global_cfg: dict[str, Any],
    *,
    model: str = "",
    effort: str = "low",
    dsh_home: Path | None = None,
    dsh_discovered: dict[str, Any] | None = None,
) -> dict[str, Any]:
    import tempfile
    import scheduler_ctl

    t0 = time.monotonic()
    binary = scheduler_ctl.resolve_runner_binary(runner)
    if not binary:
        return {"ok": False, "runner": runner, "provider": provider, "model": model, "elapsed_sec": 0.0, "error": f"binary not found: {runner}"}

    prompt = "Reply with the exact single word: OK"
    dsh_disc = dsh_discovered
    if runner == "dsh" and dsh_disc is None:
        try:
            dsh_disc = scheduler_ctl.discover_dsh_providers(dsh_home=dsh_home)
        except Exception:
            dsh_disc = {}

    chosen_model, eff_meta = _pick_cheap_smoke_model(
        runner,
        provider,
        global_cfg,
        explicit_model=model,
        dsh_discovered=dsh_disc,
    )
    resolved_eff = "" if eff_meta is False else (resolve_effort_for_model(effort or "low", "high", eff_meta) or "low")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        try:
            if runner == "dsh" and provider:
                prof = {"profile": "headless", "default_model": chosen_model, "default_effort": resolved_eff}
                overlay, eff_used = scheduler_ctl._build_dsh_overlay_patch(
                    tmp_dir,
                    profile="headless",
                    provider=provider,
                    model=chosen_model,
                    reasoning_effort=resolved_eff,
                    dsh_home=dsh_home,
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
                    "model": chosen_model,
                    "effort": eff_used or resolved_eff,
                    "elapsed_sec": round(time.monotonic() - t0, 2),
                    "error": str(parsed.get("error") or ""),
                }

            if runner == "agy":
                is_orch = not agy_model_supports_effort(chosen_model)
                agy_eff = "" if is_orch else resolved_eff
                agy_to = 75 if is_orch else 45
                norm_mod = normalize_agy_model_name(chosen_model, agy_eff)
                prof = {"mode": "accept-edits", "model": norm_mod, "effort": agy_eff, "skip_permissions": True}
                cmd, stdin_text, hint = scheduler_ctl.build_runner_invocation(
                    "agy", binary, prompt, tmp_dir, agy_to, profile_cfg=prof
                )
                proc = scheduler_ctl._default_subprocess_runner(cmd, stdin_text, tmp_dir, agy_to)
                parsed = scheduler_ctl._parse_runner_output("agy", proc, default_hint=hint)
                return {
                    "ok": bool(parsed.get("ok")),
                    "runner": "agy",
                    "provider": provider or "native",
                    "model": norm_mod,
                    "effort": agy_eff,
                    "elapsed_sec": round(time.monotonic() - t0, 2),
                    "error": str(parsed.get("error") or ""),
                }

            if runner == "claude":
                prof = {
                    "model": chosen_model,
                    "effort": resolved_eff,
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
                    "provider": ("gateway" if (provider or "").lower() in {"", "cc-switch", "default"} else provider),
                    "model": chosen_model,
                    "effort": resolved_eff,
                    "elapsed_sec": round(time.monotonic() - t0, 2),
                    "error": str(parsed.get("error") or ""),
                }

            if runner == "codex":
                prof = {
                    "model": chosen_model,
                    "reasoning_effort": resolved_eff or "low",
                    "bypass_sandbox": True,
                    "disable_node_repl": True,
                }
                cmd, stdin_text, hint = scheduler_ctl.build_runner_invocation(
                    "codex", binary, prompt, tmp_dir, 60, profile_cfg=prof
                )
                proc = scheduler_ctl._default_subprocess_runner(cmd, stdin_text, tmp_dir, 60)
                parsed = scheduler_ctl._parse_runner_output("codex", proc, default_hint=hint)
                return {
                    "ok": bool(parsed.get("ok")),
                    "runner": "codex",
                    "provider": ("gateway" if (provider or "").lower() in {"", "cc-switch", "default"} else provider),
                    "model": chosen_model,
                    "effort": resolved_eff or "low",
                    "elapsed_sec": round(time.monotonic() - t0, 2),
                    "error": str(parsed.get("error") or ""),
                }
        except Exception as exc:
            return {
                "ok": False,
                "runner": runner,
                "provider": provider or "default",
                "model": chosen_model,
                "effort": resolved_eff,
                "elapsed_sec": round(time.monotonic() - t0, 2),
                "error": str(exc)[:300],
            }

        res = scheduler_ctl.smoke_test_runner(runner, repo_root=tmp_dir, state_dir=tmp_dir, timeout_seconds=45)
        return {
            "ok": bool(res.get("ok")),
            "runner": runner,
            "provider": provider or "default",
            "model": str(res.get("model") or chosen_model),
            "effort": str(res.get("effort") or resolved_eff),
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "error": str(res.get("error") or ""),
        }


def _invoke_smoke_fn(
    fn: Callable[..., dict[str, Any]],
    runner: str,
    provider: str,
    cfg: dict[str, Any],
    *,
    model: str = "",
    effort: str = "low",
    dsh_home: Path | None = None,
    dsh_discovered: dict[str, Any] | None = None,
) -> dict[str, Any]:
    sig = inspect.signature(fn)
    params = sig.parameters
    accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {}
    for k, val in (
        ("model", model),
        ("effort", effort),
        ("dsh_home", dsh_home),
        ("dsh_discovered", dsh_discovered),
    ):
        if accepts_kw or k in params:
            kwargs[k] = val
    return fn(runner, provider, cfg, **kwargs)


def run_smoke_targets(
    global_dir: Path | str | None,
    *,
    targets: list[dict[str, Any]] | None = None,
    pool_name: str = "",
    smoke_fn: Callable[..., dict[str, Any]] | None = None,
    discover_dsh_fn: Callable[[], dict[str, Any]] | None = None,
    dsh_home: Path | None = None,
) -> dict[str, Any]:
    """Run deduplicated smoke tests over explicit endpoints or enabled pool routes and record dual-level health."""
    import scheduler_ctl

    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=False)
    cd_rate = int(cfg.get("cooldown_minutes_rate_limit", 30))
    cd_err = int(cfg.get("cooldown_minutes_error", 15))
    ps_map = cfg.get("provider_settings") or {}
    probe_fn = smoke_fn or _default_smoke_probe

    try:
        dsh_disc = discover_dsh_fn() if discover_dsh_fn is not None else scheduler_ctl.discover_dsh_providers(dsh_home=dsh_home)
    except Exception:
        dsh_disc = {}

    probe_list: list[tuple[str, str, str, str]] = []
    seen_ep: set[tuple[str, str, str]] = set()

    def _enqueue(runner: str, prov: str, mod: str, eff: str) -> None:
        r_clean = (runner or "").strip().lower()
        p_clean = (prov or "").strip()
        m_clean = (mod or "").strip()
        if not r_clean:
            return
        ep = (r_clean, p_clean, m_clean)
        if ep in seen_ep:
            return
        seen_ep.add(ep)
        probe_list.append((r_clean, p_clean, m_clean, (eff or "low").strip().lower()))

    if isinstance(targets, list) and targets:
        for item in targets:
            if isinstance(item, dict):
                _enqueue(
                    str(item.get("runner") or item.get("agent") or ""),
                    str(item.get("provider") or ""),
                    str(item.get("model") or ""),
                    str(item.get("effort") or "low"),
                )
            elif isinstance(item, str) and ":" in item:
                parts = [p.strip() for p in item.split(":", 2)]
                if len(parts) >= 2 and parts[0] and parts[1]:
                    _enqueue(parts[0], parts[1], parts[2] if len(parts) == 3 else "", "low")
    else:
        pools = cfg.get("provider_pools") or {}
        if pool_name:
            target_pools = {pool_name: pools[pool_name]} if pool_name in pools else {}
        else:
            target_pools = pools
        for pcfg in target_pools.values():
            if not isinstance(pcfg, dict):
                continue
            p_agent = str(pcfg.get("agent") or "dsh").strip().lower()
            for rt in pcfg.get("routes") or []:
                if not isinstance(rt, dict) or not rt.get("enabled", True):
                    continue
                prov = str(rt.get("provider") or "").strip()
                if not prov:
                    continue
                ps = ps_map.get(f"{p_agent}:{prov}") or {}
                if not bool(ps.get("enabled", True)):
                    continue
                _enqueue(p_agent, prov, str(rt.get("model") or ""), "low")
        if not pool_name:
            for rn, def_prov, def_mod in (("agy", "native", "gemini-4-hydrogen"), ("claude", "gateway", "haiku")):
                ps = ps_map.get(f"{rn}:{def_prov}") or ps_map.get(f"{rn}:cc-switch") or {}
                if bool(ps.get("enabled", True)):
                    _enqueue(rn, def_prov, def_mod, "low")

    results: list[dict[str, Any]] = []
    for runner_name, prov, mod, eff in probe_list:
        sr = _invoke_smoke_fn(
            probe_fn,
            runner_name,
            prov,
            cfg,
            model=mod,
            effort=eff,
            dsh_home=dsh_home,
            dsh_discovered=dsh_disc,
        )
        used_model = str(sr.get("model") or mod or "").strip()
        pkey = f"{runner_name}:{prov}" if prov else runner_name
        ep_key = endpoint_health_key(runner_name, prov, used_model) if prov else pkey
        record_endpoint_outcome(
            gdir,
            runner_name,
            prov,
            used_model,
            ok=bool(sr.get("ok")),
            error_text=str(sr.get("error") or ""),
            cooldown_minutes=cd_rate,
            error_cooldown_minutes=cd_err,
        )
        results.append({**sr, "provider_key": pkey, "endpoint_key": ep_key, "model": used_model})

    return {"ok": True, "results": results, "all_ok": all(r.get("ok") for r in results)}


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
    ps_map = cfg.setdefault("provider_settings", {})

    added_providers: list[str] = []
    missing_providers: list[str] = []

    for pname in sorted(disc_non_builtin):
        pkey = f"dsh:{pname}"
        if pkey not in ps_map:
            ps_map[pkey] = {"enabled": True, "max_concurrency": 2}
            added_providers.append(pname)

    for pkey in list(ps_map.keys()):
        if not pkey.startswith("dsh:"):
            continue
        pname = pkey.split(":", 1)[1]
        if pname == "deepseek-official":
            continue
        if pname not in disc_non_builtin:
            missing_providers.append(pname)
            if prune_missing:
                ps_map.pop(pkey, None)

    stale_routes: list[dict[str, str]] = []
    for pool_name, pcfg in (cfg.get("provider_pools") or {}).items():
        if not isinstance(pcfg, dict) or str(pcfg.get("agent") or "dsh") != "dsh":
            continue
        for rt in pcfg.get("routes") or []:
            if not isinstance(rt, dict):
                continue
            pname = str(rt.get("provider") or "").strip()
            mod = str(rt.get("model") or "").strip()
            if pname not in discovered:
                stale_routes.append({"pool": pool_name, "provider": pname, "model": mod, "reason": "missing_provider"})
            else:
                m_ids = {str(m.get("id") or "") for m in (discovered[pname].get("models") or []) if isinstance(m, dict)}
                if mod and m_ids and mod not in m_ids:
                    stale_routes.append({"pool": pool_name, "provider": pname, "model": mod, "reason": "missing_model"})

    save_res = save_global_config(global_dir, cfg, actor=actor, reason="provider:sync_dsh")
    drift = scheduler_ctl.inspect_dsh_profile_drift(dsh_home=dsh_home)
    return {
        "ok": True,
        "added": added_providers,
        "added_providers": added_providers,
        "removed": missing_providers if prune_missing else [],
        "missing_providers": missing_providers,
        "stale_routes": stale_routes,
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
        avail = self.get_available_models(dsh_disc, force_refresh=False)
        health = get_provider_health(self.global_dir)
        health_summary = summarize_provider_health(health)
        catalog = scheduler_ctl.build_unified_catalog(
            self.global_dir,
            dsh_home=self.dsh_home,
            dsh_discovered=dsh_disc,
            available_models=avail,
            probe_agy=False,
        )
        all_snaps = list_config_snapshots(self.global_dir)
        op_tz = str((repo_snap or {}).get("operator_timezone") or "Asia/Shanghai")
        live_snap = (
            inspect_repo_live(repos[chosen_slug], cfg, self.global_dir, upcoming_hours=2.0, recent_limit=8)
            if chosen_slug
            else None
        )
        return {
            "ok": True,
            "global_dir": str(self.global_dir),
            "operator_timezone": op_tz,
            "global_config": cfg,
            "provider_health": health,
            "provider_health_summary": health_summary,
            "active_slots": list_active_provider_slots(self.global_dir),
            "dsh_discovered": dsh_disc,
            "dsh_drift": dsh_drift,
            "available_models": avail,
            "catalog": catalog,
            "repos": repos,
            "selected_repo": chosen_slug,
            "repo_snapshot": repo_snap,
            "live": live_snap,
            "scorecard": build_profile_scorecard(self.global_dir, repo_slug=chosen_slug, days=7),
            "audit_runs": list_audit_runs(self.global_dir, repo_slug=chosen_slug, limit=20, offset=0),
            "audit_runs_total": count_audit_runs(self.global_dir, repo_slug=chosen_slug),
            "snapshots": all_snaps[:10],
            "snapshots_total": len(all_snaps),
        }

    def build_live_payload(self, selected_slug: str = "", upcoming_hours: float = 2.0) -> dict[str, Any]:
        cfg = load_global_config(self.global_dir, create_if_missing=False)
        repos = cfg.get("repos") or {}
        chosen_slug = selected_slug if selected_slug in repos else (next(iter(repos), "") if repos else "")
        if not chosen_slug:
            return {"ok": True, "selected_repo": "", "live": None}
        live_snap = inspect_repo_live(
            repos[chosen_slug],
            cfg,
            self.global_dir,
            upcoming_hours=upcoming_hours,
            recent_limit=8,
        )
        return {"ok": True, "selected_repo": chosen_slug, "live": live_snap}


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
                if parsed.path == "/api/live":
                    slug = (query.get("repo") or [""])[0].strip()
                    try:
                        hrs = float((query.get("hours") or ["2"])[0] or "2")
                    except ValueError:
                        hrs = 2.0
                    self._send_json(200, ctx.build_live_payload(slug, upcoming_hours=hrs))
                    return
                if parsed.path == "/api/audit/runs":
                    slug = (query.get("repo") or [""])[0].strip()
                    st_f = (query.get("status") or [""])[0].strip()
                    q_f = (query.get("q") or [""])[0].strip()
                    try:
                        page = max(1, int((query.get("page") or ["1"])[0] or "1"))
                        page_size = min(100, max(5, int((query.get("page_size") or ["20"])[0] or "20")))
                    except ValueError:
                        page, page_size = 1, 20
                    offset = (page - 1) * page_size
                    runs = list_audit_runs(
                        ctx.global_dir,
                        repo_slug=slug,
                        status=st_f,
                        q=q_f,
                        limit=page_size,
                        offset=offset,
                    )
                    total = count_audit_runs(ctx.global_dir, repo_slug=slug, status=st_f, q=q_f)
                    self._send_json(
                        200,
                        {"ok": True, "runs": runs, "total": total, "page": page, "page_size": page_size},
                    )
                    return
                if parsed.path == "/api/audit/snapshots":
                    try:
                        page = max(1, int((query.get("page") or ["1"])[0] or "1"))
                        page_size = min(50, max(5, int((query.get("page_size") or ["10"])[0] or "10")))
                    except ValueError:
                        page, page_size = 1, 10
                    all_snaps = list_config_snapshots(ctx.global_dir)
                    start = (page - 1) * page_size
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "snapshots": all_snaps[start : start + page_size],
                            "total": len(all_snaps),
                            "page": page,
                            "page_size": page_size,
                        },
                    )
                    return
                if parsed.path == "/api/oneshot/logs":
                    slug = (query.get("repo") or [""])[0].strip()
                    jid = (query.get("id") or [""])[0].strip()
                    try:
                        lines_n = int((query.get("lines") or ["80"])[0] or "80")
                    except ValueError:
                        lines_n = 80
                    cfg = load_global_config(ctx.global_dir, create_if_missing=False)
                    meta = (cfg.get("repos") or {}).get(slug)
                    if not meta:
                        self._send_json(404, {"ok": False, "error": f"Unknown repo: {slug}"})
                        return
                    res = read_repo_oneshot_log_tail(meta, jid, lines=lines_n)
                    self._send_json(200 if res.get("ok") else 404, res)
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
                if path == "/api/task/bulk-toggle":
                    tids = body.get("task_ids") if isinstance(body.get("task_ids"), list) else []
                    res = bulk_toggle_repo_tasks(meta, [str(x) for x in tids], bool(body.get("enabled")))
                    return (200 if res.get("ok") else 400), res
                if path == "/api/task/clean-stale-canary":
                    snap_now = inspect_repo(meta, cfg, gdir)
                    enabled_ids = {t["id"] for t in (snap_now.get("tasks") or []) if t.get("enabled")}
                    return 200, clean_stale_canary_tasks(gdir, slug, enabled_ids, actor="web-ui")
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
                    grp = body.get("group") if "group" in body else None
                    res = edit_repo_task(
                        meta,
                        tid,
                        cron=str(body.get("cron") or ""),
                        display_name=str(body.get("display_name") or ""),
                        purpose=str(body.get("purpose") or ""),
                        group=str(grp) if grp is not None else None,
                    )
                    return (200 if res.get("ok") else 404), res
                if path == "/api/task/retire":
                    res = retire_repo_task(
                        meta,
                        tid,
                        reason=str(body.get("reason") or ""),
                        global_dir=gdir,
                        slug=slug,
                        actor="web-ui",
                    )
                    return (200 if res.get("ok") else 404), res
                if path == "/api/task/restore":
                    res = restore_repo_task(meta, tid, enable=bool(body.get("enable", True)))
                    return (200 if res.get("ok") else 404), res
                if path == "/api/task/run":
                    dry = bool(body.get("dry_run", True))
                    fprof = str(body.get("force_profile") or "")
                    if ctx.run_task_fn is not None:
                        res = ctx.run_task_fn(meta, tid, dry_run=dry, force_profile=fprof, global_dir=gdir)
                    else:
                        res = trigger_repo_task(meta, tid, dry_run=dry, force_profile=fprof, global_dir=gdir)
                    return (200 if res.get("ok") else 400), res

            if path.startswith("/api/oneshot/"):
                cfg = load_global_config(gdir, create_if_missing=True)
                slug = str(body.get("repo") or "")
                meta = (cfg.get("repos") or {}).get(slug)
                if not meta:
                    return 404, {"ok": False, "error": f"Unknown repo: {slug}"}
                if path == "/api/oneshot/add":
                    res = add_repo_oneshot_job(
                        meta,
                        job_id=str(body.get("id") or ""),
                        title=str(body.get("title") or ""),
                        kind=str(body.get("kind") or "disable_task"),
                        payload=body.get("payload") if isinstance(body.get("payload"), dict) else {},
                        trigger_mode=str(body.get("trigger_mode") or "at"),
                        run_at=str(body.get("run_at") or ""),
                        run_in=str(body.get("run_in") or ""),
                        notify_telegram=bool(body.get("notify_telegram", True)),
                        overwrite=bool(body.get("overwrite", False)),
                    )
                    return 200, res
                if path == "/api/oneshot/run":
                    res = dispatch_repo_oneshot_now(meta, str(body.get("id") or ""))
                    return (200 if res.get("ok") else 404), res
                if path == "/api/oneshot/cancel":
                    res = cancel_repo_oneshot_job(meta, str(body.get("id") or ""))
                    return (200 if res.get("ok") else 404), res
                if path == "/api/oneshot/prune":
                    return 200, prune_repo_oneshot_jobs(meta)

            if path == "/api/profile/create":
                return 200, create_profile(
                    gdir,
                    str(body.get("name") or ""),
                    display_name=str(body.get("display_name") or ""),
                    description=str(body.get("description") or ""),
                    best_for=str(body.get("best_for") or ""),
                    avoid_for=str(body.get("avoid_for") or ""),
                    cost_speed=str(body.get("cost_speed") or ""),
                    prompt_style=str(body.get("prompt_style") or ""),
                    targets=body.get("targets") if isinstance(body.get("targets"), list) else None,
                    actor="web-ui",
                )

            if path == "/api/profile/delete":
                return 200, delete_profile(gdir, str(body.get("name") or ""), actor="web-ui")

            if path == "/api/profile/save":
                cfg = load_global_config(gdir, create_if_missing=True)
                pname = str(body.get("name") or "").strip()
                if not pname:
                    return 400, {"ok": False, "error": "Profile name is required"}
                targets = body.get("targets")
                if not isinstance(targets, list) or not targets:
                    return 400, {"ok": False, "error": "targets must be a non-empty list"}
                profs = cfg.setdefault("profiles", {})
                old_obj = profs.get(pname) if isinstance(profs.get(pname), dict) else {}
                new_obj: dict[str, Any] = {"targets": targets}
                for mf in ("display_name", "description", "best_for", "avoid_for", "cost_speed", "prompt_style"):
                    if mf in body and body.get(mf) is not None:
                        new_obj[mf] = str(body.get(mf) or "").strip()
                    elif old_obj.get(mf):
                        new_obj[mf] = str(old_obj.get(mf) or "").strip()
                if not new_obj.get("description"):
                    new_obj["description"] = str(old_obj.get("description") or pname)
                profs[pname] = new_obj
                res = save_global_config(gdir, cfg, actor="web-ui", reason=f"profile:save:{pname}")
                return 200, {"ok": True, "name": pname, "snapshot_id": res["snapshot_id"]}

            if path == "/api/pool/create":
                return 200, create_pool(
                    gdir,
                    str(body.get("name") or ""),
                    agent=str(body.get("agent") or "dsh"),
                    display_name=str(body.get("display_name") or ""),
                    routes=body.get("routes") if isinstance(body.get("routes"), list) else None,
                    actor="web-ui",
                )

            if path == "/api/pool/save":
                pname = str(body.get("name") or body.get("pool") or "").strip()
                if not pname:
                    return 400, {"ok": False, "error": "Pool name is required"}
                routes = body.get("routes")
                if not isinstance(routes, list):
                    return 400, {"ok": False, "error": "routes must be a list"}
                return 200, set_pool_routes(
                    gdir,
                    pname,
                    routes,
                    display_name=str(body.get("display_name") or ""),
                    agent=str(body.get("agent") or ""),
                    actor="web-ui",
                )

            if path == "/api/pool/delete":
                return 200, delete_pool(gdir, str(body.get("name") or body.get("pool") or ""), actor="web-ui")

            if path == "/api/provider/settings":
                batch = body.get("settings")
                last_snap = ""
                updated: list[str] = []
                if isinstance(batch, dict):
                    for pkey, sval in batch.items():
                        if not isinstance(sval, dict):
                            continue
                        en_v = sval["enabled"] if "enabled" in sval else None
                        mc_v = int(sval["max_concurrency"]) if "max_concurrency" in sval else None
                        rsn = str(sval.get("disabled_reason") or "")
                        sres = set_provider_setting(
                            gdir,
                            str(pkey),
                            enabled=en_v,
                            max_concurrency=mc_v,
                            disabled_reason=rsn if en_v is False else None,
                            actor="web-ui",
                        )
                        last_snap = sres["snapshot_id"]
                        full_key = sres["provider_key"]
                        updated.append(full_key)
                        if en_v is not None:
                            cur_h = get_provider_health(gdir).get(full_key) or {}
                            if en_v and cur_h.get("status") in {"disabled_manual", "disabled_balance"}:
                                set_provider_manual_status(gdir, full_key, enabled=True)
                            elif (not en_v) and cur_h.get("status") != "disabled_balance":
                                set_provider_manual_status(gdir, full_key, enabled=False, reason=rsn or "manual")
                elif body.get("provider_key"):
                    en_v = body["enabled"] if "enabled" in body else None
                    mc_v = int(body["max_concurrency"]) if "max_concurrency" in body else None
                    rsn = str(body.get("disabled_reason") or body.get("reason") or "")
                    sres = set_provider_setting(
                        gdir,
                        str(body["provider_key"]),
                        enabled=en_v,
                        max_concurrency=mc_v,
                        disabled_reason=rsn if en_v is False else None,
                        actor="web-ui",
                    )
                    last_snap = sres["snapshot_id"]
                    full_key = sres["provider_key"]
                    updated.append(full_key)
                    if en_v is not None:
                        cur_h = get_provider_health(gdir).get(full_key) or {}
                        if en_v and cur_h.get("status") in {"disabled_manual", "disabled_balance"}:
                            set_provider_manual_status(gdir, full_key, enabled=True)
                        elif (not en_v) and cur_h.get("status") != "disabled_balance":
                            set_provider_manual_status(gdir, full_key, enabled=False, reason=rsn or "manual")
                else:
                    return 400, {"ok": False, "error": "settings object or provider_key is required"}
                return 200, {"ok": True, "updated": updated, "snapshot_id": last_snap}

            if path == "/api/provider/update":
                cfg = load_global_config(gdir, create_if_missing=True)
                if body.get("reset_all_health"):
                    target_key = str(body.get("provider_key") or "").strip()
                    cleared = reset_provider_health(gdir, target_key)
                    for pkey, pset in (cfg.get("provider_settings") or {}).items():
                        if not isinstance(pset, dict) or pset.get("enabled") is not False:
                            continue
                        if target_key and pkey != target_key:
                            continue
                        set_provider_manual_status(
                            gdir,
                            pkey,
                            enabled=False,
                            reason=str(pset.get("disabled_reason") or "manual"),
                        )
                    return 200, {"ok": True, "cleared": cleared}
                pool_name = str(body.get("pool") or "dsh_default")
                routes = body.get("routes")
                snap_id = ""
                if isinstance(routes, list):
                    pobj = cfg.setdefault("provider_pools", {}).setdefault(
                        pool_name, {"agent": "dsh", "display_name": pool_name, "auto_discover": False, "routes": []}
                    )
                    pobj["routes"] = copy.deepcopy(routes)
                    p_agent = str(pobj.get("agent") or "dsh")
                    ps_map = cfg.setdefault("provider_settings", {})
                    for rt in routes:
                        pname = str(rt.get("provider") or "")
                        if pname:
                            pkey = pname if ":" in pname else f"{p_agent}:{pname}"
                            cur_ps = dict(ps_map.get(pkey) or {})
                            if "max_concurrency" in rt:
                                cur_ps["max_concurrency"] = max(1, int(rt.get("max_concurrency", 2)))
                            if "enabled" in rt:
                                cur_ps["enabled"] = bool(rt["enabled"])
                            ps_map[pkey] = cur_ps
                    res = save_global_config(gdir, cfg, actor="web-ui", reason=f"provider:pool:{pool_name}")
                    snap_id = res["snapshot_id"]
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
                targets = body.get("targets") if isinstance(body.get("targets"), list) else None
                pool_filter = str(body.get("pool") or "").strip()
                res = run_smoke_targets(
                    gdir,
                    targets=targets,
                    pool_name=pool_filter,
                    smoke_fn=ctx.smoke_fn,
                    discover_dsh_fn=ctx.discover_dsh_fn,
                    dsh_home=ctx.dsh_home,
                )
                return 200, res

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

            if path == "/api/audit/prune":
                res = prune_storage(
                    gdir,
                    audit_days=int(body.get("audit_days") or 60),
                    config_audit_days=int(body.get("config_audit_days") or 90),
                    run_file_days=int(body.get("run_file_days") or 30),
                    dry_run=bool(body.get("dry_run", False)),
                )
                return 200, res

            if path == "/api/shutdown":
                if ctx.server is not None:
                    threading.Timer(0.1, ctx.server.shutdown).start()
                return 200, {"ok": True, "shutting_down": True}

            return 404, {"ok": False, "error": f"Unknown endpoint: {path}"}

    return ConsoleHandler


class _ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    """Prevent Windows SO_REUSEADDR dual-binding over an already-listening local server (e.g. wrangler on 8787)."""

    allow_reuse_address = sys.platform != "win32"

    def server_bind(self) -> None:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()


def _port_is_listening(host: str, port: int) -> bool:
    if port <= 0:
        return False
    probe_host = "127.0.0.1" if host in {"", "0.0.0.0"} else host
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.15)
            return sock.connect_ex((probe_host, port)) == 0
    except OSError:
        return False


def _bind_server(host: str, port: int, handler_cls: Any, *, strict_port: bool) -> ThreadingHTTPServer:
    if strict_port or port == 0:
        if port > 0 and _port_is_listening(host, port):
            raise OSError(f"Port {host}:{port} is already in use")
        return _ExclusiveThreadingHTTPServer((host, port), handler_cls)
    last_err: OSError | None = None
    for offset in range(MAX_PORT_SCAN + 1):
        cand = port + offset
        if _port_is_listening(host, cand):
            last_err = OSError(f"Port {host}:{cand} is already in use")
            continue
        try:
            return _ExclusiveThreadingHTTPServer((host, cand), handler_cls)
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

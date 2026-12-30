"""Deterministic v1 capability router + v2.1 three-party identity/effect/mode router."""
from __future__ import annotations

from typing import Any, Callable

from . import CAPABILITIES, EFFECTS, MODES, V2_MODES, normalize_surface_key
from .state_store import HandsStateStore
from .win_health import get_commit_free_info


def _best_system_browser(config: dict[str, Any], probe: dict[str, Any]) -> str:
    cfg_b = (config or {}).get("system_browsers") or {}
    pr_b = (probe or {}).get("system_browsers") or {}
    for key in ("chrome", "edge", "firefox"):
        val = str(pr_b.get(key) or cfg_b.get(key) or "").strip()
        if val:
            return val
    return ""


def _has_cua(probe: dict[str, Any]) -> bool:
    tools = (probe or {}).get("cli_tools") or {}
    if tools.get("cua-driver"):
        return True
    hosts = (probe or {}).get("hosts") or {}
    return any((h or {}).get("mcps", {}).get("cua-driver") for h in hosts.values())


def resolve_route(
    capability: str,
    *,
    mode: str = "interactive",
    config: dict[str, Any] | None = None,
    probe: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cap = (capability or "").strip().lower()
    run_mode = (mode or "interactive").strip().lower()
    if cap not in CAPABILITIES:
        raise ValueError(f"Unknown capability {capability!r}. Valid: {list(CAPABILITIES)}")
    if run_mode not in MODES:
        raise ValueError(f"Unknown mode {mode!r}. Valid: {list(MODES)}")

    cfg = config or {}
    pr = probe or {}
    tools = pr.get("cli_tools") or {}
    has_ab = bool(tools.get("agent-browser"))
    has_ego = bool(tools.get("ego-browser"))
    has_cua = _has_cua(pr)
    sys_browser = _best_system_browser(cfg, pr)
    wp = cfg.get("warm_profiles") or {}
    default_profile = str(wp.get("default_dir") or "").strip()
    allowed_profiles = [str(x).strip() for x in (wp.get("allowed") or []) if str(x).strip()]
    max_tabs = int(wp.get("max_tabs_per_gate_window") or 5)
    im_cfg = cfg.get("account_im") or {}
    lock_scope = str(im_cfg.get("lock_scope") or "resource:account-im")
    im_provider = str(im_cfg.get("provider") or "chrome-profile").strip().lower()
    im_fallback = str(im_cfg.get("fallback_provider") or "chrome-profile").strip().lower()
    ego_space_id = int(im_cfg.get("ego_space_id") or 1)
    im_chrome_profile = str(im_cfg.get("chrome_profile_dir") or default_profile).strip()
    gui_cfg = cfg.get("desktop_gui") or {}
    desktop_driver = str(gui_cfg.get("driver") or "cua-driver").strip() or "cua-driver"

    if cap == "cap:web-public-batch":
        if has_ab and sys_browser:
            return {
                "capability": cap,
                "mode": run_mode,
                "allowed": True,
                "status": "ready",
                "provider": "agent-browser",
                "executable": sys_browser,
                "profile_dir": "",
                "lock_scope": "",
                "allow_foreground": False,
                "keep_tabs_on_block": False,
                "fallback_chain": ["web-gateway", "system-chrome-manual"],
                "notes": "Use stateless `agent-browser --executable-path <system_browser> --session <id>` (avoid Chrome-for-Testing).",
            }
        if has_ab:
            return {
                "capability": cap,
                "mode": run_mode,
                "allowed": True,
                "status": "degraded",
                "provider": "agent-browser",
                "executable": "",
                "profile_dir": "",
                "lock_scope": "",
                "allow_foreground": False,
                "keep_tabs_on_block": False,
                "fallback_chain": ["web-gateway"],
                "notes": "No system browser detected; degraded to agent-browser default binary.",
            }
        return {
            "capability": cap,
            "mode": run_mode,
            "allowed": True,
            "status": "degraded",
            "provider": "web-gateway",
            "executable": sys_browser,
            "profile_dir": "",
            "lock_scope": "",
            "allow_foreground": False,
            "keep_tabs_on_block": False,
            "fallback_chain": ["system-chrome-manual"],
            "notes": "agent-browser not installed; fall back to web-gateway L0 or install via `npm install -g agent-browser`.",
        }

    if cap == "cap:web-trusted-warm":
        chosen_warm_profile = default_profile or (allowed_profiles[0] if allowed_profiles else "")
        isolated_name = str(wp.get("isolated_named_profile") or "agent-hands-warm").strip() or "agent-hands-warm"
        if run_mode == "headless":
            if bool(wp.get("allow_headless_readonly_fallback")) and sys_browser and chosen_warm_profile:
                warm_lock = str(wp.get("headless_lock_scope") or "resource:warm-chrome").strip() or "resource:warm-chrome"
                auto_close = bool(wp.get("auto_close_window", True))
                readonly_transport = str(wp.get("readonly_transport") or "uia_no_cdp").strip() or "uia_no_cdp"
                return {
                    "capability": cap,
                    "mode": "headless",
                    "allowed": True,
                    "status": "ready" if has_cua else "degraded",
                    "provider": f"warm-chrome+{desktop_driver}" if has_cua else "agent-browser",
                    "desktop_driver": desktop_driver if has_cua else "",
                    "executable": sys_browser,
                    "profile_dir": chosen_warm_profile,
                    "lock_scope": warm_lock,
                    "allow_foreground": False,
                    "launch_background": True,
                    "readonly_only": True,
                    "readonly_transport": readonly_transport,
                    "cdp_attach_existing_profile": False,
                    "isolated_named_profile": isolated_name,
                    "auto_close_window": auto_close,
                    "keep_tabs_on_block": False,
                    "detached": True,
                    "on_captcha_policy": "close_window_and_queue_ondemand",
                    "operation_contract": {
                        "window_binding": "exact_pid_window_id_only",
                        "read_mode": "os_accessibility_uia_first",
                        "cdp_attach_everyday_profile": False,
                        "cdp_isolated_profile_mode": "persistent_named_isolated",
                        "isolated_named_profile": isolated_name,
                        "input_delivery": "background_only_never_escalate_foreground",
                        "routine_popups": "auto_dismiss_cookie_gdpr_newsletter",
                        "window_cleanup": "close_only_new_window_id_via_agent_hands",
                    },
                    "fallback_chain": ["cap:human-gate-ondemand"],
                    "notes": (
                        "Opt-in Tier-3 read-only fallback after stateless agent-browser and web-gateway fail: "
                        "claim lock_scope, launch allowlisted warm Chrome at HWND_BOTTOM via "
                        "`agent-hands open-warm --profile <dir> --background --urls ...` (restores user's foreground "
                        "window and returns `new_window_ids`), inspect your host's mounted Computer-Use / Desktop GUI "
                        "MCP live tool schema and read ONLY that new window_id via OS accessibility/UIA primitives "
                        "(NEVER attach CDP remote debugging to everyday Default Chrome), auto-dismiss routine Cookie "
                        "banners, and close ONLY that window_id via `agent-hands close-window` on completion or real "
                        "CAPTCHA/login. For complex CDP writes needing persistent cookies with zero Chrome prompt, "
                        f"use a separate persistent named isolated profile ({isolated_name}) via the host GUI driver."
                    ),
                }
            pub = resolve_route("cap:web-public-batch", mode="headless", config=cfg, probe=pr)
            pub.update(
                {
                    "capability": cap,
                    "mode": "headless",
                    "allow_foreground": False,
                    "keep_tabs_on_block": False,
                    "on_captcha_policy": "reroute_email_or_queue_ondemand",
                    "fallback_chain": ["cap:human-gate-ondemand"],
                    "notes": "Headless runs must never pop visible warm Chrome windows; try stateless system Chrome first, then reroute to email or queue on-demand.",
                }
            )
            return pub
        return {
            "capability": cap,
            "mode": "interactive",
            "allowed": True,
            "status": "ready" if (sys_browser and chosen_warm_profile) else "degraded",
            "provider": f"warm-chrome+{desktop_driver}" if has_cua else "warm-chrome-manual",
            "desktop_driver": desktop_driver if has_cua else "",
            "executable": sys_browser,
            "profile_dir": chosen_warm_profile,
            "lock_scope": "",
            "allow_foreground": True,
            "keep_tabs_on_block": True,
            "detached": True,
            "operation_contract": {
                "window_binding": "exact_pid_window_id_only",
                "read_mode": "os_accessibility_uia_first",
                "cdp_attach_everyday_profile": False,
                "cdp_isolated_profile_mode": "persistent_named_isolated",
                "isolated_named_profile": isolated_name,
                "input_delivery": "background_first_escalate_foreground_only_on_refusal",
                "routine_popups": "auto_dismiss_cookie_gdpr_newsletter",
                "window_cleanup": "close_only_new_window_id_via_agent_hands",
            },
            "fallback_chain": ["cap:human-gate-ondemand"],
            "notes": (
                "Launch via `agent-hands open-warm --profile <allowed> --urls ...`; bind strictly by exact "
                "(pid, window_id) via the host's mounted Computer-Use / Desktop GUI MCP using OS accessibility/UIA "
                "primitives (avoid CDP remote-debugging attach on everyday Default profile)."
            ),
        }

    if cap == "cap:web-account-im":
        chosen = im_provider
        degraded = False
        if chosen == "ego-lite" and not has_ego:
            chosen = im_fallback or "chrome-profile"
            degraded = True
        if chosen == "ego-lite":
            return {
                "capability": cap,
                "mode": run_mode,
                "allowed": True,
                "status": "ready",
                "provider": "ego-lite",
                "executable": tools.get("ego-browser", ""),
                "ego_space_id": ego_space_id,
                "profile_dir": "",
                "lock_scope": lock_scope,
                "allow_foreground": False,
                "allow_agent_open_tabs": True,
                "allow_public_webforms": False,
                "keep_tabs_on_block": False if run_mode == "headless" else True,
                "warm_background_fallback": "cap:web-trusted-warm",
                "fallback_chain": ["warm-chrome-background", "chrome-profile"],
                "notes": "Reserved strictly for logged-in accounts and persistent IM. Agents may freely open/restore tabs as needed (closing only temporary tabs opened in this run). Never mix public webforms or sweep CAPTCHAs here.",
            }
        return {
            "capability": cap,
            "mode": run_mode,
            "allowed": True,
            "status": "degraded" if degraded else "ready",
            "provider": "chrome-profile",
            "executable": sys_browser,
            "profile_dir": im_chrome_profile,
            "lock_scope": lock_scope,
            "allow_foreground": run_mode == "interactive",
            "allow_agent_open_tabs": True,
            "allow_public_webforms": False,
            "keep_tabs_on_block": False if run_mode == "headless" else True,
            "warm_background_fallback": "cap:web-trusted-warm",
            "fallback_chain": ["warm-chrome-background"],
            "notes": (
                "ego-browser not installed; degraded automatically to chrome-profile."
                if degraded
                else "Using dedicated Chrome profile for persistent accounts and IM."
            ),
        }

    if cap == "cap:desktop-background-observe":
        return {
            "capability": cap,
            "mode": run_mode,
            "allowed": True,
            "status": "ready" if has_cua else "degraded",
            "provider": desktop_driver if has_cua else "none",
            "desktop_driver": desktop_driver if has_cua else "",
            "executable": "",
            "profile_dir": "",
            "lock_scope": "",
            "allow_foreground": False,
            "background_only": True,
            "steal_focus": False,
            "keep_tabs_on_block": False,
            "operation_contract": {
                "window_binding": "exact_pid_window_id_only",
                "read_mode": "os_accessibility_uia_first",
                "input_delivery": "background_only_never_escalate_foreground",
                "forbidden_actions": "foreground_focus_steal_or_unsolicited_mouse_move",
            },
            "fallback_chain": ["cap:web-trusted-warm", "cap:web-account-im"],
            "notes": (
                "Non-focus-stealing background Computer Use via host Computer-Use / Desktop GUI MCP: "
                "read UIA accessibility trees, inspect background Chrome windows (opened via `open-warm --background`) "
                "or visible native IM windows, and send background-only semantic actions without moving the user's cursor "
                "or switching foreground focus. If a target control refuses background delivery, stop cleanly or fall back "
                "to browser — never escalate to foreground in headless runs."
            ),
        }

    if cap == "cap:desktop-active-assist":
        if run_mode == "headless":
            return {
                "capability": cap,
                "mode": "headless",
                "allowed": False,
                "status": "denied",
                "provider": "none",
                "executable": "",
                "profile_dir": "",
                "lock_scope": "",
                "allow_foreground": False,
                "keep_tabs_on_block": False,
                "fallback_chain": [],
                "notes": "Foreground desktop/active-window automation is strictly forbidden in unattended headless runs.",
            }
        return {
            "capability": cap,
            "mode": "interactive",
            "allowed": True,
            "status": "ready" if has_cua else "degraded",
            "provider": desktop_driver if has_cua else "manual-user",
            "desktop_driver": desktop_driver if has_cua else "",
            "executable": "",
            "profile_dir": "",
            "lock_scope": "",
            "allow_foreground": True,
            "keep_tabs_on_block": False,
            "operation_contract": {
                "window_binding": "exact_pid_window_id_only",
                "input_delivery": "background_first_escalate_foreground_only_on_refusal",
            },
            "fallback_chain": ["manual-user"],
            "notes": "Discover and bind the exact target (pid, window_id) via the host's mounted Computer-Use / Desktop GUI MCP; never guess profiles or sibling windows.",
        }

    # cap:human-gate-ondemand
    if run_mode == "headless":
        return {
            "capability": cap,
            "mode": "headless",
            "allowed": True,
            "status": "ready",
            "provider": "queue-only",
            "executable": "",
            "profile_dir": "",
            "lock_scope": "",
            "allow_foreground": False,
            "keep_tabs_on_block": False,
            "fallback_chain": [],
            "notes": "Record clean actionable item only; NEVER leave overnight zombie verification tabs in a shared workspace.",
        }
    return {
        "capability": cap,
        "mode": "interactive",
        "allowed": True,
        "status": "ready" if (sys_browser and default_profile) else "degraded",
        "provider": "warm-chrome-detached",
        "executable": sys_browser,
        "profile_dir": default_profile or (allowed_profiles[0] if allowed_profiles else ""),
        "max_tabs_per_gate_window": max_tabs,
        "detached": True,
        "lock_scope": "",
        "allow_foreground": True,
        "keep_tabs_on_block": True,
        "fallback_chain": [],
        "notes": "Open on-demand detached warm Chrome window (<= max_tabs), prefill up to gate, never auto-close on idle.",
    }


def resolve_identity_route(
    identity: str,
    *,
    effect: str = "read",
    mode: str = "interactive",
    config: dict[str, Any] | None = None,
    probe: dict[str, Any] | None = None,
    store: HandsStateStore | None = None,
    memory_probe_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """v2.1 three-party deterministic router (Section 2.2 & 2.3): identity x effect x mode -> surface & driver."""
    ident = (identity or "").strip()
    eff = (effect or "read").strip().lower()
    run_mode = (mode or "interactive").strip().lower()
    if eff not in EFFECTS:
        raise ValueError(f"Unknown effect {effect!r}. Valid: {list(EFFECTS)}")
    if run_mode not in V2_MODES:
        raise ValueError(f"Unknown mode {mode!r}. Valid: {list(V2_MODES)}")

    cfg = config or {}
    pr = probe or {}
    sys_browser = _best_system_browser(cfg, pr)
    tools = pr.get("cli_tools") or {}
    has_ab = bool(tools.get("agent-browser"))
    has_cua = _has_cua(pr)
    wp = cfg.get("warm_profiles") or {}
    default_profile = str(wp.get("default_dir") or "Default").strip() or "Default"
    thresholds = cfg.get("commit_free_thresholds") or {}
    mem = get_commit_free_info(
        green_gib=float(thresholds.get("green_gib", 6.0)),
        yellow_gib=float(thresholds.get("yellow_gib", 2.0)),
        memory_probe_fn=memory_probe_fn,
    )

    # 1. anonymous (zero private cookies)
    if ident == "anonymous":
        if not mem["allow_new_chromium"]:
            return {
                "ok": True,
                "allowed": True,
                "status": "degraded_low_commit",
                "identity": ident,
                "effect": eff,
                "mode": run_mode,
                "provider": "web-gateway" if eff == "read" else "deferred_low_commit",
                "surface_key": "surface:headless:anonymous",
                "requires_new_chromium": False,
                "allow_foreground": False,
                "commit_free": mem,
                "notes": "CommitFree < 2 GiB red line: anonymous read degraded to web-gateway HTTP; new Chromium blocked.",
            }
        return {
            "ok": True,
            "allowed": True,
            "status": "ready" if (has_ab and sys_browser) else "degraded",
            "identity": ident,
            "effect": eff,
            "mode": run_mode,
            "provider": "agent-browser" if has_ab else "web-gateway",
            "driver": "agent-browser" if has_ab else "web-gateway",
            "executable": sys_browser,
            "surface_key": "surface:headless:anonymous",
            "requires_new_chromium": bool(has_ab),
            "serialize_headless": bool(mem["serialize_headless"]),
            "allow_foreground": False,
            "private_cookies_allowed": False,
            "requires_hands_commit": eff == "write",
            "commit_free": mem,
        }

    # 2. account:<platform>:<ref>
    if ident.startswith("account:"):
        binding = store.get_account_binding(ident) if store is not None else None
        if binding is not None:
            if binding["cutover_state"] != "active" and eff == "write":
                return {
                    "ok": False,
                    "allowed": False,
                    "status": "blocked_cutover",
                    "error_code": f"account_cutover_{binding['cutover_state']}",
                    "identity": ident,
                    "effect": eff,
                    "mode": run_mode,
                    "binding": binding,
                }
            surface_key = normalize_surface_key(
                binding.get("surface_key") or f"surface:{binding['provider']}:{binding.get('container_ref') or 'work'}"
            )
            return {
                "ok": True,
                "allowed": True,
                "status": "ready" if binding["health_state"] == "healthy" else binding["health_state"],
                "identity": ident,
                "effect": eff,
                "mode": run_mode,
                "provider": binding["provider"],
                "driver": binding.get("driver") or ("ego-browser" if binding["provider"] == "ego-lite" else "cua-driver"),
                "container_ref": binding.get("container_ref", ""),
                "surface_key": surface_key,
                "allow_foreground": False if run_mode == "unattended" else True,
                "requires_hands_commit": eff == "write",
                "unattended_write_graduated": bool(binding.get("allow_unattended_write")),
                "requires_new_chromium": False,
                "commit_free": mem,
                "binding": binding,
            }

        # Fallback to configured account_im when no explicit account_bindings row exists yet
        im_cfg = cfg.get("account_im") or {}
        prov = str(im_cfg.get("provider") or "ego-lite")
        space_id = int(im_cfg.get("ego_space_id") or 1)
        return {
            "ok": True,
            "allowed": True,
            "status": "ready",
            "identity": ident,
            "effect": eff,
            "mode": run_mode,
            "provider": prov,
            "driver": "ego-browser" if prov == "ego-lite" else "cua-driver",
            "container_ref": f"space:{space_id}" if prov == "ego-lite" else default_profile,
            "surface_key": normalize_surface_key(f"surface:{prov}:work"),
            "allow_foreground": False if run_mode == "unattended" else True,
            "requires_hands_commit": eff == "write",
            "unattended_write_graduated": False,
            "requires_new_chromium": False,
            "commit_free": mem,
        }

    # 3. user_daily (Chrome Default managed window isolation boundary)
    if ident == "user_daily":
        if run_mode == "unattended":
            if eff != "read" or not bool(wp.get("allow_headless_readonly_fallback")):
                return {
                    "ok": False,
                    "allowed": False,
                    "status": "denied",
                    "error_code": "user_daily_unattended_write_denied",
                    "identity": ident,
                    "effect": eff,
                    "mode": run_mode,
                    "notes": "Unattended writes on user_daily (Chrome Default) are denied by default to protect personal cookies/sessions.",
                }
            return {
                "ok": True,
                "allowed": True,
                "status": "ready" if (sys_browser and has_cua) else "degraded",
                "identity": ident,
                "effect": "read",
                "mode": run_mode,
                "provider": "chrome-default-managed-hwnd",
                "driver": "cua-driver",
                "profile_dir": default_profile,
                "surface_key": f"surface:chrome:{default_profile}:work_win",
                "allow_foreground": False,
                "launch_background": True,
                "auto_close_managed_hwnd": True,
                "requires_new_chromium": True,
                "commit_free": mem,
            }
        return {
            "ok": True,
            "allowed": True,
            "status": "ready" if sys_browser else "degraded",
            "identity": ident,
            "effect": eff,
            "mode": run_mode,
            "provider": "chrome-default-managed-hwnd",
            "driver": "cua-driver" if has_cua else "warm-chrome-manual",
            "profile_dir": default_profile,
            "surface_key": f"surface:chrome:{default_profile}:work_win",
            "allow_foreground": run_mode == "explicit_assist",
            "launch_background": True,
            "requires_hands_commit": eff == "write",
            "requires_new_chromium": True,
            "commit_free": mem,
        }

    # 4. desktop_app:<target>
    if ident.startswith("desktop_app:"):
        target = ident.split(":", 1)[1].strip()
        if run_mode == "explicit_assist" and not target:
            raise ValueError("desktop_app:<target> requires a non-empty target app or hwnd.")
        if run_mode == "unattended" and eff != "read":
            return {
                "ok": False,
                "allowed": False,
                "status": "denied",
                "error_code": "desktop_unattended_write_denied",
                "identity": ident,
                "effect": eff,
                "mode": run_mode,
            }
        return {
            "ok": True,
            "allowed": True,
            "status": "ready" if has_cua else "degraded",
            "identity": ident,
            "effect": eff,
            "mode": run_mode,
            "provider": "cua-driver",
            "driver": "cua-driver",
            "target": target,
            "surface_key": "surface:desktop:input" if run_mode == "explicit_assist" else f"surface:desktop:{target or 'bg'}",
            "delivery_mode": "background" if run_mode == "unattended" else "background_first",
            "allow_foreground": run_mode == "explicit_assist",
            "stop_on_user_input_takeover": run_mode == "explicit_assist",
            "requires_hands_commit": eff == "write",
            "requires_new_chromium": False,
            "commit_free": mem,
        }

    raise ValueError(
        f"Unknown identity {identity!r}. Expected 'anonymous', 'user_daily', 'account:<platform>:<ref>', or 'desktop_app:<target>'."
    )

"""Three-layer configuration store, validation, atomic persistence, snapshots, and profile routing."""
from __future__ import annotations

from contextlib import contextmanager
import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Iterator
import uuid

GLOBAL_SCHEMA_VERSION = 3
DEFAULT_GLOBAL_DIRNAME = ".agent-scheduler"
VALID_MODES = ("single_primary", "canary_split", "full_tiered_split")
VALID_AGENTS = ("agy", "dsh", "codex", "claude")
VALID_ADAPTERS = ("standard", "pengbridge")
VALID_TARGET_MODES = ("pool", "direct")
VALID_EFFORTS = ("", "off", "minimal", "low", "medium", "high", "xhigh", "max")
EFFORT_RANK = ("max", "xhigh", "high", "medium", "low", "minimal", "off")
SYSTEM_PROFILES = ("all-agy", "escalation-pro")
PROFILE_META_FIELDS = ("display_name", "description", "best_for", "avoid_for", "cost_speed", "prompt_style")
DEFAULT_PROFILE_META: dict[str, dict[str, str]] = {
    "all-agy": {
        "display_name": "精写创作与视觉档",
        "description": "旗舰模型主力（高智商创作与复杂视觉判断，绝不降级至低智商快模型）。",
        "best_for": "S/A 级小批定制开发信、视觉真伪核查与 AI 制片、高价值商务起草",
        "avoid_for": "大批量低价值网页粗扫与无脑巡检（易浪费旗舰额度）",
        "cost_speed": "旗舰高智商 · 中速",
        "prompt_style": "高上下文商业简报（重事实卡与商务分寸，少机械步骤）",
    },
    "deep-work": {
        "display_name": "体力活与一段巡检档",
        "description": "低成本高并发跑量档（DeepSeek Flash 主力，配合硬契约与 L1 门禁）。",
        "best_for": "广撒网扫客、粗候选初评、收件箱/IM 一段快筛、周报汇总、常规跟进补稿",
        "avoid_for": "高价值单客回信谈判、无事实卡的直接对客定稿、陌生复杂表单发送",
        "cost_speed": "极低成本 · 高并发",
        "prompt_style": "短硬工单式（<= 3 KB 编号步骤 + 必填证据字段 + 硬禁区）",
    },
    "browser-ops": {
        "display_name": "有状态浏览器操作档",
        "description": "高纪律有状态浏览器与多渠道外发档（防误点、严守账号风控与门禁）。",
        "best_for": "已批多渠道队列外发（WA/表单/LinkedIn/FB）、社媒定时发布与回写",
        "avoid_for": "纯静态数据抓取与大批量粗名单网页漫游",
        "cost_speed": "中等成本 · 高纪律",
        "prompt_style": "逐项核销清单（操作前校验目标，遇验证门禁立即停手交接）",
    },
    "escalation-pro": {
        "display_name": "高智商审计与升级档",
        "description": "强逻辑审计、反方证伪与二段升级兜底档（L1 失败重试、红队盲审、真询盘接管）。",
        "best_for": "异模型红队挑刺、选品 Kill-Gate 证伪、真买家回信与询盘研判、熔断兜底",
        "avoid_for": "常规无未读巡检与海量粗筛",
        "cost_speed": "高逻辑强档 · 按需触发",
        "prompt_style": "结构化裁决与证据核对（输出 JSON 评分、硬伤与改法）",
    },
}
MAX_SNAPSHOTS = 30
_AGY_EFFORT_SUFFIX_RE = re.compile(r"-(?:low|medium|high|xhigh)$", re.IGNORECASE)


def agy_model_supports_effort(model: str) -> bool:
    """Return False for compound agy Orchestrator models, which reject CLI --effort flags."""
    return "orchestrator" not in (model or "").strip().lower()


def normalize_agy_model_name(model: str, effort: str = "") -> str:
    """Strip trailing intensity suffixes from agy model IDs when an explicit effort flag is provided."""
    clean = (model or "").strip()
    if not clean:
        return ""
    if (effort or "").strip() and agy_model_supports_effort(clean):
        clean = _AGY_EFFORT_SUFFIX_RE.sub("", clean)
    return clean


def resolve_effort_for_model(
    requested_effort: str,
    fallback_effort: str = "high",
    supported_efforts: list[str] | bool | None = None,
) -> str:
    """Pick a legal reasoning effort for a model, falling back cleanly when unsupported."""
    if supported_efforts is False:
        return ""
    req = (requested_effort or "").strip().lower()
    fb = (fallback_effort or "").strip().lower()
    if isinstance(supported_efforts, list) and supported_efforts:
        norm = [str(e).strip().lower() for e in supported_efforts if str(e).strip()]
        if norm:
            if req in norm:
                return req
            if fb in norm:
                return fb
            for rank in EFFORT_RANK:
                if rank in norm:
                    return rank
            return norm[0]
    return req or fb


def resolve_model_in_catalog(
    requested_model: str,
    provider_models: list[dict[str, Any]] | None,
    *,
    provider_name: str = "",
    prefer_direct: bool = True,
) -> str:
    """Resolve a requested logical model ID against a provider's declared models (exact -> suffix -> alias)."""
    req = (requested_model or "").strip()
    ids = [
        str(m.get("id") or "").strip()
        for m in (provider_models or [])
        if isinstance(m, dict) and str(m.get("id") or "").strip()
    ]
    if not req:
        return ids[0] if ids else ""
    if not ids:
        if provider_name == "deepseek-official" and req == "deepseek-v4.1-flash":
            return "deepseek-flash"
        return req
    if req in ids:
        return req

    suf = f"/{req}"
    direct_matches = [mid for mid in ids if mid.endswith(suf) and not mid.startswith("auto/")]
    auto_matches = [mid for mid in ids if mid == f"auto/{req}" or (mid.startswith("auto/") and mid.endswith(suf))]
    ordered = (direct_matches + auto_matches) if prefer_direct else (auto_matches + direct_matches)
    if ordered:
        return ordered[0]
    if provider_name == "deepseek-official" and req == "deepseek-v4.1-flash" and "deepseek-flash" in ids:
        return "deepseek-flash"
    return req


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def ensure_utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def to_utc_iso(value: dt.datetime | None = None) -> str:
    return ensure_utc(value or utc_now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso(raw: str) -> dt.datetime:
    text = (raw or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return ensure_utc(dt.datetime.fromisoformat(text))


def resolve_global_dir(global_dir: str | Path | None = None) -> Path:
    if global_dir is not None and str(global_dir).strip():
        return Path(global_dir).expanduser().resolve()
    env_home = (os.environ.get("AGENT_SCHEDULER_HOME") or "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / DEFAULT_GLOBAL_DIRNAME).resolve()


@contextmanager
def file_lock(lock_path: Path, timeout_seconds: float = 10.0) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.1, float(timeout_seconds))
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.close(fd)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for lock: {lock_path}")
            time.sleep(0.03)
    try:
        yield
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for attempt in range(6):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 5:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            time.sleep(0.025)


def read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return copy.deepcopy(default)
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return copy.deepcopy(default)


def _health_db_path(gdir: Path) -> Path:
    return gdir / "provider-health.db"


@contextmanager
def open_health_db(global_dir: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    gdir = resolve_global_dir(global_dir)
    gdir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(_health_db_path(gdir)), timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS provider_health (
                provider_key TEXT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'healthy',
                cooldown_until_utc TEXT NOT NULL DEFAULT '',
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                last_error_kind TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                total_calls INTEGER NOT NULL DEFAULT 0,
                total_failures INTEGER NOT NULL DEFAULT 0,
                updated_at_utc TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS task_circuit_breakers (
                repo_slug TEXT NOT NULL,
                task_id TEXT NOT NULL,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                circuit_broken INTEGER NOT NULL DEFAULT 0,
                tripped_at_utc TEXT NOT NULL DEFAULT '',
                tripped_from_profile TEXT NOT NULL DEFAULT '',
                last_reason TEXT NOT NULL DEFAULT '',
                updated_at_utc TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (repo_slug, task_id)
            );
            CREATE TABLE IF NOT EXISTS config_audit (
                audit_id TEXT PRIMARY KEY,
                created_at_utc TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                snapshot_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS audit_runs (
                audit_run_id TEXT PRIMARY KEY,
                repo_slug TEXT NOT NULL,
                task_id TEXT NOT NULL,
                slot_key TEXT NOT NULL DEFAULT '',
                routing_reason TEXT NOT NULL DEFAULT '',
                profile_used TEXT NOT NULL DEFAULT '',
                agent_used TEXT NOT NULL DEFAULT '',
                provider_used TEXT NOT NULL DEFAULT '',
                model_used TEXT NOT NULL DEFAULT '',
                effort_used TEXT NOT NULL DEFAULT '',
                elapsed_sec REAL NOT NULL DEFAULT 0.0,
                l1_passed INTEGER NOT NULL DEFAULT 1,
                l1_score INTEGER NOT NULL DEFAULT 100,
                l1_hard_fails_json TEXT NOT NULL DEFAULT '[]',
                l1_anomaly_flags_json TEXT NOT NULL DEFAULT '[]',
                retried_same_profile INTEGER NOT NULL DEFAULT 0,
                escalated INTEGER NOT NULL DEFAULT 0,
                escalation_profile TEXT NOT NULL DEFAULT '',
                l2_invoked INTEGER NOT NULL DEFAULT 0,
                l2_verdict TEXT NOT NULL DEFAULT '',
                l2_reason TEXT NOT NULL DEFAULT '',
                final_status TEXT NOT NULL DEFAULT 'succeeded',
                summary TEXT NOT NULL DEFAULT '',
                created_at_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS l3_spot_audits (
                spot_id TEXT PRIMARY KEY,
                audit_run_id TEXT NOT NULL,
                repo_slug TEXT NOT NULL,
                task_id TEXT NOT NULL,
                profile_used TEXT NOT NULL DEFAULT '',
                reviewer_profile TEXT NOT NULL DEFAULT '',
                score INTEGER NOT NULL DEFAULT 0,
                notes TEXT NOT NULL DEFAULT '',
                created_at_utc TEXT NOT NULL
            );
            """
        )
        conn.commit()
        yield conn
    finally:
        conn.close()


def default_global_config() -> dict[str, Any]:
    return {
        "schema_version": GLOBAL_SCHEMA_VERSION,
        "mode": "single_primary",
        "single_primary_profile": "all-agy",
        "default_escalation_profile": "escalation-pro",
        "cooldown_minutes_rate_limit": 30,
        "cooldown_minutes_error": 15,
        "auto_circuit_break_after": 2,
        "provider_settings": {
            "dsh:xcodexs02x": {"enabled": True, "max_concurrency": 2},
            "dsh:qimux03x": {"enabled": True, "max_concurrency": 2},
            "dsh:codekey": {"enabled": True, "max_concurrency": 2},
            "dsh:codekey-copy": {"enabled": False, "max_concurrency": 2, "disabled_reason": "403_balance"},
            "dsh:deepseek-official": {"enabled": False, "max_concurrency": 2},
            "agy:native": {"enabled": True, "max_concurrency": 4},
            "claude:gateway": {"enabled": True, "max_concurrency": 4},
            "codex:gateway": {"enabled": True, "max_concurrency": 2},
        },
        "provider_pools": {
            "dsh_default": {
                "agent": "dsh",
                "display_name": "DeepSeek Flash 日常池",
                "auto_discover": False,
                "routes": [
                    {
                        "id": "r1",
                        "provider": "xcodexs02x",
                        "model": "deepseek-v4.1-flash",
                        "effort": "max",
                        "enabled": True,
                        "max_concurrency": 2,
                        "priority": 1,
                    },
                    {
                        "id": "r2",
                        "provider": "qimux03x",
                        "model": "deepseek-v4.1-flash",
                        "effort": "max",
                        "enabled": True,
                        "max_concurrency": 2,
                        "priority": 2,
                    },
                    {
                        "id": "r3",
                        "provider": "codekey",
                        "model": "deepseek-v4.1-flash",
                        "effort": "max",
                        "enabled": True,
                        "max_concurrency": 2,
                        "priority": 3,
                    },
                    {
                        "id": "r4",
                        "provider": "codekey-copy",
                        "model": "deepseek-v4.1-flash",
                        "effort": "max",
                        "enabled": False,
                        "max_concurrency": 2,
                        "priority": 4,
                        "disabled_reason": "403_balance",
                    },
                    {
                        "id": "r5",
                        "provider": "deepseek-official",
                        "model": "deepseek-flash",
                        "effort": "max",
                        "enabled": False,
                        "max_concurrency": 2,
                        "priority": 99,
                    },
                ],
            }
        },
        "profiles": {
            "all-agy": {
                **DEFAULT_PROFILE_META["all-agy"],
                "targets": [
                    {
                        "id": "agy-primary",
                        "agent": "agy",
                        "route_mode": "direct",
                        "provider": "native",
                        "model": "gemini-4-neon",
                        "effort": "high",
                        "enabled": True,
                        "mode": "accept-edits",
                        "skip_permissions": True,
                    },
                    {
                        "id": "dsh-backup",
                        "agent": "dsh",
                        "route_mode": "pool",
                        "provider_pool": "dsh_default",
                        "model": "",
                        "effort": "",
                        "enabled": True,
                    },
                    {
                        "id": "claude-backup",
                        "agent": "claude",
                        "route_mode": "direct",
                        "provider": "gateway",
                        "model": "opus",
                        "effort": "max",
                        "enabled": True,
                        "permission_mode": "bypassPermissions",
                    },
                ],
            },
            "deep-work": {
                **DEFAULT_PROFILE_META["deep-work"],
                "targets": [
                    {
                        "id": "dsh-primary",
                        "agent": "dsh",
                        "route_mode": "pool",
                        "provider_pool": "dsh_default",
                        "model": "",
                        "effort": "",
                        "enabled": True,
                    },
                    {
                        "id": "agy-fallback",
                        "agent": "agy",
                        "route_mode": "direct",
                        "provider": "native",
                        "model": "gemini-4-neon",
                        "effort": "high",
                        "enabled": True,
                        "mode": "accept-edits",
                        "skip_permissions": True,
                    },
                    {
                        "id": "claude-fallback",
                        "agent": "claude",
                        "route_mode": "direct",
                        "provider": "gateway",
                        "model": "opus",
                        "effort": "max",
                        "enabled": True,
                        "permission_mode": "bypassPermissions",
                    },
                ],
            },
            "escalation-pro": {
                **DEFAULT_PROFILE_META["escalation-pro"],
                "targets": [
                    {
                        "id": "agy-esc",
                        "agent": "agy",
                        "route_mode": "direct",
                        "provider": "native",
                        "model": "gemini-4-neon",
                        "effort": "high",
                        "enabled": True,
                        "mode": "accept-edits",
                        "skip_permissions": True,
                    },
                    {
                        "id": "claude-esc",
                        "agent": "claude",
                        "route_mode": "direct",
                        "provider": "gateway",
                        "model": "opus",
                        "effort": "max",
                        "enabled": True,
                        "permission_mode": "bypassPermissions",
                    },
                    {
                        "id": "dsh-esc",
                        "agent": "dsh",
                        "route_mode": "pool",
                        "provider_pool": "dsh_default",
                        "model": "",
                        "effort": "max",
                        "enabled": True,
                    },
                ],
            },
        },
        "repos": {},
        "canary_tasks": {},
        "task_routes": {},
    }


def normalize_provider_name(agent: str, provider: str) -> str:
    """Normalize legacy gateway aliases (e.g. cc-switch -> gateway) for gateway-backed agents."""
    ag = (agent or "").strip().lower()
    pv = (provider or "").strip()
    if ag in {"claude", "codex"} and pv.lower() in {"", "cc-switch", "default", "local-gateway"}:
        return "gateway"
    if ag == "agy" and not pv:
        return "native"
    return pv


def _default_provider_for_agent(agent: str) -> str:
    if agent == "agy":
        return "native"
    if agent in {"claude", "codex"}:
        return "gateway"
    return ""


def _normalize_target_entry(tgt: dict[str, Any], idx: int) -> dict[str, Any]:
    out = copy.deepcopy(tgt)
    agent = str(out.get("agent") or "dsh").strip().lower()
    if agent in VALID_AGENTS:
        out["agent"] = agent
    if not str(out.get("id") or "").strip():
        out["id"] = f"{agent}-{idx + 1}"
    raw_rmode = str(out.get("route_mode") or "").strip().lower()
    raw_legacy_mode = str(out.get("mode") or "").strip().lower()
    pool_name = str(out.get("provider_pool") or "").strip()
    if raw_rmode in VALID_TARGET_MODES:
        tmode = raw_rmode
    elif raw_legacy_mode in VALID_TARGET_MODES:
        tmode = raw_legacy_mode
        out.pop("mode", None)
    elif pool_name:
        tmode = "pool"
    else:
        tmode = "direct"

    # Keep agy's CLI execution mode ('accept-edits' / 'auto' / 'plan') in out['mode']
    if agent == "agy" and (not str(out.get("mode") or "").strip() or out.get("mode") in VALID_TARGET_MODES):
        out["mode"] = str(out.get("mode_exec") or "accept-edits")
        out.pop("mode_exec", None)
    out["route_mode"] = tmode

    if tmode == "pool":
        out["provider_pool"] = pool_name
        out.pop("provider", None)
    else:
        raw_prov = str(out.get("provider") or _default_provider_for_agent(agent)).strip()
        out["provider"] = normalize_provider_name(agent, raw_prov)
        out.pop("provider_pool", None)
    if "enabled" not in out:
        out["enabled"] = True
    else:
        out["enabled"] = bool(out["enabled"])
    return out


def _normalize_pool_entry(pool_name: str, pool_cfg: Any, ps_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
    pobj = copy.deepcopy(pool_cfg) if isinstance(pool_cfg, dict) else {}
    agent = str(pobj.get("agent") or "dsh").strip().lower()
    if agent not in VALID_AGENTS:
        agent = "dsh"
    display_name = str(pobj.get("display_name") or pool_name).strip()
    auto_disc = bool(pobj["auto_discover"]) if "auto_discover" in pobj else False
    raw_routes = pobj.get("routes") if isinstance(pobj.get("routes"), list) else []
    norm_routes: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for idx, rt in enumerate(raw_routes, start=1):
        if not isinstance(rt, dict):
            continue
        prov = str(rt.get("provider") or "").strip()
        if not prov:
            continue
        rid = str(rt.get("id") or "").strip()
        if not rid or rid in used_ids:
            seq = idx
            while f"r{seq}" in used_ids:
                seq += 1
            rid = f"r{seq}"
        used_ids.add(rid)
        model = str(rt.get("model") or "").strip()
        if not model:
            if agent == "dsh":
                model = "deepseek-flash" if prov == "deepseek-official" else "deepseek-v4.1-flash"
            elif agent == "agy":
                model = "gemini-4-neon"
            elif agent == "claude":
                model = "opus"
            elif agent == "codex":
                model = "gpt-6.1-sol"
        eff = str(rt.get("effort") if rt.get("effort") is not None else "max").strip().lower()
        prio = int(rt.get("priority", idx)) if str(rt.get("priority", "")).strip() else idx
        conc = int(rt.get("max_concurrency", 2)) if str(rt.get("max_concurrency", "")).strip() else 2
        item: dict[str, Any] = {
            "id": rid,
            "provider": prov,
            "model": model,
            "effort": eff,
            "enabled": bool(rt.get("enabled", True)),
            "max_concurrency": max(1, conc),
            "priority": prio,
        }
        if str(rt.get("disabled_reason") or "").strip():
            item["disabled_reason"] = str(rt["disabled_reason"]).strip()
        norm_routes.append(item)

        pkey = f"{agent}:{prov}"
        if pkey not in ps_map:
            entry_ps: dict[str, Any] = {
                "enabled": bool(item["enabled"]),
                "max_concurrency": item["max_concurrency"],
            }
            if item.get("disabled_reason"):
                entry_ps["disabled_reason"] = item["disabled_reason"]
            ps_map[pkey] = entry_ps

    return {
        "agent": agent,
        "display_name": display_name,
        "auto_discover": auto_disc,
        "routes": norm_routes,
    }


def _merge_with_defaults(raw: Any) -> dict[str, Any]:
    merged = default_global_config()
    if not isinstance(raw, dict):
        return merged

    merged_ps = copy.deepcopy(merged.get("provider_settings") or {})
    if isinstance(raw.get("provider_settings"), dict):
        for pkey, pval in raw["provider_settings"].items():
            if isinstance(pval, dict) and str(pkey).strip():
                merged_ps[str(pkey).strip()] = {
                    "enabled": bool(pval.get("enabled", True)),
                    "max_concurrency": max(1, int(pval.get("max_concurrency", 2))),
                    **({"disabled_reason": str(pval["disabled_reason"]).strip()} if str(pval.get("disabled_reason") or "").strip() else {}),
                }
    elif isinstance(raw.get("provider_pools"), dict):
        # Legacy v2 file without explicit provider_settings: backfill directly from raw pool routes first
        for pcfg in raw["provider_pools"].values():
            if not isinstance(pcfg, dict):
                continue
            p_agent = str(pcfg.get("agent") or "dsh").strip().lower()
            for rt in pcfg.get("routes") or []:
                if isinstance(rt, dict) and str(rt.get("provider") or "").strip():
                    pkey = f"{p_agent}:{str(rt['provider']).strip()}"
                    if pkey not in merged_ps or pkey in default_global_config()["provider_settings"]:
                        ps_item: dict[str, Any] = {
                            "enabled": bool(rt.get("enabled", True)),
                            "max_concurrency": max(1, int(rt.get("max_concurrency", 2))),
                        }
                        if str(rt.get("disabled_reason") or "").strip():
                            ps_item["disabled_reason"] = str(rt["disabled_reason"]).strip()
                        merged_ps[pkey] = ps_item

    for key, val in raw.items():
        if key == "provider_settings":
            continue
        if key == "profiles" and isinstance(val, dict):
            profs = copy.deepcopy(val)
            if not profs:
                profs = copy.deepcopy(merged["profiles"])
            else:
                required_profs = set(SYSTEM_PROFILES)
                prim_name = str(raw.get("single_primary_profile") or "").strip()
                esc_name = str(raw.get("default_escalation_profile") or "").strip()
                if prim_name in merged["profiles"]:
                    required_profs.add(prim_name)
                if esc_name in merged["profiles"]:
                    required_profs.add(esc_name)
                for pname in required_profs:
                    if pname not in profs and pname in merged["profiles"]:
                        profs[pname] = copy.deepcopy(merged["profiles"][pname])
            for pname, pdata in list(profs.items()):
                if isinstance(pdata, dict):
                    defaults_meta = DEFAULT_PROFILE_META.get(pname, {})
                    for mf in PROFILE_META_FIELDS:
                        cur_v = str(pdata.get(mf) or "").strip()
                        if not cur_v and defaults_meta.get(mf):
                            pdata[mf] = defaults_meta[mf]
                        elif mf in pdata:
                            pdata[mf] = cur_v
                    if isinstance(pdata.get("targets"), list):
                        pdata["targets"] = [
                            _normalize_target_entry(t, idx)
                            for idx, t in enumerate(pdata["targets"])
                            if isinstance(t, dict)
                        ]
            merged["profiles"] = profs
        elif key == "provider_pools" and isinstance(val, dict):
            pools: dict[str, Any] = {}
            for pool_name, pool_val in val.items():
                pools[str(pool_name)] = _normalize_pool_entry(str(pool_name), pool_val, merged_ps)
            # Only backfill legacy default pools if an active profile actually references them
            referenced_pools: set[str] = set()
            raw_profs = raw.get("profiles") if isinstance(raw.get("profiles"), dict) else merged.get("profiles") or {}
            for pobj in raw_profs.values():
                if isinstance(pobj, dict):
                    for t in pobj.get("targets") or []:
                        if isinstance(t, dict) and str(t.get("route_mode") or "").lower() == "pool" and t.get("provider_pool"):
                            referenced_pools.add(str(t["provider_pool"]))
            for kpool, vpool in merged["provider_pools"].items():
                if kpool not in pools and kpool in referenced_pools:
                    pools[kpool] = copy.deepcopy(vpool)
            merged["provider_pools"] = pools
        else:
            merged[key] = copy.deepcopy(val)

    merged["provider_settings"] = merged_ps
    merged["schema_version"] = GLOBAL_SCHEMA_VERSION
    return merged


def validate_global_config(cfg: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not isinstance(cfg, dict):
        return ["global config must be a JSON object"]

    mode = str(cfg.get("mode") or "")
    if mode not in VALID_MODES:
        errors.append(f"invalid mode {mode!r}; expected one of {VALID_MODES}")

    profiles = cfg.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        errors.append("profiles must be a non-empty object")
        return errors

    prim = str(cfg.get("single_primary_profile") or "")
    if prim not in profiles:
        errors.append(f"single_primary_profile {prim!r} missing from profiles")

    esc = str(cfg.get("default_escalation_profile") or "")
    if esc not in profiles:
        errors.append(f"default_escalation_profile {esc!r} missing from profiles")

    pools = cfg.get("provider_pools")
    if not isinstance(pools, dict):
        errors.append("provider_pools must be an object")
        pools = {}

    ps_map = cfg.get("provider_settings")
    if ps_map is not None:
        if not isinstance(ps_map, dict):
            errors.append("provider_settings must be an object")
        else:
            for pkey, pval in ps_map.items():
                if not isinstance(pval, dict):
                    errors.append(f"provider_settings[{pkey!r}] must be an object")
                    continue
                try:
                    mc = int(pval.get("max_concurrency", 2))
                except (TypeError, ValueError):
                    mc = 0
                if mc < 1:
                    errors.append(f"provider_settings[{pkey!r}] max_concurrency must be >= 1")

    for pool_name, pool_cfg in pools.items():
        if not isinstance(pool_cfg, dict):
            errors.append(f"provider_pool {pool_name!r} must be an object")
            continue
        p_agent = str(pool_cfg.get("agent") or "dsh").strip().lower()
        if p_agent not in VALID_AGENTS:
            errors.append(f"provider_pool {pool_name!r} has invalid agent {p_agent!r}")
        routes = pool_cfg.get("routes")
        if not isinstance(routes, list):
            errors.append(f"provider_pool {pool_name!r}.routes must be a list")
            continue
        seen_rids: set[str] = set()
        for idx, rt in enumerate(routes):
            if not isinstance(rt, dict) or not str(rt.get("provider") or "").strip():
                errors.append(f"provider_pool {pool_name!r} route[{idx}] missing provider")
                continue
            rid = str(rt.get("id") or "").strip()
            if rid:
                if rid in seen_rids:
                    errors.append(f"provider_pool {pool_name!r} duplicate route id {rid!r}")
                seen_rids.add(rid)
            try:
                mc = int(rt.get("max_concurrency", 2))
            except (TypeError, ValueError):
                mc = 0
            if mc < 1:
                errors.append(f"provider_pool {pool_name!r} route {rt['provider']!r} max_concurrency must be >= 1")

    for pname, pdata in profiles.items():
        if not isinstance(pdata, dict):
            errors.append(f"profile {pname!r} must be an object")
            continue
        targets = pdata.get("targets")
        if not isinstance(targets, list) or not targets:
            errors.append(f"profile {pname!r} targets must be a non-empty list")
            continue
        seen_ids: set[str] = set()
        for idx, tgt in enumerate(targets):
            if not isinstance(tgt, dict):
                errors.append(f"profile {pname!r} target[{idx}] must be an object")
                continue
            tid = str(tgt.get("id") or f"{tgt.get('agent', 'target')}-{idx}")
            if tid in seen_ids:
                errors.append(f"profile {pname!r} duplicate target id {tid!r}")
            seen_ids.add(tid)
            agent = str(tgt.get("agent") or "").strip().lower()
            if agent not in VALID_AGENTS:
                errors.append(f"profile {pname!r} target {tid!r} has invalid agent {agent!r}")
                continue
            pool_name = str(tgt.get("provider_pool") or "").strip()
            tmode = str(tgt.get("route_mode") or ("pool" if pool_name else "direct")).strip().lower()
            if tmode == "pool":
                if not pool_name or pool_name not in pools:
                    errors.append(f"profile {pname!r} target {tid!r} references missing provider_pool {pool_name!r}")
                else:
                    pool_agent = str((pools[pool_name] or {}).get("agent") or "dsh").strip().lower()
                    if pool_agent != agent:
                        errors.append(
                            f"profile {pname!r} target {tid!r} agent {agent!r} does not match pool {pool_name!r} agent {pool_agent!r}"
                        )
            elif tmode == "direct":
                if not str(tgt.get("provider") or _default_provider_for_agent(agent)).strip():
                    errors.append(f"profile {pname!r} direct target {tid!r} missing provider")
            else:
                errors.append(f"profile {pname!r} target {tid!r} has invalid mode {tmode!r}")

    task_routes = cfg.get("task_routes")
    if isinstance(task_routes, dict):
        for slug, by_task in task_routes.items():
            if not isinstance(by_task, dict):
                errors.append(f"task_routes[{slug!r}] must be an object")
                continue
            for tid, rcfg in by_task.items():
                if not isinstance(rcfg, dict):
                    errors.append(f"task_routes[{slug!r}][{tid!r}] must be an object")
                    continue
                p_ref = str(rcfg.get("profile") or "").strip()
                if p_ref and p_ref not in profiles:
                    errors.append(f"task_routes[{slug!r}][{tid!r}] unknown profile {p_ref!r}")
                e_ref = str(rcfg.get("escalation_profile") or "").strip()
                if e_ref and e_ref not in profiles:
                    errors.append(f"task_routes[{slug!r}][{tid!r}] unknown escalation_profile {e_ref!r}")

    repos = cfg.get("repos")
    if isinstance(repos, dict):
        for slug, rmeta in repos.items():
            if not isinstance(rmeta, dict) or not str(rmeta.get("path") or "").strip():
                errors.append(f"repos[{slug!r}] missing path")
                continue
            adapter = str(rmeta.get("adapter") or "standard")
            if adapter not in VALID_ADAPTERS:
                errors.append(f"repos[{slug!r}] invalid adapter {adapter!r}")

    return errors


def load_global_config(
    global_dir: str | Path | None = None,
    *,
    create_if_missing: bool = False,
) -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    cfg_path = gdir / "global.json"
    if not cfg_path.is_file():
        cfg = default_global_config()
        if create_if_missing:
            save_global_config(gdir, cfg, actor="system", reason="init_default", create_snapshot=False)
        return cfg
    raw = read_json(cfg_path, {})
    return _merge_with_defaults(raw)


def _record_config_audit(
    global_dir: Path,
    *,
    actor: str,
    action: str,
    reason: str,
    snapshot_id: str,
) -> None:
    try:
        with open_health_db(global_dir) as conn:
            conn.execute(
                """
                INSERT INTO config_audit (audit_id, created_at_utc, actor, action, reason, snapshot_id)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    f"cfg-{uuid.uuid4().hex[:10]}",
                    to_utc_iso(),
                    actor or "cli",
                    action or "save",
                    reason or "",
                    snapshot_id or "",
                ),
            )
            conn.commit()
    except sqlite3.Error:
        pass


def save_global_config(
    global_dir: str | Path | None,
    cfg: dict[str, Any],
    *,
    actor: str = "cli",
    reason: str = "update",
    create_snapshot: bool = True,
) -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    normalized = _merge_with_defaults(cfg)
    errors = validate_global_config(normalized)
    if errors:
        raise ValueError("Invalid global config: " + "; ".join(errors))

    cfg_path = gdir / "global.json"
    snap_dir = gdir / "snapshots"
    snap_id = ""
    with file_lock(gdir / "global.json.lock"):
        if create_snapshot and cfg_path.is_file():
            old_cfg = read_json(cfg_path, {})
            if old_cfg:
                snap_id = f"{utc_now().strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
                snap_payload = {
                    "snapshot_id": snap_id,
                    "created_at_utc": to_utc_iso(),
                    "actor": actor or "cli",
                    "reason": reason or "update",
                    "config": old_cfg,
                }
                write_json_atomic(snap_dir / f"{snap_id}.json", snap_payload)
                existing_snaps = sorted(snap_dir.glob("*.json"))
                for stale in existing_snaps[:-MAX_SNAPSHOTS]:
                    try:
                        stale.unlink()
                    except OSError:
                        pass
        write_json_atomic(cfg_path, normalized)
    _record_config_audit(gdir, actor=actor, action=reason or "save", reason=reason, snapshot_id=snap_id)
    return {"ok": True, "global_dir": str(gdir), "config_path": str(cfg_path), "snapshot_id": snap_id}


def list_config_snapshots(global_dir: str | Path | None = None) -> list[dict[str, Any]]:
    gdir = resolve_global_dir(global_dir)
    snap_dir = gdir / "snapshots"
    if not snap_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(snap_dir.glob("*.json"), reverse=True):
        raw = read_json(path, {})
        if isinstance(raw, dict) and raw.get("config"):
            items.append(
                {
                    "snapshot_id": str(raw.get("snapshot_id") or path.stem),
                    "created_at_utc": str(raw.get("created_at_utc") or ""),
                    "actor": str(raw.get("actor") or ""),
                    "reason": str(raw.get("reason") or ""),
                    "path": str(path),
                }
            )
    return items


def rollback_global_config(
    global_dir: str | Path | None = None,
    snapshot_id: str = "",
    *,
    actor: str = "cli",
) -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    snaps = list_config_snapshots(gdir)
    if not snaps:
        return {"ok": False, "error": "No snapshots available to rollback"}
    chosen = snaps[0] if not snapshot_id else next((s for s in snaps if s["snapshot_id"] == snapshot_id), None)
    if not chosen:
        return {"ok": False, "error": f"Unknown snapshot_id: {snapshot_id}"}
    raw = read_json(Path(chosen["path"]), {})
    restored_cfg = raw.get("config")
    if not isinstance(restored_cfg, dict):
        return {"ok": False, "error": f"Corrupt snapshot: {chosen['snapshot_id']}"}
    save_res = save_global_config(
        gdir,
        restored_cfg,
        actor=actor,
        reason=f"rollback:{chosen['snapshot_id']}",
        create_snapshot=True,
    )
    return {
        "ok": True,
        "rolled_back_to": chosen["snapshot_id"],
        "backup_before_rollback": save_res["snapshot_id"],
        "config_path": save_res["config_path"],
    }


def make_repo_slug(repo_path: str | Path, explicit_slug: str = "") -> str:
    if (explicit_slug or "").strip():
        clean = re.sub(r"[^a-zA-Z0-9_-]+", "-", explicit_slug.strip()).strip("-").lower()
        return clean or "repo"
    resolved = Path(repo_path).expanduser().resolve()
    base = re.sub(r"[^a-zA-Z0-9_-]+", "-", resolved.name).strip("-").lower() or "repo"
    return base


def register_repo(
    global_dir: str | Path | None,
    repo_path: str | Path,
    *,
    slug: str = "",
    adapter: str = "standard",
    state_rel: str = "",
    actor: str = "cli",
) -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    resolved = Path(repo_path).expanduser().resolve()
    adp = (adapter or "standard").strip().lower()
    if adp not in VALID_ADAPTERS:
        raise ValueError(f"Unsupported adapter: {adapter}")
    rslug = make_repo_slug(resolved, slug)
    cfg = load_global_config(gdir, create_if_missing=True)
    repos = cfg.setdefault("repos", {})
    existing = repos.get(rslug)
    if existing and Path(existing["path"]).resolve() != resolved and not (slug or "").strip():
        digest = hashlib.sha1(str(resolved).encode("utf-8")).hexdigest()[:6]
        rslug = f"{rslug}-{digest}"
    default_rel = ".soho-state" if adp == "pengbridge" else ".agent-scheduler"
    repos[rslug] = {
        "slug": rslug,
        "path": str(resolved),
        "adapter": adp,
        "state_rel": (state_rel or default_rel).strip(),
        "registered_at_utc": to_utc_iso(),
    }
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"register_repo:{rslug}")
    return {"ok": True, "slug": rslug, "repo": repos[rslug], "snapshot_id": save_res["snapshot_id"]}


def unregister_repo(global_dir: str | Path | None, slug: str, *, actor: str = "cli") -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    repos = cfg.get("repos") or {}
    if slug not in repos:
        return {"ok": False, "error": f"Unknown repo slug: {slug}"}
    removed = repos.pop(slug)
    (cfg.get("canary_tasks") or {}).pop(slug, None)
    (cfg.get("task_routes") or {}).pop(slug, None)
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"unregister_repo:{slug}")
    return {"ok": True, "removed": removed, "snapshot_id": save_res["snapshot_id"]}


def set_global_mode(
    global_dir: str | Path | None,
    mode: str,
    *,
    primary_profile: str = "",
    actor: str = "cli",
) -> dict[str, Any]:
    m = (mode or "").strip()
    if m not in VALID_MODES:
        raise ValueError(f"Invalid mode {mode!r}; valid={VALID_MODES}")
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    cfg["mode"] = m
    if (primary_profile or "").strip():
        cfg["single_primary_profile"] = primary_profile.strip()
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"set_mode:{m}")
    return {
        "ok": True,
        "mode": cfg["mode"],
        "single_primary_profile": cfg["single_primary_profile"],
        "snapshot_id": save_res["snapshot_id"],
    }


def set_task_route(
    global_dir: str | Path | None,
    repo_slug: str,
    task_id: str,
    *,
    profile: str = "",
    escalation_profile: str = "",
    enabled: bool | None = None,
    actor: str = "cli",
) -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    routes = cfg.setdefault("task_routes", {}).setdefault(repo_slug, {})
    cur = dict(routes.get(task_id) or {})
    if (profile or "").strip():
        cur["profile"] = profile.strip()
    if (escalation_profile or "").strip():
        cur["escalation_profile"] = escalation_profile.strip()
    if enabled is not None:
        cur["enabled"] = bool(enabled)
    routes[task_id] = cur
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"set_task_route:{repo_slug}/{task_id}")
    return {"ok": True, "repo_slug": repo_slug, "task_id": task_id, "route": cur, "snapshot_id": save_res["snapshot_id"]}


def set_canary_task(
    global_dir: str | Path | None,
    repo_slug: str,
    task_id: str,
    *,
    in_canary: bool,
    actor: str = "cli",
) -> dict[str, Any]:
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    canaries = cfg.setdefault("canary_tasks", {})
    lst = [str(x) for x in (canaries.get(repo_slug) or []) if str(x)]
    if in_canary and task_id not in lst:
        lst.append(task_id)
    elif not in_canary:
        lst = [x for x in lst if x != task_id]
    canaries[repo_slug] = lst
    save_res = save_global_config(
        gdir,
        cfg,
        actor=actor,
        reason=f"canary:{'add' if in_canary else 'remove'}:{repo_slug}/{task_id}",
    )
    return {"ok": True, "repo_slug": repo_slug, "canary_tasks": lst, "snapshot_id": save_res["snapshot_id"]}


def cleanup_task_global_refs(
    global_dir: str | Path | None,
    repo_slug: str,
    task_id: str,
    *,
    actor: str = "cli",
) -> dict[str, Any]:
    """Remove retired/deleted task references from canary_tasks and task_routes cleanly."""
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    removed_canary = False
    removed_route = False

    canaries = cfg.setdefault("canary_tasks", {})
    cur_c = [str(x) for x in (canaries.get(repo_slug) or []) if str(x)]
    if task_id in cur_c:
        canaries[repo_slug] = [x for x in cur_c if x != task_id]
        removed_canary = True

    routes = cfg.setdefault("task_routes", {}).get(repo_slug)
    if isinstance(routes, dict) and task_id in routes:
        routes.pop(task_id, None)
        removed_route = True

    snapshot_id = ""
    if removed_canary or removed_route:
        save_res = save_global_config(
            gdir,
            cfg,
            actor=actor,
            reason=f"cleanup_retired:{repo_slug}/{task_id}",
        )
        snapshot_id = save_res["snapshot_id"]
    return {
        "ok": True,
        "repo_slug": repo_slug,
        "task_id": task_id,
        "removed_canary": removed_canary,
        "removed_route": removed_route,
        "snapshot_id": snapshot_id,
    }


def clean_stale_canary_tasks(
    global_dir: str | Path | None,
    repo_slug: str,
    active_enabled_task_ids: set[str],
    *,
    actor: str = "cli",
) -> dict[str, Any]:
    """Strip disabled or retired task IDs from canary_tasks[repo_slug]."""
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    canaries = cfg.setdefault("canary_tasks", {})
    cur = [str(x) for x in (canaries.get(repo_slug) or []) if str(x)]
    kept = [x for x in cur if x in active_enabled_task_ids]
    removed = [x for x in cur if x not in active_enabled_task_ids]
    snapshot_id = ""
    if removed:
        canaries[repo_slug] = kept
        save_res = save_global_config(
            gdir,
            cfg,
            actor=actor,
            reason=f"clean_stale_canary:{repo_slug}({len(removed)})",
        )
        snapshot_id = save_res["snapshot_id"]
    return {"ok": True, "repo_slug": repo_slug, "removed": removed, "kept": kept, "snapshot_id": snapshot_id}


def resolve_effective_profile(
    global_cfg: dict[str, Any],
    *,
    repo_slug: str,
    task_id: str,
    task_entry: dict[str, Any] | None = None,
    circuit_broken: bool = False,
    force_profile: str = "",
) -> dict[str, Any]:
    profiles = global_cfg.get("profiles") or {}
    primary_name = str(global_cfg.get("single_primary_profile") or "all-agy")
    default_esc = str(global_cfg.get("default_escalation_profile") or "escalation-pro")
    mode = str(global_cfg.get("mode") or "single_primary")
    route = ((global_cfg.get("task_routes") or {}).get(repo_slug) or {}).get(task_id) or {}
    entry = task_entry or {}

    configured_profile = (
        str(route.get("profile") or "").strip()
        or str(entry.get("default_profile") or "").strip()
        or primary_name
    )
    esc_profile = (
        str(route.get("escalation_profile") or "").strip()
        or str(entry.get("escalation_profile") or "").strip()
        or default_esc
    )
    if esc_profile not in profiles:
        esc_profile = default_esc

    if force_profile and force_profile in profiles:
        chosen = force_profile
        reason = "forced_profile"
    elif circuit_broken:
        chosen = primary_name if primary_name in profiles else configured_profile
        reason = "circuit_breaker_primary"
    elif mode == "single_primary":
        chosen = primary_name if primary_name in profiles else configured_profile
        reason = "mode:single_primary"
    elif mode == "canary_split":
        canaries = set(str(x) for x in ((global_cfg.get("canary_tasks") or {}).get(repo_slug) or []))
        if task_id in canaries or route.get("canary") is True:
            chosen = configured_profile if configured_profile in profiles else primary_name
            reason = "mode:canary_selected"
        else:
            chosen = primary_name if primary_name in profiles else configured_profile
            reason = "mode:canary_non_canary_primary"
    else:
        chosen = configured_profile if configured_profile in profiles else primary_name
        reason = "mode:full_tiered_split"

    prof_obj = copy.deepcopy(profiles.get(chosen) or {"targets": []})
    all_targets = [copy.deepcopy(t) for t in (prof_obj.get("targets") or []) if isinstance(t, dict)]
    enabled_targets = [t for t in all_targets if t.get("enabled", True)]
    return {
        "mode": mode,
        "profile_name": chosen,
        "escalation_profile": esc_profile,
        "primary_profile": primary_name,
        "configured_profile": configured_profile,
        "routing_reason": reason,
        "targets": enabled_targets,
        "all_targets": all_targets,
        "route_enabled": route.get("enabled", True),
    }


def _resequence_pool_routes(routes: list[dict[str, Any]]) -> None:
    for idx, rt in enumerate(routes, start=1):
        rt["priority"] = idx


def _slugify_id(raw: str, prefix: str = "item") -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "-", (raw or "").strip()).strip("-").lower()
    return clean or f"{prefix}-{uuid.uuid4().hex[:6]}"


def set_provider_setting(
    global_dir: str | Path | None,
    provider_key: str,
    *,
    enabled: bool | None = None,
    max_concurrency: int | None = None,
    disabled_reason: str | None = None,
    actor: str = "cli",
) -> dict[str, Any]:
    pkey = (provider_key or "").strip()
    if ":" not in pkey:
        pkey = f"dsh:{pkey}"
    agent, prov = pkey.split(":", 1)
    if agent not in VALID_AGENTS or not prov.strip():
        raise ValueError(f"Invalid provider_key {provider_key!r}; expected '<agent>:<provider>'")

    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    ps_map = cfg.setdefault("provider_settings", {})
    cur = dict(ps_map.get(pkey) or {"enabled": True, "max_concurrency": 2})
    if enabled is not None:
        cur["enabled"] = bool(enabled)
        if enabled:
            cur.pop("disabled_reason", None)
    if max_concurrency is not None:
        cur["max_concurrency"] = max(1, int(max_concurrency))
    if disabled_reason is not None:
        if disabled_reason.strip():
            cur["disabled_reason"] = disabled_reason.strip()
        else:
            cur.pop("disabled_reason", None)
    ps_map[pkey] = cur

    # Keep matching pool routes' max_concurrency aligned if present
    for pcfg in (cfg.get("provider_pools") or {}).values():
        if not isinstance(pcfg, dict) or str(pcfg.get("agent") or "dsh") != agent:
            continue
        for rt in pcfg.get("routes") or []:
            if isinstance(rt, dict) and str(rt.get("provider") or "") == prov and max_concurrency is not None:
                rt["max_concurrency"] = cur["max_concurrency"]

    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"provider:setting:{pkey}")
    return {"ok": True, "provider_key": pkey, "setting": cur, "snapshot_id": save_res["snapshot_id"]}


def create_pool(
    global_dir: str | Path | None,
    name: str,
    *,
    agent: str = "dsh",
    display_name: str = "",
    routes: list[dict[str, Any]] | None = None,
    actor: str = "cli",
) -> dict[str, Any]:
    pname = _slugify_id(name, "pool")
    ag = (agent or "dsh").strip().lower()
    if ag not in VALID_AGENTS:
        raise ValueError(f"Invalid agent {agent!r}; valid={VALID_AGENTS}")
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    pools = cfg.setdefault("provider_pools", {})
    if pname in pools:
        raise ValueError(f"Pool {pname!r} already exists")
    pools[pname] = {
        "agent": ag,
        "display_name": (display_name or pname).strip(),
        "auto_discover": False,
        "routes": copy.deepcopy(routes or []),
    }
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"pool:create:{pname}")
    norm_pool = load_global_config(gdir)["provider_pools"][pname]
    return {"ok": True, "name": pname, "pool": norm_pool, "snapshot_id": save_res["snapshot_id"]}


def delete_pool(
    global_dir: str | Path | None,
    name: str,
    *,
    actor: str = "cli",
) -> dict[str, Any]:
    pname = (name or "").strip()
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    pools = cfg.get("provider_pools") or {}
    if pname not in pools:
        raise ValueError(f"Unknown pool: {pname}")
    refs = []
    for prof_name, pdata in (cfg.get("profiles") or {}).items():
        for tgt in (pdata or {}).get("targets") or []:
            if isinstance(tgt, dict) and str(tgt.get("provider_pool") or "") == pname:
                refs.append(f"{prof_name}/{tgt.get('id', '?')}")
    if refs:
        raise ValueError(f"Pool {pname!r} is still referenced by targets: {', '.join(refs)}")
    removed = pools.pop(pname)
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"pool:delete:{pname}")
    return {"ok": True, "deleted": pname, "removed": removed, "snapshot_id": save_res["snapshot_id"]}


def set_pool_routes(
    global_dir: str | Path | None,
    pool_name: str,
    routes: list[dict[str, Any]],
    *,
    display_name: str = "",
    agent: str = "",
    actor: str = "cli",
) -> dict[str, Any]:
    pname = (pool_name or "").strip()
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    pools = cfg.setdefault("provider_pools", {})
    cur = dict(pools.get(pname) or {"agent": agent or "dsh", "display_name": display_name or pname, "auto_discover": False, "routes": []})
    if agent.strip():
        cur["agent"] = agent.strip().lower()
    if display_name.strip():
        cur["display_name"] = display_name.strip()
    copied = copy.deepcopy(routes)
    _resequence_pool_routes(copied)
    cur["routes"] = copied
    pools[pname] = cur
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"pool:set-routes:{pname}")
    norm_pool = load_global_config(gdir)["provider_pools"][pname]
    return {"ok": True, "pool_name": pname, "pool": norm_pool, "snapshot_id": save_res["snapshot_id"]}


def upsert_pool_route(
    global_dir: str | Path | None,
    pool_name: str,
    *,
    provider: str,
    model: str,
    effort: str = "max",
    enabled: bool = True,
    route_id: str = "",
    priority: int = 0,
    max_concurrency: int = 2,
    actor: str = "cli",
) -> dict[str, Any]:
    pname = (pool_name or "").strip()
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    pools = cfg.get("provider_pools") or {}
    if pname not in pools:
        raise ValueError(f"Unknown pool: {pname}")
    pool = pools[pname]
    routes = list(pool.get("routes") or [])
    rid = (route_id or "").strip()
    existing = next((r for r in routes if rid and r.get("id") == rid), None)
    if existing is None:
        used = {str(r.get("id") or "") for r in routes}
        seq = len(routes) + 1
        while not rid or rid in used:
            rid = f"r{seq}"
            seq += 1
        entry = {
            "id": rid,
            "provider": provider.strip(),
            "model": model.strip(),
            "effort": effort.strip().lower(),
            "enabled": bool(enabled),
            "max_concurrency": max(1, int(max_concurrency)),
            "priority": len(routes) + 1,
        }
        if priority > 0 and priority <= len(routes):
            routes.insert(priority - 1, entry)
        else:
            routes.append(entry)
    else:
        existing.update(
            {
                "provider": provider.strip(),
                "model": model.strip(),
                "effort": effort.strip().lower(),
                "enabled": bool(enabled),
                "max_concurrency": max(1, int(max_concurrency)),
            }
        )
    _resequence_pool_routes(routes)
    pool["routes"] = routes
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"pool:upsert-route:{pname}/{rid}")
    return {"ok": True, "pool_name": pname, "route_id": rid, "pool": pool, "snapshot_id": save_res["snapshot_id"]}


def remove_pool_route(
    global_dir: str | Path | None,
    pool_name: str,
    route_id: str,
    *,
    actor: str = "cli",
) -> dict[str, Any]:
    pname = (pool_name or "").strip()
    rid = (route_id or "").strip()
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    pool = (cfg.get("provider_pools") or {}).get(pname)
    if not pool:
        raise ValueError(f"Unknown pool: {pname}")
    routes = list(pool.get("routes") or [])
    kept = [r for r in routes if str(r.get("id") or "") != rid]
    if len(kept) == len(routes):
        raise ValueError(f"Unknown route id {rid!r} in pool {pname!r}")
    _resequence_pool_routes(kept)
    pool["routes"] = kept
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"pool:remove-route:{pname}/{rid}")
    return {"ok": True, "pool_name": pname, "removed_id": rid, "pool": pool, "snapshot_id": save_res["snapshot_id"]}


def toggle_pool_route(
    global_dir: str | Path | None,
    pool_name: str,
    route_id: str,
    *,
    enabled: bool,
    actor: str = "cli",
) -> dict[str, Any]:
    pname = (pool_name or "").strip()
    rid = (route_id or "").strip()
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    pool = (cfg.get("provider_pools") or {}).get(pname)
    if not pool:
        raise ValueError(f"Unknown pool: {pname}")
    target = next((r for r in (pool.get("routes") or []) if str(r.get("id") or "") == rid), None)
    if target is None:
        raise ValueError(f"Unknown route id {rid!r} in pool {pname!r}")
    target["enabled"] = bool(enabled)
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"pool:toggle-route:{pname}/{rid}")
    return {"ok": True, "pool_name": pname, "route_id": rid, "enabled": bool(enabled), "snapshot_id": save_res["snapshot_id"]}


def reorder_pool_routes(
    global_dir: str | Path | None,
    pool_name: str,
    ordered_ids: list[str],
    *,
    actor: str = "cli",
) -> dict[str, Any]:
    pname = (pool_name or "").strip()
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    pool = (cfg.get("provider_pools") or {}).get(pname)
    if not pool:
        raise ValueError(f"Unknown pool: {pname}")
    by_id = {str(r.get("id") or ""): r for r in (pool.get("routes") or []) if isinstance(r, dict)}
    new_routes: list[dict[str, Any]] = []
    for rid in ordered_ids:
        item = by_id.pop(rid.strip(), None)
        if item is not None:
            new_routes.append(item)
    new_routes.extend(by_id.values())
    _resequence_pool_routes(new_routes)
    pool["routes"] = new_routes
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"pool:reorder:{pname}")
    return {"ok": True, "pool_name": pname, "routes": new_routes, "snapshot_id": save_res["snapshot_id"]}


def create_profile(
    global_dir: str | Path | None,
    name: str,
    *,
    display_name: str = "",
    description: str = "",
    best_for: str = "",
    avoid_for: str = "",
    cost_speed: str = "",
    prompt_style: str = "",
    targets: list[dict[str, Any]] | None = None,
    actor: str = "cli",
) -> dict[str, Any]:
    pname = _slugify_id(name, "profile")
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    profs = cfg.setdefault("profiles", {})
    if pname in profs:
        raise ValueError(f"Profile {pname!r} already exists")
    seed_targets = copy.deepcopy(targets) if targets else [
        {
            "id": "dsh-primary",
            "agent": "dsh",
            "route_mode": "pool",
            "provider_pool": next(iter(cfg.get("provider_pools") or {"dsh_default": {}})),
            "model": "",
            "effort": "",
            "enabled": True,
        }
    ]
    prof_obj: dict[str, Any] = {
        "display_name": (display_name or pname).strip(),
        "description": (description or pname).strip(),
        "best_for": best_for.strip(),
        "avoid_for": avoid_for.strip(),
        "cost_speed": cost_speed.strip(),
        "prompt_style": prompt_style.strip(),
        "targets": seed_targets,
    }
    profs[pname] = prof_obj
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"profile:create:{pname}")
    norm_prof = load_global_config(gdir)["profiles"][pname]
    return {"ok": True, "name": pname, "profile": norm_prof, "snapshot_id": save_res["snapshot_id"]}


def delete_profile(
    global_dir: str | Path | None,
    name: str,
    *,
    actor: str = "cli",
) -> dict[str, Any]:
    pname = (name or "").strip()
    if pname in SYSTEM_PROFILES:
        raise ValueError(f"System profile {pname!r} cannot be deleted")
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    profs = cfg.get("profiles") or {}
    if pname not in profs:
        raise ValueError(f"Unknown profile: {pname}")
    if pname in {cfg.get("single_primary_profile"), cfg.get("default_escalation_profile")}:
        raise ValueError(f"Profile {pname!r} is currently bound as primary or escalation profile")
    refs = []
    for slug, by_task in (cfg.get("task_routes") or {}).items():
        for tid, rcfg in (by_task or {}).items():
            if isinstance(rcfg, dict) and pname in {rcfg.get("profile"), rcfg.get("escalation_profile")}:
                refs.append(f"{slug}/{tid}")
    if refs:
        raise ValueError(f"Profile {pname!r} is referenced by tasks: {', '.join(refs)}")
    removed = profs.pop(pname)
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"profile:delete:{pname}")
    return {"ok": True, "deleted": pname, "removed": removed, "snapshot_id": save_res["snapshot_id"]}


def add_profile_target(
    global_dir: str | Path | None,
    profile_name: str,
    target: dict[str, Any],
    *,
    index: int | None = None,
    actor: str = "cli",
) -> dict[str, Any]:
    pname = (profile_name or "").strip()
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    prof = (cfg.get("profiles") or {}).get(pname)
    if not prof:
        raise ValueError(f"Unknown profile: {pname}")
    targets = list(prof.get("targets") or [])
    used_ids = {str(t.get("id") or "") for t in targets if isinstance(t, dict)}
    new_tgt = _normalize_target_entry(target, len(targets))
    base_id = new_tgt["id"]
    tid = base_id
    suffix = 2
    while tid in used_ids:
        tid = f"{base_id}-{suffix}"
        suffix += 1
    new_tgt["id"] = tid
    if index is not None and 0 <= index <= len(targets):
        targets.insert(index, new_tgt)
    else:
        targets.append(new_tgt)
    prof["targets"] = targets
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"profile:add-target:{pname}/{tid}")
    return {"ok": True, "profile_name": pname, "target": new_tgt, "snapshot_id": save_res["snapshot_id"]}


def remove_profile_target(
    global_dir: str | Path | None,
    profile_name: str,
    target_id: str,
    *,
    actor: str = "cli",
) -> dict[str, Any]:
    pname = (profile_name or "").strip()
    tid = (target_id or "").strip()
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    prof = (cfg.get("profiles") or {}).get(pname)
    if not prof:
        raise ValueError(f"Unknown profile: {pname}")
    targets = list(prof.get("targets") or [])
    kept = [t for t in targets if str(t.get("id") or "") != tid]
    if len(kept) == len(targets):
        raise ValueError(f"Unknown target id {tid!r} in profile {pname!r}")
    if not kept:
        raise ValueError(f"Profile {pname!r} must keep at least one target")
    prof["targets"] = kept
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"profile:remove-target:{pname}/{tid}")
    return {"ok": True, "profile_name": pname, "removed_id": tid, "snapshot_id": save_res["snapshot_id"]}


def reorder_profile_targets(
    global_dir: str | Path | None,
    profile_name: str,
    ordered_ids: list[str],
    *,
    actor: str = "cli",
) -> dict[str, Any]:
    pname = (profile_name or "").strip()
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    prof = (cfg.get("profiles") or {}).get(pname)
    if not prof:
        raise ValueError(f"Unknown profile: {pname}")
    by_id = {str(t.get("id") or ""): t for t in (prof.get("targets") or []) if isinstance(t, dict)}
    new_targets: list[dict[str, Any]] = []
    for tid in ordered_ids:
        item = by_id.pop(tid.strip(), None)
        if item is not None:
            new_targets.append(item)
    new_targets.extend(by_id.values())
    prof["targets"] = new_targets
    save_res = save_global_config(gdir, cfg, actor=actor, reason=f"profile:reorder:{pname}")
    return {"ok": True, "profile_name": pname, "targets": new_targets, "snapshot_id": save_res["snapshot_id"]}


def migrate_legacy_pool_models(
    global_dir: str | Path | None,
    catalog: dict[str, Any],
    *,
    prefer_direct: bool = True,
    actor: str = "migration-v2.2",
) -> dict[str, Any]:
    """Ensure every pool route uses a valid catalog model ID and inherits pool efforts cleanly."""
    gdir = resolve_global_dir(global_dir)
    cfg = load_global_config(gdir, create_if_missing=True)
    changed_routes: list[dict[str, Any]] = []
    changed_targets = 0
    changed_pools = 0

    for pool_name, pcfg in (cfg.get("provider_pools") or {}).items():
        if not isinstance(pcfg, dict):
            continue
        if pcfg.get("auto_discover"):
            pcfg["auto_discover"] = False
            changed_pools += 1
        p_agent = str(pcfg.get("agent") or "dsh").strip().lower()
        agent_cat = catalog.get(p_agent) or {}
        for rt in pcfg.get("routes") or []:
            if not isinstance(rt, dict):
                continue
            prov = str(rt.get("provider") or "").strip()
            models = (agent_cat.get(prov) or {}).get("models") or []
            if not models:
                continue
            cur_m = str(rt.get("model") or "").strip()
            resolved_m = resolve_model_in_catalog(cur_m or "deepseek-v4.1-flash", models, provider_name=prov, prefer_direct=prefer_direct)
            if resolved_m != cur_m:
                changed_routes.append({"pool": pool_name, "provider": prov, "from": cur_m, "to": resolved_m})
                rt["model"] = resolved_m
            m_meta = next((m for m in models if m.get("id") == rt.get("model")), None)
            if m_meta is not None:
                new_eff = resolve_effort_for_model(str(rt.get("effort") or "max"), "high", m_meta.get("efforts"))
                if new_eff != rt.get("effort"):
                    rt["effort"] = new_eff

    for pname, pdata in (cfg.get("profiles") or {}).items():
        if not isinstance(pdata, dict):
            continue
        for tgt in pdata.get("targets") or []:
            if not isinstance(tgt, dict) or str(tgt.get("route_mode") or ("pool" if tgt.get("provider_pool") else "direct")) != "pool":
                continue
            if str(tgt.get("model") or "").strip():
                tgt["model"] = ""
                changed_targets += 1
            if pname != "fast-copy" and pname != "escalation-pro" and str(tgt.get("effort") or "").strip():
                tgt["effort"] = ""
                changed_targets += 1

    if not changed_routes and not changed_targets and not changed_pools:
        return {"ok": True, "changed_routes": [], "changed_targets": 0, "changed_pools": 0, "snapshot_id": ""}
    save_res = save_global_config(gdir, cfg, actor=actor, reason="migrate:v2.2:pool_models")
    return {
        "ok": True,
        "changed_routes": changed_routes,
        "changed_targets": changed_targets,
        "changed_pools": changed_pools,
        "snapshot_id": save_res["snapshot_id"],
    }

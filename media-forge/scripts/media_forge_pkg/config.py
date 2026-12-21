"""Configuration, secret resolution, capability metadata, cooldown ledger, and default quota waterfall."""

from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_HOME_DIR_NAME = ".media-forge"
USD_TO_CNY_FALLBACK = 7.2


def resolve_home_dir(home_dir: Path | None = None) -> Path:
    if home_dir is not None:
        return Path(home_dir)
    env_dir = os.environ.get("MEDIA_FORGE_HOME")
    if env_dir:
        return Path(env_dir)
    return Path.home() / DEFAULT_HOME_DIR_NAME


def detect_magpie_bin() -> str | None:
    for cand in ("magpie.com", "magpie", "magpie.exe"):
        found = shutil.which(cand)
        if found:
            return found
    return None


def default_config_dict(magpie_bin: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "magpie": {
            "bin": magpie_bin or "magpie",
            "gateway_url": "http://127.0.0.1:3425",
            "image_timeout_sec": 120,
            "video_timeout_sec": 240,
        },
        "cooldown_minutes": {
            "rate_limit": 30,
            "error": 15,
            "balance": 180,
        },
        "slots": {
            "img.hero": [
                "magpie_ai_studio_nb3",
                "magpie_easytokens_gpt26",
                "magpie_good_gpt25",
                "magpie_workbuddy_hy35",
            ],
            "img.batch": [
                "magpie_workbuddy_hy35",
                "magpie_ai_studio_nb3",
                "magpie_good_gpt25_flare",
                "magpie_easytokens_gpt26",
            ],
            "vid.i2v": [
                "magpie_workbuddy_kling3",
                "chuangxiang_wan3_720p",
            ],
            "vid.cinema": [
                "magpie_workbuddy_kling3",
                "chuangxiang_wan3_720p",
            ],
            "vid.t2v": [
                "magpie_workbuddy_kling3",
                "chuangxiang_wan3_720p",
            ],
        },
        "providers": {
            "magpie_ai_studio_nb3": {
                "protocol": "magpie_image",
                "model": "ai-studio/gemini-nano-banana-3",
                "tier": "T1_free_pool",
                "relay_id": "magpie-ai-studio",
                "group_name": "ai-studio",
                "est_cost_usd": 0.0,
                "real_cost_cny": 0.0,
                "quality_score": 92,
                "status": "verified",
                "funded": True,
                "capabilities": {
                    "max_res": 2048,
                    "supports_ref_edit": True,
                    "supports_transparent": False,
                    "has_corner_badge": False,
                },
            },
            "magpie_workbuddy_hy35": {
                "protocol": "magpie_image",
                "model": "workbuddy-ai/hy-image-3.5",
                "tier": "T1_free_pool",
                "relay_id": "magpie-workbuddy",
                "group_name": "workbuddy-ai",
                "est_cost_usd": 0.0,
                "real_cost_cny": 0.0,
                "quality_score": 82,
                "status": "verified",
                "funded": True,
                "capabilities": {
                    "max_res": 2048,
                    "supports_ref_edit": True,
                    "supports_transparent": False,
                    "has_corner_badge": False,
                },
            },
            "magpie_easytokens_gpt26": {
                "protocol": "magpie_image",
                "model": "easytokens-image/gpt-image-2.6-sunburst",
                "tier": "T2_paid_relay",
                "relay_id": "easytokens",
                "group_name": "生图专用分组",
                "est_cost_usd": 0.04,
                "real_cost_cny": 0.12,
                "quality_score": 94,
                "status": "verified",
                "funded": True,
                "capabilities": {
                    "max_res": 4096,
                    "supports_ref_edit": True,
                    "supports_transparent": True,
                    "has_corner_badge": False,
                },
            },
            "magpie_good_gpt25": {
                "protocol": "magpie_image",
                "model": "good-0-15x/gpt-image-2.5-sunburst",
                "tier": "T2_paid_relay",
                "relay_id": "good",
                "group_name": "good-0-15x",
                "est_cost_usd": 0.03,
                "real_cost_cny": 0.14,
                "quality_score": 86,
                "status": "verified",
                "funded": True,
                "capabilities": {
                    "max_res": 2048,
                    "supports_ref_edit": True,
                    "supports_transparent": False,
                    "has_corner_badge": False,
                },
            },
            "magpie_good_gpt25_flare": {
                "protocol": "magpie_image",
                "model": "good-0-15x/gpt-image-2.5-flare",
                "tier": "T2_paid_relay",
                "relay_id": "good",
                "group_name": "good-0-15x",
                "est_cost_usd": 0.015,
                "real_cost_cny": 0.07,
                "quality_score": 80,
                "status": "verified",
                "funded": True,
                "capabilities": {
                    "max_res": 1024,
                    "supports_ref_edit": True,
                    "supports_transparent": False,
                    "has_corner_badge": False,
                },
            },
            "magpie_workbuddy_kling3": {
                "protocol": "magpie_video",
                "model": "workbuddy-ai/kling-video-v3",
                "tier": "T1_free_pool",
                "relay_id": "magpie-workbuddy",
                "group_name": "workbuddy-ai",
                "est_cost_per_sec_usd": 0.0,
                "real_cost_cny": 0.0,
                "quality_score": 84,
                "status": "verified",
                "funded": True,
                "capabilities": {
                    "max_res": 720,
                    "supports_i2v": True,
                    "supports_t2v": True,
                    "supports_native_audio": False,
                    "has_corner_badge": True,
                    "max_seconds": 10,
                },
            },
            "chuangxiang_wan3_720p": {
                "protocol": "newapi_video",
                "base_url": "https://vapi.chuangxiangai.asia",
                "video_endpoint": "/v1/videos/generations",
                "api_key_env": "CHUANGXIANG_VID_API_KEY",
                "model": "wan3.0-video-prime-720p",
                "tier": "T3_specialist_video",
                "relay_id": "chuangxiang",
                "group_name": "视频",
                "est_cost_per_sec_usd": 0.066,
                "real_cost_per_sec_cny": 0.25,
                "quality_score": 88,
                "status": "verified",
                "funded": True,
                "capabilities": {
                    "max_res": 720,
                    "supports_i2v": True,
                    "supports_t2v": True,
                    "supports_native_audio": False,
                    "has_corner_badge": False,
                    "max_seconds": 10,
                },
            },
        },
    }


@dataclass
class ProviderSpec:
    name: str
    protocol: str
    model: str
    tier: str = "T2_paid_relay"
    relay_id: str = ""
    group_name: str = ""
    base_url: str = ""
    video_endpoint: str = "/v1/videos"
    api_key_env: str = ""
    api_key: str = ""
    est_cost_usd: float = 0.0
    est_cost_per_sec_usd: float = 0.0
    real_cost_cny: float = 0.0
    real_cost_per_sec_cny: float = 0.0
    quality_score: int = 80
    status: str = "unverified"
    funded: bool = True
    verified_at: str = ""
    probe_notes: str = ""
    capabilities: dict[str, Any] = field(default_factory=dict)
    extra_headers: dict[str, str] = field(default_factory=dict)
    extra_params: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True

    def estimated_cost(self, seconds: int = 5) -> float:
        if self.est_cost_per_sec_usd > 0:
            return round(self.est_cost_per_sec_usd * max(1, seconds), 4)
        if self.est_cost_usd > 0:
            return round(self.est_cost_usd, 4)
        cny = self.estimated_cost_cny(seconds=seconds)
        if cny > 0:
            return round(cny / USD_TO_CNY_FALLBACK, 4)
        return 0.0

    def estimated_cost_cny(self, seconds: int = 5) -> float:
        if self.real_cost_per_sec_cny > 0:
            return round(self.real_cost_per_sec_cny * max(1, seconds), 4)
        if self.real_cost_cny > 0:
            return round(self.real_cost_cny, 4)
        if self.est_cost_per_sec_usd > 0:
            return round(self.est_cost_per_sec_usd * max(1, seconds) * USD_TO_CNY_FALLBACK, 4)
        if self.est_cost_usd > 0:
            return round(self.est_cost_usd * USD_TO_CNY_FALLBACK, 4)
        return 0.0

    def cap(self, key: str, default: Any = None) -> Any:
        return self.capabilities.get(key, default)

    @property
    def effective_relay_id(self) -> str:
        if self.relay_id:
            return self.relay_id
        if self.base_url:
            return self.base_url.split("//", 1)[-1].split("/", 1)[0].lower()
        if "/" in self.model:
            return self.model.split("/", 1)[0].lower()
        return self.name


@dataclass
class ForgeConfig:
    home_dir: Path
    raw: dict[str, Any]
    secrets: dict[str, str]

    @property
    def magpie_bin(self) -> str:
        return str((self.raw.get("magpie") or {}).get("bin") or "magpie")

    @property
    def magpie_gateway_url(self) -> str:
        return str((self.raw.get("magpie") or {}).get("gateway_url") or "http://127.0.0.1:3425").rstrip("/")

    @property
    def image_timeout_sec(self) -> int:
        return int((self.raw.get("magpie") or {}).get("image_timeout_sec") or 120)

    @property
    def video_timeout_sec(self) -> int:
        return int((self.raw.get("magpie") or {}).get("video_timeout_sec") or 240)

    def resolve_secret(self, env_name: str) -> str:
        if not env_name:
            return ""
        if env_name in os.environ and os.environ[env_name].strip():
            return os.environ[env_name].strip()
        return str(self.secrets.get(env_name, "")).strip()

    def get_provider(self, name: str) -> ProviderSpec:
        pdict = (self.raw.get("providers") or {}).get(name)
        if not isinstance(pdict, dict):
            raise KeyError(f"Unknown provider '{name}'")
        env_name = str(pdict.get("api_key_env") or "")
        default_status = "verified" if int(self.raw.get("schema_version") or 1) < 2 else "unverified"
        caps = dict(pdict.get("capabilities") or {})
        return ProviderSpec(
            name=name,
            protocol=str(pdict.get("protocol") or "magpie_image"),
            model=str(pdict.get("model") or ""),
            tier=str(pdict.get("tier") or "T2_paid_relay"),
            relay_id=str(pdict.get("relay_id") or ""),
            group_name=str(pdict.get("group_name") or ""),
            base_url=str(pdict.get("base_url") or "").rstrip("/"),
            video_endpoint=str(pdict.get("video_endpoint") or "/v1/videos"),
            api_key_env=env_name,
            api_key=self.resolve_secret(env_name),
            est_cost_usd=float(pdict.get("est_cost_usd") or 0.0),
            est_cost_per_sec_usd=float(pdict.get("est_cost_per_sec_usd") or 0.0),
            real_cost_cny=float(pdict.get("real_cost_cny") or 0.0),
            real_cost_per_sec_cny=float(pdict.get("real_cost_per_sec_cny") or 0.0),
            quality_score=int(pdict.get("quality_score") or 80),
            status=str(pdict.get("status") or default_status),
            funded=bool(pdict.get("funded", True)),
            verified_at=str(pdict.get("verified_at") or ""),
            probe_notes=str(pdict.get("probe_notes") or ""),
            capabilities=caps,
            extra_headers=dict(pdict.get("extra_headers") or {}),
            extra_params=dict(pdict.get("extra_params") or {}),
            enabled=bool(pdict.get("enabled", True)),
        )

    def slot_chain(self, slot_or_provider: str) -> list[ProviderSpec]:
        slots = self.raw.get("slots") or {}
        if slot_or_provider in slots:
            names = slots[slot_or_provider]
            return [self.get_provider(n) for n in names if n in (self.raw.get("providers") or {})]
        if slot_or_provider in (self.raw.get("providers") or {}):
            return [self.get_provider(slot_or_provider)]
        raise KeyError(f"Unknown slot or provider: '{slot_or_provider}'")

    def all_providers(self) -> list[ProviderSpec]:
        return [self.get_provider(n) for n in (self.raw.get("providers") or {})]


def load_config(*, home_dir: Path | None = None, include_home: bool = True) -> ForgeConfig:
    hdir = resolve_home_dir(home_dir)
    cfg_path = hdir / "config.yaml"
    sec_path = hdir / "secrets.json"
    if include_home and cfg_path.exists():
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    else:
        raw = default_config_dict(detect_magpie_bin() if include_home else "magpie")
    secrets: dict[str, str] = {}
    if include_home and sec_path.exists():
        loaded = json.loads(sec_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            secrets = {str(k): str(v) for k, v in loaded.items() if v}
    return ForgeConfig(home_dir=hdir, raw=raw, secrets=secrets)


def _atomic_write_text(path: Path, text: str) -> None:
    """Windows-safe atomic write with short retry and direct-write fallback on transient WinError 5 locks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(3):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt < 2:
                time.sleep(0.08 * (attempt + 1))
            else:
                try:
                    path.write_text(text, encoding="utf-8")
                finally:
                    tmp.unlink(missing_ok=True)
                return


def save_config(cfg: ForgeConfig) -> Path:
    cfg_path = cfg.home_dir / "config.yaml"
    _atomic_write_text(cfg_path, yaml.safe_dump(cfg.raw, sort_keys=False, allow_unicode=True))
    return cfg_path


def update_provider_state(
    cfg: ForgeConfig,
    provider_name: str,
    *,
    status: str | None = None,
    funded: bool | None = None,
    enabled: bool | None = None,
    verified_at: str | None = None,
    probe_notes: str | None = None,
    capability_updates: dict[str, Any] | None = None,
    save: bool = True,
) -> ProviderSpec:
    providers = cfg.raw.setdefault("providers", {})
    pdict = providers.get(provider_name)
    if not isinstance(pdict, dict):
        raise KeyError(f"Unknown provider '{provider_name}'")
    if status is not None:
        pdict["status"] = status
    if funded is not None:
        pdict["funded"] = funded
    if enabled is not None:
        pdict["enabled"] = enabled
    if verified_at is not None:
        pdict["verified_at"] = verified_at
    if probe_notes is not None:
        pdict["probe_notes"] = probe_notes
    if capability_updates:
        caps = pdict.setdefault("capabilities", {})
        if isinstance(caps, dict):
            for k, v in capability_updates.items():
                if v is not None:
                    caps[k] = v
    if save:
        save_config(cfg)
    return cfg.get_provider(provider_name)


def init_home_config(*, home_dir: Path | None = None, overwrite: bool = False) -> dict[str, Any]:
    hdir = resolve_home_dir(home_dir)
    hdir.mkdir(parents=True, exist_ok=True)
    cfg_path = hdir / "config.yaml"
    magpie_bin = detect_magpie_bin()
    created = False
    if overwrite or not cfg_path.exists():
        cfg = default_config_dict(magpie_bin=magpie_bin)
        cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
        created = True
    return {
        "home_dir": str(hdir),
        "config_path": str(cfg_path),
        "created": created,
        "magpie_bin": magpie_bin,
    }


class CooldownStore:
    def __init__(self, home_dir: Path) -> None:
        self.path = home_dir / "cooldown.json"

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write(self, data: dict[str, Any]) -> None:
        _atomic_write_text(self.path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    def is_cooling(self, provider_name: str, *, now: float | None = None) -> dict[str, Any] | None:
        ts = now if now is not None else time.time()
        entry = self._read().get(provider_name)
        if not isinstance(entry, dict):
            return None
        if float(entry.get("until_ts", 0)) > ts:
            return entry
        return None

    def mark_cooldown(self, provider_name: str, *, reason: str, minutes: int, now: float | None = None) -> None:
        ts = now if now is not None else time.time()
        data = self._read()
        data[provider_name] = {
            "until_ts": round(ts + minutes * 60, 2),
            "reason": reason[:240],
            "minutes": minutes,
        }
        self._write(data)

    def clear(self, provider_name: str | None = None) -> None:
        if provider_name is None:
            if self.path.exists():
                self.path.unlink()
            return
        data = self._read()
        if provider_name in data:
            del data[provider_name]
            self._write(data)

    def active_entries(self, *, now: float | None = None) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        return {k: v for k, v in self._read().items() if isinstance(v, dict) and float(v.get("until_ts", 0)) > ts}

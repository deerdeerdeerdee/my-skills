"""Configuration, secret resolution, cooldown ledger, and default quota waterfall."""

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
        "schema_version": 1,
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
        },
        "providers": {
            "magpie_ai_studio_nb3": {
                "protocol": "magpie_image",
                "model": "ai-studio/gemini-nano-banana-3",
                "tier": "T1_free_pool",
                "est_cost_usd": 0.0,
            },
            "magpie_workbuddy_hy35": {
                "protocol": "magpie_image",
                "model": "workbuddy-ai/hy-image-3.5",
                "tier": "T1_free_pool",
                "est_cost_usd": 0.0,
            },
            "magpie_easytokens_gpt26": {
                "protocol": "magpie_image",
                "model": "easytokens-image/gpt-image-2.6-sunburst",
                "tier": "T2_paid_relay",
                "est_cost_usd": 0.04,
            },
            "magpie_good_gpt25": {
                "protocol": "magpie_image",
                "model": "good-0-15x/gpt-image-2.5-sunburst",
                "tier": "T2_paid_relay",
                "est_cost_usd": 0.03,
            },
            "magpie_good_gpt25_flare": {
                "protocol": "magpie_image",
                "model": "good-0-15x/gpt-image-2.5-flare",
                "tier": "T2_paid_relay",
                "est_cost_usd": 0.015,
            },
            "magpie_workbuddy_kling3": {
                "protocol": "magpie_video",
                "model": "workbuddy-ai/kling-video-v3",
                "tier": "T1_free_pool",
                "est_cost_per_sec_usd": 0.0,
            },
            "chuangxiang_wan3_720p": {
                "protocol": "newapi_video",
                "base_url": "https://vapi.chuangxiangai.asia",
                "video_endpoint": "/v1/videos/generations",
                "api_key_env": "CHUANGXIANG_MEDIA_API_KEY",
                "model": "wan3.0-video-prime-720p",
                "tier": "T3_specialist_video",
                "est_cost_per_sec_usd": 0.066,
            },
        },
    }


@dataclass
class ProviderSpec:
    name: str
    protocol: str
    model: str
    tier: str = "T2_paid_relay"
    base_url: str = ""
    video_endpoint: str = "/v1/videos"
    api_key_env: str = ""
    api_key: str = ""
    est_cost_usd: float = 0.0
    est_cost_per_sec_usd: float = 0.0
    extra_headers: dict[str, str] = field(default_factory=dict)
    extra_params: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True

    def estimated_cost(self, seconds: int = 5) -> float:
        if self.est_cost_per_sec_usd > 0:
            return round(self.est_cost_per_sec_usd * max(1, seconds), 4)
        return round(self.est_cost_usd, 4)


@dataclass
class ForgeConfig:
    home_dir: Path
    raw: dict[str, Any]
    secrets: dict[str, str]

    @property
    def magpie_bin(self) -> str:
        return str((self.raw.get("magpie") or {}).get("bin") or "magpie")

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
        return ProviderSpec(
            name=name,
            protocol=str(pdict.get("protocol") or "magpie_image"),
            model=str(pdict.get("model") or ""),
            tier=str(pdict.get("tier") or "T2_paid_relay"),
            base_url=str(pdict.get("base_url") or "").rstrip("/"),
            video_endpoint=str(pdict.get("video_endpoint") or "/v1/videos"),
            api_key_env=env_name,
            api_key=self.resolve_secret(env_name),
            est_cost_usd=float(pdict.get("est_cost_usd") or 0.0),
            est_cost_per_sec_usd=float(pdict.get("est_cost_per_sec_usd") or 0.0),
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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.path)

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

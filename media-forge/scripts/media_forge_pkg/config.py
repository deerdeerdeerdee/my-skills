"""Two-anchor configuration (machine-global ~/.media-forge + project .media-forge.yaml) and write-fence guard."""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from media_forge_pkg.providers.base import ChannelSpec, WriteFenceError

DEFAULT_HOME_DIR_NAME = ".media-forge"
DEFAULT_BUDGETS_CNY: dict[str, float] = {
    "per_image": 0.80,
    "per_video": 5.00,
    "per_batch": 15.00,
    "daily_hard": 30.00,
    "monthly_soft": 150.00,
}


def resolve_home_dir(home_dir: Path | None = None) -> Path:
    if home_dir is not None:
        return Path(home_dir).resolve()
    env_dir = os.environ.get("MEDIA_FORGE_HOME")
    if env_dir:
        return Path(env_dir).resolve()
    return (Path.home() / DEFAULT_HOME_DIR_NAME).resolve()


def detect_magpie_bin() -> str | None:
    for cand in ("magpie.com", "magpie", "magpie.exe"):
        found = shutil.which(cand)
        if found:
            return found
    return None


def is_headless_runtime(explicit_flag: bool = False) -> bool:
    if explicit_flag or os.environ.get("MEDIA_FORGE_HEADLESS", "").strip().lower() in {"1", "true", "yes"}:
        return True
    try:
        return not sys.stdin.isatty()
    except Exception:
        return True


def default_config_dict(magpie_bin: str | None = None) -> dict[str, Any]:
    """Clean, vendor-neutral default configuration (zero hardcoded private relay domains)."""
    return {
        "schema_version": 2,
        "magpie": {
            "bin": magpie_bin or "magpie",
            "gateway_url": "http://127.0.0.1:3425",
            "image_timeout_sec": 120,
            "video_timeout_sec": 300,
        },
        "budgets_cny": dict(DEFAULT_BUDGETS_CNY),
        "critic": {
            "gateway_url": "http://127.0.0.1:3425",
            "models": ["group/deepseek-v4.1-flash"],
            "pass_score": 85,
            "max_auto_fix": 2,
        },
        "cooldown_minutes": {
            "rate_limit": 3,
            "transient": 10,
            "balance": 720,
            "error": 15,
        },
        "slots": {
            "img.hero": [],
            "img.batch": [],
            "vid.i2v": [],
            "vid.cinema": [],
            "vid.t2v": [],
        },
        "relays": {},
        "providers": {},
    }


def find_project_config(start_dir: Path | None = None) -> Path | None:
    cur = (start_dir or Path.cwd()).resolve()
    for parent in (cur, *cur.parents):
        cand = parent / ".media-forge.yaml"
        if cand.is_file():
            return cand
    return None


def _atomic_write_text(path: Path, text: str) -> None:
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


@dataclass
class ForgeConfig:
    home_dir: Path
    raw: dict[str, Any]
    secrets: dict[str, str]
    project_root: Path | None = None
    project_raw: dict[str, Any] = field(default_factory=dict)
    channels_map: dict[str, dict[str, Any]] = field(default_factory=dict)
    relays_map: dict[str, dict[str, Any]] = field(default_factory=dict)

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
        return int((self.raw.get("magpie") or {}).get("video_timeout_sec") or 300)

    @property
    def budgets_cny(self) -> dict[str, float]:
        merged = dict(DEFAULT_BUDGETS_CNY)
        for src in (self.raw.get("budgets_cny"), self.project_raw.get("budgets_cny")):
            if isinstance(src, dict):
                for k, v in src.items():
                    if v is not None:
                        merged[k] = float(v)
        return merged

    @property
    def critic_config(self) -> dict[str, Any]:
        base = {"gateway_url": self.magpie_gateway_url, "models": ["group/deepseek-v4.1-flash"], "pass_score": 85, "max_auto_fix": 2}
        for src in (self.raw.get("critic"), self.project_raw.get("critic")):
            if isinstance(src, dict):
                base.update({k: v for k, v in src.items() if v is not None})
        return base

    @property
    def state_dir(self) -> Path:
        if self.project_root is not None:
            rel = str(self.project_raw.get("state_dir") or ".media-forge-state")
            return (self.project_root / rel).resolve()
        return (self.home_dir / "state").resolve()

    @property
    def project_ledger_path(self) -> Path:
        if self.project_root is not None and self.project_raw.get("ledger_db"):
            return (self.project_root / str(self.project_raw["ledger_db"])).resolve()
        return self.state_dir / "ledger.db"

    @property
    def project_name(self) -> str:
        if self.project_raw.get("project"):
            return str(self.project_raw["project"])
        return self.project_root.name if self.project_root else "global"

    def resolve_secret(self, env_name: str) -> str:
        if not env_name:
            return ""
        if env_name in os.environ and os.environ[env_name].strip():
            return os.environ[env_name].strip()
        return str(self.secrets.get(env_name, "")).strip()

    def get_channel(self, name: str) -> ChannelSpec:
        pdict = self.channels_map.get(name)
        if not isinstance(pdict, dict):
            raise KeyError(f"Unknown channel '{name}'")
        relay_id = str(pdict.get("relay_id") or "")
        relay_meta = self.relays_map.get(relay_id) or {}
        base_url = str(pdict.get("base_url") or relay_meta.get("base_url") or "").rstrip("/")
        env_name = str(pdict.get("api_key_env") or relay_meta.get("api_key_env") or "")
        return ChannelSpec(
            name=name,
            protocol=str(pdict.get("protocol") or "magpie_image"),
            model=str(pdict.get("model") or ""),
            source=str(pdict.get("source") or ("magpie" if str(pdict.get("protocol", "")).startswith("magpie_") else "direct")),
            tier=str(pdict.get("tier") or "T2_paid_relay"),
            relay_id=relay_id,
            group_name=str(pdict.get("group_name") or ""),
            base_url=base_url,
            video_endpoint=str(pdict.get("video_endpoint") or pdict.get("endpoint") or "/v1/videos"),
            api_key_env=env_name,
            api_key=self.resolve_secret(env_name),
            est_cost_usd=float(pdict.get("est_cost_usd") or 0.0),
            est_cost_per_sec_usd=float(pdict.get("est_cost_per_sec_usd") or 0.0),
            real_cost_cny=float(pdict.get("real_cost_cny") or 0.0),
            real_cost_per_sec_cny=float(pdict.get("real_cost_per_sec_cny") or 0.0),
            quality_score=int(pdict.get("quality_score") or 80),
            status=str(pdict.get("status") or "unverified"),
            pricing_trust=str(
                pdict.get("pricing_trust")
                or ("confirmed_free" if str(pdict.get("tier") or "") in ("T0_host_native_sub", "T1_free_pool") and float(pdict.get("real_cost_cny") or 0.0) <= 0.0 else "confirmed_paid")
            ),
            funded=bool(pdict.get("funded", True)),
            verified_at=str(pdict.get("verified_at") or ""),
            probe_notes=str(pdict.get("probe_notes") or ""),
            capabilities=dict(pdict.get("capabilities") or {}),
            schema_profile=dict(pdict.get("schema_profile") or {}),
            template=dict(pdict.get("template") or {}),
            extra_headers=dict(pdict.get("extra_headers") or {}),
            extra_params=dict(pdict.get("extra_params") or {}),
            enabled=bool(pdict.get("enabled", True)),
        )

    def all_channels(self) -> list[ChannelSpec]:
        return [self.get_channel(n) for n in self.channels_map]

    def slot_chain(self, slot_or_channel: str) -> list[ChannelSpec]:
        if slot_or_channel in self.channels_map and slot_or_channel not in (self.raw.get("slots") or {}):
            return [self.get_channel(slot_or_channel)]
        slots = self.raw.get("slots") or {}
        if slot_or_channel in slots:
            explicit = [self.get_channel(n) for n in (slots[slot_or_channel] or []) if n in self.channels_map]
            # Auto-append matching synced Magpie/direct channels not already listed
            seen = {c.name for c in explicit}
            want_video = slot_or_channel.startswith("vid.")
            for sp in self.all_channels():
                if sp.name in seen or not sp.enabled:
                    continue
                if sp.is_video == want_video:
                    explicit.append(sp)
            return explicit
        raise KeyError(f"Unknown slot or channel: '{slot_or_channel}'")

    def enforce_write_fence(self, out_path: Path, *, allow_outside: bool = False) -> Path:
        """Prevent agents from scattering artifacts into repo root outside state_dir."""
        resolved = Path(out_path).resolve()
        if allow_outside or self.project_root is None:
            return resolved
        allowed_roots = [self.state_dir.resolve(), self.home_dir.resolve()]
        pub_root = (self.project_raw.get("sink") or {}).get("publish_root")
        if pub_root:
            allowed_roots.append((self.project_root / str(pub_root)).resolve())
        for root in allowed_roots:
            try:
                resolved.relative_to(root)
                return resolved
            except ValueError:
                continue
        raise WriteFenceError(
            f"Write fence blocked path outside state_dir: {resolved}. "
            f"Write inside {self.state_dir} or pass --allow-outside explicitly."
        )

    def to_rel_path(self, path: Path) -> str:
        resolved = Path(path).resolve()
        if self.project_root is not None:
            try:
                return resolved.relative_to(self.project_root.resolve()).as_posix()
            except ValueError:
                pass
        try:
            return resolved.relative_to(self.state_dir.resolve()).as_posix()
        except ValueError:
            return resolved.as_posix()


def load_config(
    *, home_dir: Path | None = None, project_dir: Path | None = None, include_home: bool = True,
) -> ForgeConfig:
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

    channels_map: dict[str, dict[str, Any]] = {}
    relays_map: dict[str, dict[str, Any]] = dict(raw.get("relays") or {})
    # 1. Load channels.d/*.yaml (magpie-sync.yaml first, then user relay overrides)
    ch_dir = hdir / "channels.d"
    if include_home and ch_dir.is_dir():
        files = sorted(ch_dir.glob("*.yaml"), key=lambda p: (0 if p.name == "magpie-sync.yaml" else 1, p.name))
        for yf in files:
            doc = yaml.safe_load(yf.read_text(encoding="utf-8")) or {}
            if isinstance(doc.get("relays"), dict):
                relays_map.update(doc["relays"])
            if isinstance(doc.get("channels"), dict):
                channels_map.update(doc["channels"])
    # 2. Backward-compatible merge of top-level providers in config.yaml (deduping overlapping synced Magpie models)
    if isinstance(raw.get("providers"), dict):
        user_models = {
            (str(v.get("protocol") or ""), str(v.get("model") or ""))
            for v in raw["providers"].values() if isinstance(v, dict)
        }
        # Drop duplicate auto-synced entries when user already declared the same (protocol, model) explicitly
        for k in list(channels_map.keys()):
            cv = channels_map[k]
            if cv.get("source") == "magpie" and (str(cv.get("protocol") or ""), str(cv.get("model") or "")) in user_models and k not in raw["providers"]:
                del channels_map[k]
        for k, v in raw["providers"].items():
            if isinstance(v, dict):
                channels_map.setdefault(k, {}).update(v)

    # 3. Project-local .media-forge.yaml
    proj_cfg_path = (Path(project_dir).resolve() / ".media-forge.yaml") if project_dir else find_project_config()
    proj_root: Path | None = None
    proj_raw: dict[str, Any] = {}
    if proj_cfg_path and proj_cfg_path.is_file():
        proj_root = proj_cfg_path.parent.resolve()
        proj_raw = yaml.safe_load(proj_cfg_path.read_text(encoding="utf-8")) or {}

    return ForgeConfig(
        home_dir=hdir, raw=raw, secrets=secrets, project_root=proj_root,
        project_raw=proj_raw, channels_map=channels_map, relays_map=relays_map,
    )


def save_config(cfg: ForgeConfig) -> Path:
    cfg_path = cfg.home_dir / "config.yaml"
    _atomic_write_text(cfg_path, yaml.safe_dump(cfg.raw, sort_keys=False, allow_unicode=True))
    return cfg_path


def init_home_config(*, home_dir: Path | None = None, overwrite: bool = False) -> dict[str, Any]:
    hdir = resolve_home_dir(home_dir)
    for sub in ("channels.d", "styles", "audio-beds", "probe_cache"):
        (hdir / sub).mkdir(parents=True, exist_ok=True)
    cfg_path = hdir / "config.yaml"
    magpie_bin = detect_magpie_bin()
    created = False
    if overwrite or not cfg_path.exists():
        cfg = default_config_dict(magpie_bin=magpie_bin)
        _atomic_write_text(cfg_path, yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True))
        created = True
    return {"home_dir": str(hdir), "config_path": str(cfg_path), "created": created, "magpie_bin": magpie_bin}

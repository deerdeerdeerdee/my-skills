"""Declarative Channel Registry: lifecycle states, cost pools, capabilities, and user YAML overlays."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .config import _deep_merge, find_template

VALID_STATUSES = ("probation", "active", "drained", "retired")
VALID_KINDS = ("search", "fetch", "map", "branding")
VALID_RESET_POLICIES = ("unlimited", "monthly_utc", "daily_utc", "one_time", "metered_monthly_cap")

COST_POOL_ORDER: dict[str, int] = {
    "pool_a_free": 0,
    "pool_b_recurring_free": 1,
    "pool_b_onetime_grant": 2,
    "pool_c_metered": 3,
}


@dataclass
class ChannelSpec:
    id: str
    family: str
    kind: str
    adapter: str
    status: str = "active"
    cost_pool: str = "pool_b_recurring_free"
    auth_env: str = ""
    auth_optional: bool = False
    timeout_seconds: float = 15.0
    qps: int = 0
    quota: dict[str, Any] = field(default_factory=dict)
    capabilities: dict[str, Any] = field(default_factory=dict)
    http: dict[str, Any] = field(default_factory=dict)
    priority_weight: int = 50

    @property
    def reset_policy(self) -> str:
        return str((self.quota or {}).get("reset_policy") or "unlimited")

    @property
    def is_metered(self) -> bool:
        return self.cost_pool == "pool_c_metered" or self.reset_policy == "metered_monthly_cap"

    @property
    def is_paid_or_capped(self) -> bool:
        return self.cost_pool != "pool_a_free" and self.reset_policy != "unlimited"

    def to_summary(self, *, has_key: bool) -> dict[str, Any]:
        return {
            "id": self.id,
            "family": self.family,
            "kind": self.kind,
            "adapter": self.adapter,
            "status": self.status,
            "cost_pool": self.cost_pool,
            "auth_env": self.auth_env,
            "configured": (not self.auth_env) or self.auth_optional or has_key,
            "reset_policy": self.reset_policy,
            "allowance": self.quota.get("allowance"),
            "unit": self.quota.get("unit", "credits"),
            "reserve_floor": self.quota.get("reserve_floor", 0),
            "priority_weight": self.priority_weight,
            "capabilities": dict(self.capabilities),
        }


class ChannelRegistry:
    """Loads built-in channels.defaults.yaml merged with optional ~/.web-gateway/channels.yaml."""

    def __init__(
        self,
        channels: dict[str, ChannelSpec],
        *,
        user_file: Path | None = None,
    ) -> None:
        self._channels = dict(channels)
        self.user_file = user_file

    @classmethod
    def load(
        cls,
        *,
        state_dir: Path | None = None,
        overrides: dict[str, Any] | None = None,
    ) -> "ChannelRegistry":
        default_path = find_template("channels.defaults.yaml", state_dir=None)
        raw_defaults = yaml.safe_load(default_path.read_text(encoding="utf-8")) or {}
        base_map: dict[str, Any] = dict(raw_defaults.get("channels") or {})

        user_file = (Path(state_dir) / "channels.yaml") if state_dir is not None else None
        if user_file is not None and user_file.is_file():
            raw_user = yaml.safe_load(user_file.read_text(encoding="utf-8", errors="replace")) or {}
            user_map = raw_user.get("channels") if isinstance(raw_user, dict) else {}
            if isinstance(user_map, dict):
                base_map = _deep_merge(base_map, user_map)

        if overrides:
            base_map = _deep_merge(base_map, overrides)

        specs: dict[str, ChannelSpec] = {}
        for cid, entry in base_map.items():
            if not isinstance(entry, dict):
                continue
            cid_clean = str(cid).strip().lower()
            status = str(entry.get("status") or "active").strip().lower()
            if status not in VALID_STATUSES:
                status = "active"
            kind = str(entry.get("kind") or "search").strip().lower()
            if kind not in VALID_KINDS:
                continue
            rl = entry.get("rate_limit") if isinstance(entry.get("rate_limit"), dict) else {}
            specs[cid_clean] = ChannelSpec(
                id=cid_clean,
                family=str(entry.get("family") or cid_clean).strip().lower(),
                kind=kind,
                adapter=str(entry.get("adapter") or cid_clean).strip().lower(),
                status=status,
                cost_pool=str(entry.get("cost_pool") or "pool_b_recurring_free").strip().lower(),
                auth_env=str(entry.get("auth_env") or "").strip(),
                auth_optional=bool(entry.get("auth_optional", False)),
                timeout_seconds=float(entry.get("timeout_seconds", 15.0)),
                qps=int(rl.get("qps", 0) or 0),
                quota=dict(entry.get("quota") or {}),
                capabilities=dict(entry.get("capabilities") or {}),
                http=dict(entry.get("http") or {}),
                priority_weight=int(entry.get("priority_weight", 50)),
            )
        return cls(specs, user_file=user_file)

    def get(self, channel_id: str) -> ChannelSpec | None:
        return self._channels.get(str(channel_id or "").strip().lower())

    def all_channels(self, *, kind: str | None = None, include_retired: bool = True) -> list[ChannelSpec]:
        out: list[ChannelSpec] = []
        for spec in self._channels.values():
            if kind and spec.kind != kind:
                continue
            if not include_retired and spec.status == "retired":
                continue
            out.append(spec)
        return sorted(out, key=lambda c: (COST_POOL_ORDER.get(c.cost_pool, 9), -c.priority_weight, c.id))

    def families(self, *, include_retired: bool = False) -> dict[str, list[ChannelSpec]]:
        grouped: dict[str, list[ChannelSpec]] = {}
        for spec in self._channels.values():
            if not include_retired and spec.status == "retired":
                continue
            if spec.reset_policy == "unlimited" and not spec.auth_env:
                continue
            if spec.reset_policy == "unlimited":
                continue
            grouped.setdefault(spec.family, []).append(spec)
        return grouped

    def auth_env_keys(self) -> list[str]:
        keys: list[str] = []
        for spec in self._channels.values():
            if spec.auth_env and spec.auth_env not in keys:
                keys.append(spec.auth_env)
        return keys

    def family_providers(self, family: str) -> tuple[str, ...]:
        fam = str(family or "").strip().lower()
        return tuple(sorted(c.id for c in self._channels.values() if c.family == fam))

    def provider_family(self, channel_id: str) -> str | None:
        spec = self.get(channel_id)
        if spec is None or spec.reset_policy == "unlimited":
            return None
        return spec.family

    def set_status(self, channel_id: str, new_status: str) -> dict[str, Any]:
        cid = str(channel_id or "").strip().lower()
        st = str(new_status or "").strip().lower()
        if st not in VALID_STATUSES:
            raise ValueError(f"Invalid status '{new_status}'; expected one of {VALID_STATUSES}")
        spec = self._channels.get(cid)
        if spec is None:
            raise KeyError(f"Unknown channel: {channel_id}")
        spec.status = st
        if self.user_file is not None:
            self.user_file.parent.mkdir(parents=True, exist_ok=True)
            data: dict[str, Any] = {}
            if self.user_file.is_file():
                loaded = yaml.safe_load(self.user_file.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded, dict):
                    data = loaded
            ch_map = data.setdefault("channels", {})
            if not isinstance(ch_map, dict):
                ch_map = {}
                data["channels"] = ch_map
            entry = ch_map.setdefault(cid, {})
            if not isinstance(entry, dict):
                entry = {}
                ch_map[cid] = entry
            entry["status"] = st
            self.user_file.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return {"ok": True, "channel": cid, "status": st, "user_file": str(self.user_file or "")}

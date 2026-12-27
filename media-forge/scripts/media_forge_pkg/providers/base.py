"""Unified provider contracts, dataclasses, exceptions, and small pure helpers."""

from __future__ import annotations

import base64
import mimetypes
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image

USD_TO_CNY_FALLBACK = 7.2
IMAGE_PROTOCOLS = {"magpie_image", "openai_images", "openai_image", "gemini_native_image", "http_sync_template"}
VIDEO_PROTOCOLS = {"magpie_video", "newapi_video", "openai_video", "http_async_template"}
TIER_ORDER = {
    "T0_host_native_sub": 0,
    "T1_free_pool": 1,
    "T2_paid_relay": 2,
    "T3_specialist_video": 3,
}


class GuardrailError(RuntimeError):
    """Raised when a hard budget, retry, or safety circuit breaker trips."""


class WriteFenceError(GuardrailError):
    """Raised when a target output path violates the project write fence."""


@dataclass
class ChannelSpec:
    name: str
    protocol: str
    model: str
    source: str = "direct"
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
    pricing_trust: str = "confirmed_paid"  # confirmed_free | confirmed_paid | unconfirmed
    funded: bool = True
    verified_at: str = ""
    probe_notes: str = ""
    capabilities: dict[str, Any] = field(default_factory=dict)
    schema_profile: dict[str, Any] = field(default_factory=dict)
    template: dict[str, Any] = field(default_factory=dict)
    extra_headers: dict[str, str] = field(default_factory=dict)
    extra_params: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True

    @property
    def is_video(self) -> bool:
        return self.protocol in VIDEO_PROTOCOLS

    @property
    def is_free(self) -> bool:
        if self.pricing_trust == "unconfirmed":
            return False
        return self.pricing_trust == "confirmed_free" or (
            self.tier in {"T0_host_native_sub", "T1_free_pool"} and self.estimated_cost_cny() <= 0.0
        )

    @property
    def effective_relay_id(self) -> str:
        if self.relay_id:
            return self.relay_id
        if self.base_url:
            return self.base_url.split("//", 1)[-1].split("/", 1)[0].lower()
        if "/" in self.model:
            return self.model.split("/", 1)[0].lower()
        return self.name

    @property
    def model_family(self) -> str:
        m = self.model.lower()
        for fam, keys in (
            ("gemini", ("gemini", "nano-banana", "banana")),
            ("openai", ("gpt-image", "dall-e", "sora")),
            ("grok", ("grok",)),
            ("kling", ("kling",)),
            ("seedance", ("seedance",)),
            ("vidu", ("vidu",)),
            ("wan", ("wan",)),
            ("hunyuan", ("hy-image", "hunyuan")),
            ("qwen", ("qwen",)),
            ("magi", ("magi",)),
        ):
            if any(k in m for k in keys):
                return fam
        return self.effective_relay_id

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


@dataclass
class GenerationRequest:
    kind: str  # "image" | "video"
    prompt: str
    out_path: Path
    ref_images: list[Path] = field(default_factory=list)
    first_frame: Path | None = None
    resolution: str | None = None
    size: str | None = None
    seconds: int = 5
    transparent: bool = False
    with_audio: bool = False
    wait: bool = True
    poll_timeout_sec: int = 300
    dry_run: bool = False


def windows_creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def api_v1_base(base_url: str) -> str:
    b = base_url.rstrip("/")
    return b if b.endswith("/v1") else f"{b}/v1"


def api_root_base(base_url: str) -> str:
    b = base_url.rstrip("/")
    return b[:-3] if b.endswith("/v1") else b


def image_to_data_uri(path: Path) -> str:
    mime = mimetypes.guess_type(str(path))[0] or "image/png"
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def image_to_b64(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")


def inspect_saved_image(path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"output_path": str(path), "size_bytes": path.stat().st_size}
    try:
        with Image.open(path) as im:
            info["width"], info["height"] = im.size
    except Exception:
        pass
    return info


def find_actual_output(requested: Path) -> Path | None:
    if requested.exists() and requested.stat().st_size > 0:
        return requested
    for ext in (".png", ".jpg", ".jpeg", ".webp", ".mp4", ".webm"):
        cand = requested.with_name(requested.stem + ext)
        if cand.exists() and cand.stat().st_size > 0:
            return cand
    return None


def extract_json_path(obj: Any, dotted_path: str) -> Any:
    """Resolve simple dotted path like 'data.task_result.videos.0.url'."""
    cur = obj
    for part in dotted_path.split("."):
        if cur is None:
            return None
        if isinstance(cur, list):
            if not part.isdigit():
                return None
            idx = int(part)
            cur = cur[idx] if 0 <= idx < len(cur) else None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def enrich_result(res: dict[str, Any], spec: ChannelSpec, *, seconds: int = 5) -> dict[str, Any]:
    res.setdefault("provider", spec.name)
    res.setdefault("tier", spec.tier)
    res.setdefault("protocol", spec.protocol)
    res.setdefault("model", spec.model)
    res.setdefault("model_family", spec.model_family)
    res.setdefault("relay_id", spec.effective_relay_id)
    res.setdefault("real_cost_cny", spec.estimated_cost_cny(seconds=seconds))
    res.setdefault("has_corner_badge", bool(spec.cap("has_corner_badge", False)))
    return res

"""Capability-aware quota waterfall, cross-relay failover, multi-protocol adapters, and two-tier probe."""

from __future__ import annotations

import base64
import datetime
import json
import mimetypes
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

import httpx
from PIL import Image

from media_forge_pkg.config import CooldownStore, ForgeConfig, ProviderSpec, update_provider_state
from media_forge_pkg.qa import qa_image_l1, qa_video

TIER_ORDER = {
    "T0_host_native_sub": 0,
    "T1_free_pool": 1,
    "T2_paid_relay": 2,
    "T3_specialist_video": 3,
}

IMAGE_PROTOCOLS = {"magpie_image", "openai_images", "openai_image", "gemini_native_image"}
VIDEO_PROTOCOLS = {"magpie_video", "newapi_video", "openai_video"}


def _windows_creationflags() -> int:
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


def _classify_error(msg: str) -> str:
    low = msg.lower()
    if any(k in low for k in ("402", "insufficient", "balance", "quota", "payment required", "欠费", "余额不足")):
        return "balance"
    if any(k in low for k in ("429", "rate limit", "too many requests", "busy")):
        return "rate_limit"
    return "error"


def _image_to_data_uri(path: Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    mime = mime or "image/png"
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _inspect_saved_image(path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"output_path": str(path), "size_bytes": path.stat().st_size}
    try:
        with Image.open(path) as im:
            info["width"], info["height"] = im.size
    except Exception:
        pass
    return info


def _find_actual_output(requested: Path) -> Path | None:
    if requested.exists() and requested.stat().st_size > 0:
        return requested
    stem = requested.stem
    for ext in (".jpg", ".jpeg", ".png", ".webp", ".mp4", ".webm"):
        cand = requested.with_name(stem + ext)
        if cand.exists() and cand.stat().st_size > 0:
            return cand
    return None


def _api_v1_base(base_url: str) -> str:
    b = base_url.rstrip("/")
    return b if b.endswith("/v1") else f"{b}/v1"


def _api_root_base(base_url: str) -> str:
    b = base_url.rstrip("/")
    return b[:-3] if b.endswith("/v1") else b


def _enrich_result(res: dict[str, Any], spec: ProviderSpec, *, seconds: int = 5) -> dict[str, Any]:
    res.setdefault("provider", spec.name)
    res.setdefault("tier", spec.tier)
    res.setdefault("protocol", spec.protocol)
    res.setdefault("model", spec.model)
    res.setdefault("relay_id", spec.effective_relay_id)
    res.setdefault("group_name", spec.group_name)
    res.setdefault("est_cost_usd", spec.estimated_cost(seconds=seconds))
    res.setdefault("real_cost_cny", spec.estimated_cost_cny(seconds=seconds))
    res.setdefault("has_corner_badge", bool(spec.cap("has_corner_badge", False)))
    return res


def select_candidates(
    cfg: ForgeConfig,
    *,
    slot_or_provider: str,
    cooldowns: CooldownStore,
    dry_run: bool = False,
    allow_unverified: bool = False,
    min_res: int | None = None,
    no_badge: bool = False,
    transparent: bool = False,
    with_audio: bool = False,
    require_i2v: bool = False,
    require_t2v: bool = False,
    min_seconds: int | None = None,
) -> tuple[list[ProviderSpec], list[dict[str, Any]]]:
    """4-stage capability & cost-quality candidate filter + ranker."""
    is_explicit_provider = slot_or_provider in (cfg.raw.get("providers") or {}) and slot_or_provider not in (cfg.raw.get("slots") or {})
    chain = cfg.slot_chain(slot_or_provider)
    eligible: list[tuple[int, ProviderSpec]] = []
    skipped: list[dict[str, Any]] = []

    for idx, spec in enumerate(chain):
        if not spec.enabled:
            skipped.append({"provider": spec.name, "skipped": "disabled"})
            continue
        if not is_explicit_provider:
            if not spec.funded or spec.status == "standby_unfunded":
                skipped.append({"provider": spec.name, "skipped": "standby_unfunded"})
                continue
            if spec.status == "broken":
                skipped.append({"provider": spec.name, "skipped": "status:broken"})
                continue
            if spec.status == "unverified" and not allow_unverified:
                skipped.append({"provider": spec.name, "skipped": "unverified"})
                continue
        if not dry_run:
            cd = cooldowns.is_cooling(spec.name)
            if cd:
                skipped.append({"provider": spec.name, "skipped": f"cooldown:{cd.get('reason','')[:80]}"})
                continue
            if spec.api_key_env and not spec.api_key:
                skipped.append({"provider": spec.name, "skipped": f"missing_secret:{spec.api_key_env}"})
                continue

        # Capability filters
        if min_res is not None:
            max_res = int(spec.cap("max_res", 0) or 0)
            if max_res < min_res:
                skipped.append({"provider": spec.name, "skipped": f"cap:max_res={max_res}<{min_res}"})
                continue
        if no_badge and bool(spec.cap("has_corner_badge", False)):
            skipped.append({"provider": spec.name, "skipped": "cap:has_corner_badge"})
            continue
        if transparent and not bool(spec.cap("supports_transparent", False)):
            skipped.append({"provider": spec.name, "skipped": "cap:no_transparent"})
            continue
        if with_audio and not bool(spec.cap("supports_native_audio", False)):
            skipped.append({"provider": spec.name, "skipped": "cap:no_native_audio"})
            continue
        if require_i2v and not bool(spec.cap("supports_i2v", True)):
            skipped.append({"provider": spec.name, "skipped": "cap:no_i2v"})
            continue
        if require_t2v and not bool(spec.cap("supports_t2v", True)):
            skipped.append({"provider": spec.name, "skipped": "cap:no_t2v"})
            continue
        if min_seconds is not None:
            max_sec = int(spec.cap("max_seconds", 10) or 10)
            if max_sec < min_seconds:
                skipped.append({"provider": spec.name, "skipped": f"cap:max_seconds={max_sec}<{min_seconds}"})
                continue

        eligible.append((idx, spec))

    # Stage 2: Rank by tier -> (quality-first for hero/cinema, cost-first for batch/i2v/t2v)
    quality_first = slot_or_provider in ("img.hero", "vid.cinema")

    def _sort_key(item: tuple[int, ProviderSpec]) -> tuple[Any, ...]:
        orig_idx, sp = item
        t_rank = TIER_ORDER.get(sp.tier, 5)
        cost = sp.estimated_cost_cny(seconds=min_seconds or 5)
        if quality_first:
            return (t_rank, -sp.quality_score, cost, orig_idx)
        return (t_rank, cost, -sp.quality_score, orig_idx)

    eligible.sort(key=_sort_key)
    return [sp for _, sp in eligible], skipped


def _pop_next_diverse(remaining: list[ProviderSpec], failed_relays: set[str]) -> ProviderSpec:
    """Stage 3: Cross-relay diversity failover — prefer untouched relay domains before retrying same relay."""
    for i, sp in enumerate(remaining):
        if sp.effective_relay_id not in failed_relays:
            return remaining.pop(i)
    return remaining.pop(0)


def _run_magpie_image(
    cfg: ForgeConfig,
    spec: ProviderSpec,
    *,
    prompt: str,
    out_path: Path,
    ref_images: list[Path],
    resolution: str | None = None,
    size: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    cmd = [
        cfg.magpie_bin,
        "tool",
        "generate_image",
        "--model",
        spec.model,
        "--prompt",
        prompt,
        "-o",
        str(out_path),
    ]
    for ref in ref_images:
        cmd.extend(["--reference_images", str(ref)])
    if resolution:
        cmd.extend(["--resolution", resolution])
    if size:
        cmd.extend(["--size", size])

    if dry_run:
        return _enrich_result({"dry_run": True, "cmd": cmd}, spec)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=cfg.image_timeout_sec,
        stdin=subprocess.DEVNULL,
        creationflags=_windows_creationflags(),
    )
    actual = _find_actual_output(out_path)
    if res.returncode != 0 or actual is None:
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        raise RuntimeError(f"magpie_image failed ({spec.model}): {detail[:300]}")
    return _enrich_result(_inspect_saved_image(actual), spec)


def _run_openai_image(
    spec: ProviderSpec,
    *,
    prompt: str,
    out_path: Path,
    ref_images: list[Path],
    size: str | None = None,
    transparent: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not spec.base_url:
        raise RuntimeError(f"Provider '{spec.name}' missing base_url")
    if not spec.api_key and not dry_run:
        raise RuntimeError(f"Provider '{spec.name}' missing secret ({spec.api_key_env})")
    base = _api_v1_base(spec.base_url)
    endpoint = f"{base}/images/edits" if ref_images else f"{base}/images/generations"
    payload: dict[str, Any] = {"model": spec.model, "prompt": prompt}
    for k, v in spec.extra_params.items():
        if k not in ("api_style",):
            payload[k] = v
    if size:
        payload["size"] = size
    if transparent:
        payload["background"] = "transparent"
        payload.setdefault("output_format", "png")

    if dry_run:
        return _enrich_result({"dry_run": True, "endpoint": endpoint, "payload": payload}, spec)

    headers = {
        "Authorization": f"Bearer {spec.api_key}",
        "User-Agent": "openai-python/1.66.0",
        **spec.extra_headers,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=180.0, follow_redirects=True) as client:
        if ref_images:
            field_name = "image" if len(ref_images) == 1 else "image[]"
            files = [(field_name, (p.name, p.read_bytes(), mimetypes.guess_type(str(p))[0] or "image/png")) for p in ref_images]
            form_data = {k: str(v) for k, v in payload.items()}
            resp = client.post(endpoint, headers=headers, data=form_data, files=files)
        else:
            resp = client.post(endpoint, headers={**headers, "Content-Type": "application/json"}, json=payload)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code} from {spec.name} ({endpoint}): {resp.text[:260]}")
        body = resp.json()

    first = (body.get("data") or [{}])[0]
    if first.get("b64_json"):
        out_path.write_bytes(base64.b64decode(first["b64_json"]))
    elif first.get("url"):
        with httpx.Client(timeout=120.0, follow_redirects=True) as dl:
            r = dl.get(first["url"])
            r.raise_for_status()
            out_path.write_bytes(r.content)
    else:
        raise RuntimeError(f"Unexpected image response from {spec.name}: {str(body)[:220]}")

    return _enrich_result(_inspect_saved_image(out_path), spec)


def _extract_image_from_text_or_parts(text: str, out_path: Path) -> bool:
    m_b64 = re.search(r"data:image/[a-zA-Z0-9+.-]+;base64,([A-Za-z0-9+/=\s]+)", text)
    if m_b64:
        raw_b64 = re.sub(r"\s+", "", m_b64.group(1))
        out_path.write_bytes(base64.b64decode(raw_b64))
        return True
    m_url = re.search(r"https?://[^\s\)\"'>]+(?:\.(?:png|jpg|jpeg|webp)|/[^\s\)\"'>]*)", text)
    if m_url:
        url = m_url.group(0).rstrip(".,);")
        with httpx.Client(timeout=120.0, follow_redirects=True) as dl:
            r = dl.get(url)
            r.raise_for_status()
            if len(r.content) > 1024:
                out_path.write_bytes(r.content)
                return True
    return False


def _run_gemini_native_image(
    spec: ProviderSpec,
    *,
    prompt: str,
    out_path: Path,
    ref_images: list[Path],
    resolution: str | None = None,
    size: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not spec.base_url:
        raise RuntimeError(f"Provider '{spec.name}' missing base_url")
    if not spec.api_key and not dry_run:
        raise RuntimeError(f"Provider '{spec.name}' missing secret ({spec.api_key_env})")

    api_style = str(spec.extra_params.get("api_style") or "gemini_native")
    if api_style == "openai_chat":
        endpoint = f"{_api_v1_base(spec.base_url)}/chat/completions"
        content_parts: list[Any] = [{"type": "text", "text": prompt}]
        for rp in ref_images:
            content_parts.append({"type": "image_url", "image_url": {"url": _image_to_data_uri(rp)}})
        payload: dict[str, Any] = {
            "model": spec.model,
            "messages": [{"role": "user", "content": content_parts if ref_images else prompt}],
            "stream": False,
        }
        if dry_run:
            return _enrich_result({"dry_run": True, "endpoint": endpoint, "api_style": api_style, "model": spec.model}, spec)
        headers = {
            "Authorization": f"Bearer {spec.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "openai-python/1.66.0",
            **spec.extra_headers,
        }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with httpx.Client(timeout=180.0, follow_redirects=True) as client:
            resp = client.post(endpoint, headers=headers, json=payload)
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code} from {spec.name} ({endpoint}): {resp.text[:260]}")
            body = resp.json()
        msg = ((body.get("choices") or [{}])[0].get("message") or {})
        saved = False
        # OpenAI/Gemini chat-image wrappers can put images in message.images or message.content
        for img_item in msg.get("images") or []:
            u = img_item.get("image_url", {}).get("url") if isinstance(img_item, dict) else str(img_item)
            if u and _extract_image_from_text_or_parts(u, out_path):
                saved = True
                break
        if not saved:
            content = msg.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict):
                        if part.get("type") == "image_url" and _extract_image_from_text_or_parts(str((part.get("image_url") or {}).get("url", "")), out_path):
                            saved = True
                            break
                        if part.get("text") and _extract_image_from_text_or_parts(str(part["text"]), out_path):
                            saved = True
                            break
            elif isinstance(content, str):
                saved = _extract_image_from_text_or_parts(content, out_path)
        if not saved:
            raise RuntimeError(f"No image extracted from chat response ({spec.name}): {str(body)[:240]}")
        return _enrich_result(_inspect_saved_image(out_path), spec)

    # Default: Gemini native /v1beta/models/{model}:generateContent
    root = _api_root_base(spec.base_url)
    endpoint = f"{root}/v1beta/models/{spec.model}:generateContent"
    parts: list[dict[str, Any]] = []
    for rp in ref_images:
        mime = mimetypes.guess_type(str(rp))[0] or "image/png"
        parts.append({"inlineData": {"mimeType": mime, "data": base64.b64encode(rp.read_bytes()).decode("ascii")}})
    parts.append({"text": prompt})
    gen_cfg: dict[str, Any] = {"responseModalities": ["TEXT", "IMAGE"]}
    img_cfg: dict[str, Any] = {}
    if size and ":" in size:
        img_cfg["aspectRatio"] = size
    elif spec.extra_params.get("aspectRatio"):
        img_cfg["aspectRatio"] = spec.extra_params["aspectRatio"]
    if resolution:
        img_cfg["imageSize"] = resolution.upper()
    elif spec.extra_params.get("imageSize"):
        img_cfg["imageSize"] = spec.extra_params["imageSize"]
    if img_cfg:
        gen_cfg["imageConfig"] = img_cfg

    payload = {"contents": [{"role": "user", "parts": parts}], "generationConfig": gen_cfg}
    if dry_run:
        return _enrich_result({"dry_run": True, "endpoint": endpoint, "api_style": api_style, "model": spec.model}, spec)

    headers = {
        "Authorization": f"Bearer {spec.api_key}",
        "x-goog-api-key": spec.api_key,
        "Content-Type": "application/json",
        "User-Agent": "google-genai/1.0",
        **spec.extra_headers,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=180.0, follow_redirects=True) as client:
        resp = client.post(endpoint, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code} from {spec.name} ({endpoint}): {resp.text[:260]}")
        body = resp.json()

    saved = False
    for cand in body.get("candidates") or []:
        for part in (cand.get("content") or {}).get("parts") or []:
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict) and inline.get("data"):
                out_path.write_bytes(base64.b64decode(inline["data"]))
                saved = True
                break
            if part.get("text") and _extract_image_from_text_or_parts(str(part["text"]), out_path):
                saved = True
                break
        if saved:
            break
    if not saved:
        raise RuntimeError(f"No inline image found in Gemini response ({spec.name}): {str(body)[:240]}")
    return _enrich_result(_inspect_saved_image(out_path), spec)


_HD_VIDEO_SIZE_MAP = {
    "16:9": "1920x1080",
    "9:16": "1080x1920",
    "1:1": "1080x1080",
}


def _normalize_magpie_video_size(size: str | None) -> str | None:
    if not size:
        return None
    return _HD_VIDEO_SIZE_MAP.get(size.strip(), size.strip())


def _run_magpie_video(
    cfg: ForgeConfig,
    spec: ProviderSpec,
    *,
    prompt: str,
    out_path: Path,
    first_frame: Path | None = None,
    seconds: int = 5,
    size: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    cmd = [
        cfg.magpie_bin,
        "tool",
        "generate_video",
        "--model",
        spec.model,
        "--prompt",
        prompt,
        "--seconds",
        str(seconds),
        "-o",
        str(out_path),
    ]
    if first_frame:
        cmd.extend(["--image", str(first_frame)])
    hd_size = _normalize_magpie_video_size(size)
    if hd_size:
        cmd.extend(["--size", hd_size])

    if dry_run:
        return _enrich_result({"dry_run": True, "cmd": cmd}, spec, seconds=seconds)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=cfg.video_timeout_sec,
            stdin=subprocess.DEVNULL,
            creationflags=_windows_creationflags(),
        )
    except subprocess.TimeoutExpired as exc:
        actual = _find_actual_output(out_path)
        if actual is not None:
            return _enrich_result(
                {
                    "status": "completed",
                    "output_path": str(actual),
                    "size_bytes": actual.stat().st_size,
                    "note": "Completed right at subprocess timeout boundary; file verified on disk.",
                },
                spec,
                seconds=seconds,
            )
        raise RuntimeError(f"magpie_video timed out after {cfg.video_timeout_sec}s: {exc}") from exc

    actual = _find_actual_output(out_path)
    combined = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    if actual is not None:
        return _enrich_result(
            {"status": "completed", "output_path": str(actual), "size_bytes": actual.stat().st_size},
            spec,
            seconds=seconds,
        )
    m = re.search(r"\b((?:vid|img|gen)_[a-zA-Z0-9_-]{6,})\b", combined)
    if res.returncode == 0 and m:
        return _enrich_result(
            {"status": "submitted", "remote_task_id": m.group(1), "output_path": str(out_path)},
            spec,
            seconds=seconds,
        )
    raise RuntimeError(f"magpie_video failed ({spec.model}): {combined[:300]}")


def _extract_video_url_from_body(body: dict[str, Any]) -> str | None:
    for candidate in (
        body.get("video_url"),
        body.get("url"),
        (body.get("content") or {}).get("video_url") if isinstance(body.get("content"), dict) else None,
        (body.get("data") or {}).get("video_url") if isinstance(body.get("data"), dict) else None,
        (body.get("data") or {}).get("url") if isinstance(body.get("data"), dict) else None,
        (body.get("data") or {}).get("output") if isinstance(body.get("data"), dict) else None,
    ):
        if isinstance(candidate, str) and candidate.startswith("http"):
            return candidate
    data = body.get("data")
    if isinstance(data, dict):
        outputs = data.get("outputs") or data.get("videos")
        if isinstance(outputs, list) and outputs:
            first = outputs[0]
            if isinstance(first, str) and first.startswith("http"):
                return first
            if isinstance(first, dict) and isinstance(first.get("url"), str):
                return first["url"]
    return None


def _run_newapi_video_submit(
    spec: ProviderSpec,
    *,
    prompt: str,
    out_path: Path,
    first_frame: Path | None = None,
    seconds: int = 5,
    size: str | None = None,
    with_audio: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not spec.base_url:
        raise RuntimeError(f"Provider '{spec.name}' missing base_url")
    if not spec.api_key and not dry_run:
        raise RuntimeError(f"Provider '{spec.name}' missing secret ({spec.api_key_env})")
    ep = spec.video_endpoint if spec.video_endpoint.startswith("/") else f"/{spec.video_endpoint}"
    url = f"{_api_root_base(spec.base_url)}{ep}"

    ep_meta_keys = {"image_field", "duration_field", "status_endpoint", "upload_mode", "aspect_field"}
    payload: dict[str, Any] = {"model": spec.model, "prompt": prompt}
    for k, v in spec.extra_params.items():
        if k not in ep_meta_keys:
            payload[k] = v

    dur_field = str(spec.extra_params.get("duration_field") or "duration")
    if dur_field != "none":
        payload[dur_field] = seconds
    if size:
        aspect_field = str(spec.extra_params.get("aspect_field") or ("aspect_ratio" if ":" in size else "size"))
        payload[aspect_field] = size
    if with_audio and spec.cap("supports_native_audio", False):
        payload.setdefault("generate_audio", True)
    if first_frame:
        img_field = str(spec.extra_params.get("image_field") or "image")
        uri = _image_to_data_uri(first_frame)
        if img_field in ("images", "image_urls"):
            payload[img_field] = [uri]
        else:
            payload[img_field] = uri

    if dry_run:
        safe_payload = {**payload}
        for fk in ("image", "image_url", "first_frame_image", "images", "image_urls"):
            if fk in safe_payload:
                safe_payload[fk] = f"<data-uri:{first_frame.name if first_frame else 'img'}>"
        return _enrich_result({"dry_run": True, "endpoint": url, "payload": safe_payload}, spec, seconds=seconds)

    headers = {
        "Authorization": f"Bearer {spec.api_key}",
        "Content-Type": "application/json",
        "User-Agent": "openai-python/1.66.0",
        **spec.extra_headers,
    }
    with httpx.Client(timeout=120.0, follow_redirects=True) as client:
        resp = client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code} from {spec.name} ({url}): {resp.text[:280]}")
        body = resp.json()

    task_id = (
        body.get("id")
        or body.get("task_id")
        or ((body.get("data") or {}).get("id") if isinstance(body.get("data"), dict) else None)
        or ((body.get("data") or {}).get("task_id") if isinstance(body.get("data"), dict) else None)
    )
    video_url = _extract_video_url_from_body(body)
    if video_url:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with httpx.Client(timeout=180.0, follow_redirects=True) as dl:
            r = dl.get(video_url)
            r.raise_for_status()
            out_path.write_bytes(r.content)
        return _enrich_result(
            {"status": "completed", "output_path": str(out_path), "size_bytes": out_path.stat().st_size},
            spec,
            seconds=seconds,
        )
    if not task_id:
        raise RuntimeError(f"No task id returned by {spec.name}: {str(body)[:240]}")
    return _enrich_result(
        {"status": "submitted", "remote_task_id": str(task_id), "output_path": str(out_path)},
        spec,
        seconds=seconds,
    )


def _run_openai_video_submit(
    spec: ProviderSpec,
    *,
    prompt: str,
    out_path: Path,
    first_frame: Path | None = None,
    seconds: int = 5,
    size: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not spec.base_url:
        raise RuntimeError(f"Provider '{spec.name}' missing base_url")
    if not spec.api_key and not dry_run:
        raise RuntimeError(f"Provider '{spec.name}' missing secret ({spec.api_key_env})")
    ep = spec.video_endpoint if spec.video_endpoint.startswith("/") else f"/{spec.video_endpoint}"
    url = f"{_api_root_base(spec.base_url)}{ep}"
    payload: dict[str, Any] = {"model": spec.model, "prompt": prompt, "seconds": str(seconds)}
    for k, v in spec.extra_params.items():
        if k not in ("upload_mode", "status_endpoint"):
            payload[k] = v
    if size:
        payload["size"] = _HD_VIDEO_SIZE_MAP.get(size.strip(), size.strip())

    upload_mode = str(spec.extra_params.get("upload_mode") or "multipart")
    if dry_run:
        return _enrich_result({"dry_run": True, "endpoint": url, "upload_mode": upload_mode, "payload": payload}, spec, seconds=seconds)

    headers = {
        "Authorization": f"Bearer {spec.api_key}",
        "User-Agent": "openai-python/1.66.0",
        **spec.extra_headers,
    }
    with httpx.Client(timeout=120.0, follow_redirects=True) as client:
        if first_frame and upload_mode == "multipart":
            mime = mimetypes.guess_type(str(first_frame))[0] or "image/png"
            files = {"input_reference": (first_frame.name, first_frame.read_bytes(), mime)}
            form = {k: str(v) for k, v in payload.items()}
            resp = client.post(url, headers=headers, data=form, files=files)
        else:
            body_json = dict(payload)
            if first_frame:
                body_json["image"] = _image_to_data_uri(first_frame)
            resp = client.post(url, headers={**headers, "Content-Type": "application/json"}, json=body_json)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code} from {spec.name} ({url}): {resp.text[:280]}")
        body = resp.json()

    task_id = body.get("id") or body.get("task_id") or ((body.get("data") or {}).get("id") if isinstance(body.get("data"), dict) else None)
    video_url = _extract_video_url_from_body(body)
    if video_url:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with httpx.Client(timeout=180.0, follow_redirects=True) as dl:
            r = dl.get(video_url)
            r.raise_for_status()
            out_path.write_bytes(r.content)
        return _enrich_result(
            {"status": "completed", "output_path": str(out_path), "size_bytes": out_path.stat().st_size},
            spec,
            seconds=seconds,
        )
    if not task_id:
        raise RuntimeError(f"No task id returned by {spec.name}: {str(body)[:240]}")
    return _enrich_result(
        {"status": "submitted", "remote_task_id": str(task_id), "output_path": str(out_path)},
        spec,
        seconds=seconds,
    )


def pull_video_result(
    cfg: ForgeConfig,
    spec: ProviderSpec,
    *,
    remote_task_id: str,
    out_path: Path,
) -> dict[str, Any]:
    if spec.protocol == "magpie_video":
        cmd = [cfg.magpie_bin, "tool", "generation_result", "--id", remote_task_id, "-o", str(out_path)]
        out_path.parent.mkdir(parents=True, exist_ok=True)
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=cfg.video_timeout_sec,
            stdin=subprocess.DEVNULL,
            creationflags=_windows_creationflags(),
        )
        actual = _find_actual_output(out_path)
        if res.returncode == 0 and actual is not None:
            return {"status": "completed", "output_path": str(actual), "size_bytes": actual.stat().st_size}
        return {"status": "pending", "detail": (res.stdout or res.stderr or "").strip()[:240]}

    if spec.protocol in ("newapi_video", "openai_video"):
        if not spec.api_key:
            raise RuntimeError(f"Provider '{spec.name}' missing secret ({spec.api_key_env})")
        ep = spec.video_endpoint if spec.video_endpoint.startswith("/") else f"/{spec.video_endpoint}"
        root = _api_root_base(spec.base_url)
        status_tpl = str(spec.extra_params.get("status_endpoint") or f"{ep}/{{id}}")
        url = f"{root}{status_tpl.format(id=remote_task_id)}"
        headers = {"Authorization": f"Bearer {spec.api_key}", "User-Agent": "openai-python/1.66.0", **spec.extra_headers}
        with httpx.Client(timeout=60.0, follow_redirects=True) as client:
            resp = client.get(url, headers=headers)
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code} polling {spec.name} ({url}): {resp.text[:240]}")
            body = resp.json()

        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        status = str(body.get("status") or data.get("status") or data.get("task_status") or "unknown").lower()
        video_url = _extract_video_url_from_body(body)
        if status in ("succeeded", "completed", "done", "success"):
            out_path.parent.mkdir(parents=True, exist_ok=True)
            if video_url:
                with httpx.Client(timeout=180.0, follow_redirects=True) as dl:
                    r = dl.get(video_url)
                    r.raise_for_status()
                    out_path.write_bytes(r.content)
                return {"status": "completed", "output_path": str(out_path), "size_bytes": out_path.stat().st_size}
            if spec.protocol == "openai_video":
                content_url = f"{root}{ep}/{remote_task_id}/content"
                with httpx.Client(timeout=180.0, follow_redirects=True) as dl:
                    r = dl.get(content_url, headers=headers)
                    r.raise_for_status()
                    out_path.write_bytes(r.content)
                return {"status": "completed", "output_path": str(out_path), "size_bytes": out_path.stat().st_size}
        if status in ("failed", "error", "cancelled", "canceled"):
            return {"status": "failed", "raw": body}
        return {"status": status, "raw": body}

    raise ValueError(f"Unsupported video pull protocol: {spec.protocol}")


def execute_image_waterfall(
    cfg: ForgeConfig,
    *,
    slot_or_provider: str,
    prompt: str,
    out_path: Path,
    ref_images: list[Path] | None = None,
    resolution: str | None = None,
    size: str | None = None,
    min_res: int | None = None,
    no_badge: bool = False,
    transparent: bool = False,
    allow_unverified: bool = False,
    dry_run: bool = False,
    runner_fn: Callable[[ProviderSpec], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    refs = ref_images or []
    cooldowns = CooldownStore(cfg.home_dir)
    remaining, attempts = select_candidates(
        cfg,
        slot_or_provider=slot_or_provider,
        cooldowns=cooldowns,
        dry_run=dry_run,
        allow_unverified=allow_unverified,
        min_res=min_res,
        no_badge=no_badge,
        transparent=transparent,
    )
    cd_mins = cfg.raw.get("cooldown_minutes") or {}
    failed_relays: set[str] = set()

    while remaining:
        spec = _pop_next_diverse(remaining, failed_relays)
        try:
            if runner_fn is not None:
                res = _enrich_result(dict(runner_fn(spec)), spec)
            elif spec.protocol == "magpie_image":
                res = _run_magpie_image(
                    cfg, spec, prompt=prompt, out_path=out_path, ref_images=refs,
                    resolution=resolution, size=size, dry_run=dry_run,
                )
            elif spec.protocol in ("openai_images", "openai_image"):
                res = _run_openai_image(
                    spec, prompt=prompt, out_path=out_path, ref_images=refs,
                    size=size, transparent=transparent, dry_run=dry_run,
                )
            elif spec.protocol == "gemini_native_image":
                res = _run_gemini_native_image(
                    spec, prompt=prompt, out_path=out_path, ref_images=refs,
                    resolution=resolution, size=size, dry_run=dry_run,
                )
            else:
                raise ValueError(f"Unsupported image protocol '{spec.protocol}'")
            res["waterfall_attempts"] = attempts
            return res
        except Exception as exc:
            err_msg = str(exc)
            kind = _classify_error(err_msg)
            mins = int(cd_mins.get(kind, 15))
            if not dry_run:
                cooldowns.mark_cooldown(spec.name, reason=err_msg, minutes=mins)
            failed_relays.add(spec.effective_relay_id)
            attempts.append({
                "provider": spec.name,
                "relay_id": spec.effective_relay_id,
                "error": err_msg[:220],
                "cooldown_min": mins,
            })

    raise RuntimeError(f"All waterfall providers failed for '{slot_or_provider}': {json.dumps(attempts, ensure_ascii=False)}")


def execute_video_waterfall(
    cfg: ForgeConfig,
    *,
    slot_or_provider: str,
    prompt: str,
    out_path: Path,
    first_frame: Path | None = None,
    seconds: int = 5,
    size: str | None = None,
    min_res: int | None = None,
    no_badge: bool = False,
    with_audio: bool = False,
    require_i2v: bool | None = None,
    require_t2v: bool = False,
    allow_unverified: bool = False,
    dry_run: bool = False,
    runner_fn: Callable[[ProviderSpec], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    cooldowns = CooldownStore(cfg.home_dir)
    need_i2v = bool(first_frame is not None) if require_i2v is None else require_i2v
    remaining, attempts = select_candidates(
        cfg,
        slot_or_provider=slot_or_provider,
        cooldowns=cooldowns,
        dry_run=dry_run,
        allow_unverified=allow_unverified,
        min_res=min_res,
        no_badge=no_badge,
        with_audio=with_audio,
        require_i2v=need_i2v,
        require_t2v=require_t2v,
        min_seconds=seconds,
    )
    cd_mins = cfg.raw.get("cooldown_minutes") or {}
    failed_relays: set[str] = set()

    while remaining:
        spec = _pop_next_diverse(remaining, failed_relays)
        try:
            if runner_fn is not None:
                res = _enrich_result(dict(runner_fn(spec)), spec, seconds=seconds)
            elif spec.protocol == "magpie_video":
                res = _run_magpie_video(
                    cfg, spec, prompt=prompt, out_path=out_path, first_frame=first_frame,
                    seconds=seconds, size=size, dry_run=dry_run,
                )
            elif spec.protocol == "newapi_video":
                res = _run_newapi_video_submit(
                    spec, prompt=prompt, out_path=out_path, first_frame=first_frame,
                    seconds=seconds, size=size, with_audio=with_audio, dry_run=dry_run,
                )
            elif spec.protocol == "openai_video":
                res = _run_openai_video_submit(
                    spec, prompt=prompt, out_path=out_path, first_frame=first_frame,
                    seconds=seconds, size=size, dry_run=dry_run,
                )
            else:
                raise ValueError(f"Unsupported video protocol '{spec.protocol}'")
            res["waterfall_attempts"] = attempts
            return res
        except Exception as exc:
            err_msg = str(exc)
            kind = _classify_error(err_msg)
            mins = int(cd_mins.get(kind, 15))
            if not dry_run:
                cooldowns.mark_cooldown(spec.name, reason=err_msg, minutes=mins)
            failed_relays.add(spec.effective_relay_id)
            attempts.append({
                "provider": spec.name,
                "relay_id": spec.effective_relay_id,
                "error": err_msg[:220],
                "cooldown_min": mins,
            })

    raise RuntimeError(f"All video waterfall providers failed for '{slot_or_provider}': {json.dumps(attempts, ensure_ascii=False)}")


def probe_provider(
    cfg: ForgeConfig,
    provider_name: str,
    *,
    mode: str = "preflight",
    max_budget_cny: float = 0.5,
    save: bool = True,
    poll_timeout_sec: int = 240,
    preflight_fn: Callable[[ProviderSpec], dict[str, Any]] | None = None,
    live_fn: Callable[[ProviderSpec, Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Two-tier channel probe: L0 preflight ($0) or L1 minimal live verification (budget-capped)."""
    spec = cfg.get_provider(provider_name)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")

    if mode == "preflight":
        if preflight_fn is not None:
            report = dict(preflight_fn(spec))
        elif spec.protocol in ("magpie_image", "magpie_video"):
            report = _preflight_magpie(cfg, spec)
        else:
            report = _preflight_http_relay(spec)

        report.setdefault("provider", spec.name)
        report.setdefault("protocol", spec.protocol)
        report.setdefault("model", spec.model)
        report.setdefault("relay_id", spec.effective_relay_id)
        report.setdefault("group_name", spec.group_name)
        report.setdefault("mode", "preflight")
        report.setdefault("cost_cny", 0.0)

        if save and report.get("status_suggestion"):
            update_provider_state(
                cfg,
                spec.name,
                status=report["status_suggestion"],
                probe_notes=str(report.get("note") or ""),
                save=True,
            )
        return report

    if mode == "live":
        if not spec.funded or spec.status == "standby_unfunded":
            return {
                "provider": spec.name,
                "mode": "live",
                "ok": False,
                "skipped": "standby_unfunded",
                "cost_cny": 0.0,
            }
        probe_sec = 4 if spec.real_cost_per_sec_cny > 0 or spec.est_cost_per_sec_usd > 0 else 5
        est_cny = spec.estimated_cost_cny(seconds=probe_sec)
        if est_cny > max_budget_cny:
            return {
                "provider": spec.name,
                "mode": "live",
                "ok": False,
                "skipped": f"over_budget:est_cny={est_cny:.3f}>max={max_budget_cny:.3f}",
                "cost_cny": 0.0,
            }

        probe_dir = cfg.home_dir / "probe_cache"
        probe_dir.mkdir(parents=True, exist_ok=True)
        ts_slug = int(time.time())
        is_video = spec.protocol in VIDEO_PROTOCOLS
        out_path = probe_dir / f"probe_{spec.name}_{ts_slug}.{'mp4' if is_video else 'png'}"

        try:
            if live_fn is not None:
                res = dict(live_fn(spec, out_path))
            elif not is_video:
                res = execute_image_waterfall(
                    cfg,
                    slot_or_provider=spec.name,
                    prompt="Minimalist brushed stainless steel watch case resting on matte light slate studio table, soft natural daylight, crisp product photography",
                    out_path=out_path,
                    allow_unverified=True,
                )
            else:
                probe_first_frame: Path | None = None
                if spec.cap("supports_i2v", False) and not spec.cap("supports_t2v", True):
                    existing_imgs = sorted(probe_dir.glob("probe_*.png"))
                    if existing_imgs:
                        probe_first_frame = existing_imgs[0]
                    else:
                        probe_first_frame = probe_dir / f"probe_ref_{ts_slug}.png"
                        Image.new("RGB", (1280, 720), (215, 220, 226)).save(probe_first_frame, format="PNG")
                res = execute_video_waterfall(
                    cfg,
                    slot_or_provider=spec.name,
                    prompt="Slow smooth macro studio camera orbit around the brushed stainless steel watch case under warm daylight, sharp focus",
                    out_path=out_path,
                    first_frame=probe_first_frame,
                    seconds=probe_sec,
                    size="16:9",
                    require_i2v=False,
                    require_t2v=False,
                    allow_unverified=True,
                )
                if res.get("status") == "submitted" and res.get("remote_task_id"):
                    deadline = time.time() + poll_timeout_sec
                    while time.time() < deadline:
                        time.sleep(6)
                        polled = pull_video_result(cfg, spec, remote_task_id=str(res["remote_task_id"]), out_path=out_path)
                        if polled.get("status") == "completed":
                            res.update(polled)
                            break
                        if polled.get("status") == "failed":
                            raise RuntimeError(f"Video task failed: {str(polled.get('raw', ''))[:240]}")
                    if res.get("status") != "completed":
                        raise RuntimeError(f"Video probe timed out after {poll_timeout_sec}s (task={res.get('remote_task_id')})")

            actual = Path(str(res.get("output_path") or out_path))
            cap_updates: dict[str, Any] = {}
            qa_info: dict[str, Any] = {}
            if not is_video and actual.exists():
                qa_info = qa_image_l1(actual, min_dim=256)
                w = int(qa_info.get("metrics", {}).get("width") or res.get("width") or 0)
                h = int(qa_info.get("metrics", {}).get("height") or res.get("height") or 0)
                if max(w, h) > 0:
                    cap_updates["max_res"] = max(w, h)
            elif is_video and actual.exists():
                qa_info = qa_video(actual, analyze_dynamics=True)
                meta = qa_info.get("meta") or {}
                w = int(meta.get("width") or 0)
                h = int(meta.get("height") or 0)
                if min(w, h) > 0:
                    cap_updates["max_res"] = min(w, h)
                dyn = qa_info.get("dynamics") or {}
                if "persistent_corner_badge_suspected" in dyn:
                    cap_updates["has_corner_badge"] = bool(dyn["persistent_corner_badge_suspected"])

            note = f"L1 live OK ({actual.name}, res={cap_updates.get('max_res', '?')}, badge={cap_updates.get('has_corner_badge', False)})"
            if save:
                update_provider_state(
                    cfg,
                    spec.name,
                    status="verified",
                    verified_at=now_iso,
                    probe_notes=note,
                    capability_updates=cap_updates,
                    save=True,
                )
            return {
                "provider": spec.name,
                "mode": "live",
                "ok": True,
                "status": "verified",
                "output_path": str(actual),
                "measured_capabilities": cap_updates,
                "cost_cny": est_cny,
                "note": note,
            }
        except Exception as exc:
            err = str(exc)[:260]
            new_status = "standby_unfunded" if _classify_error(err) == "balance" else "broken"
            if save:
                update_provider_state(
                    cfg,
                    spec.name,
                    status=new_status,
                    funded=(False if new_status == "standby_unfunded" else None),
                    probe_notes=f"L1 live failed: {err}",
                    save=True,
                )
            return {
                "provider": spec.name,
                "mode": "live",
                "ok": False,
                "status": new_status,
                "error": err,
                "cost_cny": 0.0,
            }

    raise ValueError(f"Unknown probe mode '{mode}'. Use 'preflight' or 'live'.")


def _preflight_magpie(cfg: ForgeConfig, spec: ProviderSpec) -> dict[str, Any]:
    import shutil as _shutil

    bin_ok = Path(cfg.magpie_bin).exists() or bool(_shutil.which(cfg.magpie_bin))
    if not bin_ok:
        return {"ok": False, "note": f"Magpie binary not found: {cfg.magpie_bin}", "status_suggestion": "broken"}
    url = f"{cfg.magpie_gateway_url}/v1/models"
    try:
        with httpx.Client(timeout=8.0) as client:
            r = client.get(url)
            if r.status_code != 200:
                return {"ok": False, "http_status": r.status_code, "note": f"Magpie gateway HTTP {r.status_code}"}
            data = r.json().get("data") or []
            ids = {str(m.get("id")) for m in data if isinstance(m, dict)}
            prefix = spec.model.split("/", 1)[0] if "/" in spec.model else ""
            # Note: Magpie /v1/models lists chat models; plugin media providers (ai-studio, workbuddy-ai)
            # are invoked via `magpie tool generate_image/generate_video` directly.
            listed = spec.model in ids
            prefix_seen = any(m.startswith(prefix + "/") for m in ids) if prefix else False
            plugin_media = prefix in ("ai-studio", "workbuddy-ai")
            ok = listed or prefix_seen or plugin_media
            return {
                "ok": ok,
                "http_status": 200,
                "model_listed": listed,
                "note": (
                    "Magpie gateway healthy; model listed in /v1/models"
                    if listed
                    else (
                        f"Magpie gateway healthy; plugin media provider '{prefix}' ready"
                        if plugin_media
                        else (f"Magpie gateway healthy; provider '{prefix}' active" if prefix_seen else f"Provider '{prefix}' not seen in Magpie gateway")
                    )
                ),
                "status_suggestion": None if ok else "broken",
            }
    except Exception as exc:
        return {"ok": False, "note": f"Magpie gateway unreachable: {str(exc)[:160]}"}


def _preflight_http_relay(spec: ProviderSpec) -> dict[str, Any]:
    if not spec.base_url:
        return {"ok": False, "note": "missing base_url", "status_suggestion": "broken"}
    if not spec.api_key:
        return {"ok": False, "note": f"missing secret {spec.api_key_env}", "status_suggestion": "broken"}

    models_url = f"{_api_v1_base(spec.base_url)}/models"
    headers = {"Authorization": f"Bearer {spec.api_key}", "User-Agent": "openai-python/1.66.0", **spec.extra_headers}
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True) as client:
            r = client.get(models_url, headers=headers)
            if r.status_code in (401, 403):
                return {
                    "ok": False,
                    "http_status": r.status_code,
                    "note": f"Auth rejected ({r.status_code}): {r.text[:140]}",
                    "status_suggestion": "broken",
                }
            if r.status_code == 200:
                body = r.json()
                ids = {str(m.get("id")) for m in (body.get("data") or []) if isinstance(m, dict)}
                found = spec.model in ids
                note = (
                    f"Auth OK; model '{spec.model}' visible in bound group ({len(ids)} models)"
                    if found
                    else f"Auth OK ({len(ids)} models listed), exact id '{spec.model}' not in /v1/models (verify group/alias)"
                )
                return {
                    "ok": found,
                    "http_status": 200,
                    "model_listed": found,
                    "group_model_count": len(ids),
                    "sample_models": sorted(ids)[:8],
                    "note": note,
                    "status_suggestion": None,
                }
            return {
                "ok": False,
                "http_status": r.status_code,
                "note": f"/v1/models returned HTTP {r.status_code}: {r.text[:140]}",
            }
    except Exception as exc:
        return {"ok": False, "note": f"Network error: {str(exc)[:180]}"}

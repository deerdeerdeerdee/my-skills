"""Async direct video drivers (newapi_video & openai_video) with schema_profile dialect mapping and --wait polling."""

from __future__ import annotations

import mimetypes
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from media_forge_pkg.providers.base import (
    ChannelSpec,
    GenerationRequest,
    api_root_base,
    enrich_result,
    image_to_data_uri,
)
from media_forge_pkg.providers.errors import ProviderError

_HD_VIDEO_SIZE_MAP = {"16:9": "1920x1080", "9:16": "1080x1920", "1:1": "1080x1080"}
_META_KEYS = {"image_field", "image_is_list", "duration_field", "status_endpoint", "upload_mode", "aspect_field"}


def _merged_schema(spec: ChannelSpec) -> dict[str, Any]:
    merged = {k: v for k, v in spec.extra_params.items() if k in _META_KEYS}
    merged.update(spec.schema_profile)
    return merged


def extract_video_url(body: dict[str, Any]) -> str | None:
    for cand in (
        body.get("video_url"),
        body.get("url"),
        (body.get("content") or {}).get("video_url") if isinstance(body.get("content"), dict) else None,
        (body.get("data") or {}).get("video_url") if isinstance(body.get("data"), dict) else None,
        (body.get("data") or {}).get("url") if isinstance(body.get("data"), dict) else None,
        (body.get("data") or {}).get("output") if isinstance(body.get("data"), dict) else None,
    ):
        if isinstance(cand, str) and cand.startswith("http"):
            return cand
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


def _download_file(url: str, out_path: Path, headers: dict[str, str] | None = None) -> dict[str, Any]:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=180.0, follow_redirects=True) as dl:
        r = dl.get(url, headers=headers or {})
        r.raise_for_status()
        out_path.write_bytes(r.content)
    return {"status": "completed", "output_path": str(out_path), "size_bytes": out_path.stat().st_size}


def submit_newapi_video(spec: ChannelSpec, req: GenerationRequest) -> dict[str, Any]:
    if not spec.base_url:
        raise ProviderError(f"Channel '{spec.name}' missing base_url")
    if not spec.api_key and not req.dry_run:
        raise ProviderError(f"Channel '{spec.name}' missing secret ({spec.api_key_env})", http_status=401)
    ep = spec.video_endpoint if spec.video_endpoint.startswith("/") else f"/{spec.video_endpoint}"
    url = f"{api_root_base(spec.base_url)}{ep}"
    schema = _merged_schema(spec)

    payload: dict[str, Any] = {"model": spec.model, "prompt": req.prompt}
    for k, v in spec.extra_params.items():
        if k not in _META_KEYS:
            payload[k] = v

    dur_field = str(schema.get("duration_field") or "duration")
    if dur_field != "none":
        payload[dur_field] = req.seconds
    if req.size:
        aspect_field = str(schema.get("aspect_field") or ("aspect_ratio" if ":" in req.size else "size"))
        payload[aspect_field] = req.size
    if req.with_audio and spec.cap("supports_native_audio", False):
        payload.setdefault("generate_audio", True)
    if req.first_frame:
        img_field = str(schema.get("image_field") or "image")
        as_list = bool(schema.get("image_is_list")) or img_field in ("images", "image_urls", "reference_image_urls")
        uri = image_to_data_uri(req.first_frame)
        payload[img_field] = [uri] if as_list else uri

    if req.dry_run:
        safe = {k: (f"<data-uri:{req.first_frame.name}>" if k in ("image", "image_url", "first_image_url", "first_frame_image", "images", "image_urls", "reference_image_urls") and req.first_frame else v) for k, v in payload.items()}
        return enrich_result({"dry_run": True, "endpoint": url, "payload": safe}, spec, seconds=req.seconds)

    headers = {"Authorization": f"Bearer {spec.api_key}", "Content-Type": "application/json", "User-Agent": "openai-python/1.66.0", **spec.extra_headers}
    with httpx.Client(timeout=120.0, follow_redirects=True) as client:
        resp = client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise ProviderError(f"HTTP {resp.status_code} from {spec.name} ({url}): {resp.text[:280]}", http_status=resp.status_code)
        body = resp.json()

    video_url = extract_video_url(body)
    if video_url:
        return enrich_result(_download_file(video_url, req.out_path), spec, seconds=req.seconds)
    task_id = (
        body.get("id") or body.get("task_id")
        or ((body.get("data") or {}).get("id") if isinstance(body.get("data"), dict) else None)
        or ((body.get("data") or {}).get("task_id") if isinstance(body.get("data"), dict) else None)
    )
    if not task_id:
        raise ProviderError(f"No task id returned by {spec.name}: {str(body)[:240]}")
    return enrich_result({"status": "submitted", "remote_task_id": str(task_id), "output_path": str(req.out_path)}, spec, seconds=req.seconds)


def submit_openai_video(spec: ChannelSpec, req: GenerationRequest) -> dict[str, Any]:
    if not spec.base_url:
        raise ProviderError(f"Channel '{spec.name}' missing base_url")
    if not spec.api_key and not req.dry_run:
        raise ProviderError(f"Channel '{spec.name}' missing secret ({spec.api_key_env})", http_status=401)
    ep = spec.video_endpoint if spec.video_endpoint.startswith("/") else f"/{spec.video_endpoint}"
    url = f"{api_root_base(spec.base_url)}{ep}"
    schema = _merged_schema(spec)

    payload: dict[str, Any] = {"model": spec.model, "prompt": req.prompt, "seconds": str(req.seconds)}
    for k, v in spec.extra_params.items():
        if k not in _META_KEYS:
            payload[k] = v
    if req.size:
        payload["size"] = _HD_VIDEO_SIZE_MAP.get(req.size.strip(), req.size.strip())
    upload_mode = str(schema.get("upload_mode") or "multipart")
    if req.dry_run:
        return enrich_result({"dry_run": True, "endpoint": url, "upload_mode": upload_mode, "payload": payload}, spec, seconds=req.seconds)

    headers = {"Authorization": f"Bearer {spec.api_key}", "User-Agent": "openai-python/1.66.0", **spec.extra_headers}
    with httpx.Client(timeout=120.0, follow_redirects=True) as client:
        if req.first_frame and upload_mode == "multipart":
            mime = mimetypes.guess_type(str(req.first_frame))[0] or "image/png"
            field_name = str(schema.get("image_field") or "input_reference")
            files = {field_name: (req.first_frame.name, req.first_frame.read_bytes(), mime)}
            resp = client.post(url, headers=headers, data={k: str(v) for k, v in payload.items()}, files=files)
        else:
            body_json = dict(payload)
            if req.first_frame:
                img_field = str(schema.get("image_field") or "image")
                body_json[img_field] = image_to_data_uri(req.first_frame)
            resp = client.post(url, headers={**headers, "Content-Type": "application/json"}, json=body_json)
        if resp.status_code >= 400:
            raise ProviderError(f"HTTP {resp.status_code} from {spec.name} ({url}): {resp.text[:280]}", http_status=resp.status_code)
        body = resp.json()

    video_url = extract_video_url(body)
    if video_url:
        return enrich_result(_download_file(video_url, req.out_path), spec, seconds=req.seconds)
    task_id = body.get("id") or body.get("task_id") or ((body.get("data") or {}).get("id") if isinstance(body.get("data"), dict) else None)
    if not task_id:
        raise ProviderError(f"No task id returned by {spec.name}: {str(body)[:240]}")
    return enrich_result({"status": "submitted", "remote_task_id": str(task_id), "output_path": str(req.out_path)}, spec, seconds=req.seconds)


def poll_video_once(spec: ChannelSpec, remote_task_id: str, out_path: Path) -> dict[str, Any]:
    if not spec.api_key:
        raise ProviderError(f"Channel '{spec.name}' missing secret ({spec.api_key_env})", http_status=401)
    ep = spec.video_endpoint if spec.video_endpoint.startswith("/") else f"/{spec.video_endpoint}"
    root = api_root_base(spec.base_url)
    schema = _merged_schema(spec)
    status_tpl = str(schema.get("status_endpoint") or f"{ep}/{{id}}")
    url = f"{root}{status_tpl.format(id=remote_task_id)}"
    headers = {"Authorization": f"Bearer {spec.api_key}", "User-Agent": "openai-python/1.66.0", **spec.extra_headers}

    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        resp = client.get(url, headers=headers)
        if resp.status_code >= 400:
            raise ProviderError(f"HTTP {resp.status_code} polling {spec.name} ({url}): {resp.text[:240]}", http_status=resp.status_code)
        body = resp.json()

    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    status = str(body.get("status") or data.get("status") or data.get("task_status") or "unknown").lower()
    video_url = extract_video_url(body)
    if status in ("succeeded", "completed", "done", "success"):
        if video_url:
            return _download_file(video_url, out_path)
        if spec.protocol == "openai_video":
            return _download_file(f"{root}{ep}/{remote_task_id}/content", out_path, headers=headers)
    if status in ("failed", "error", "cancelled", "canceled"):
        return {"status": "failed", "raw": body}
    return {"status": status, "raw": body}


def wait_for_video(
    poll_fn: Callable[[], dict[str, Any]],
    *,
    timeout_sec: int = 300,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Poll an async video job with bounded backoff (5s -> 8s -> 12s) until completion or timeout."""
    intervals = (5.0, 6.0, 8.0, 10.0, 12.0)
    deadline = time.time() + max(5, timeout_sec)
    attempt = 0
    last: dict[str, Any] = {"status": "pending"}
    while time.time() < deadline:
        sleep_fn(intervals[min(attempt, len(intervals) - 1)])
        attempt += 1
        last = poll_fn()
        st = str(last.get("status") or "").lower()
        if st == "completed":
            return last
        if st == "failed":
            raise ProviderError(f"Async video task failed: {str(last.get('raw', ''))[:240]}")
    return {"status": "submitted", "timed_out": True, "last_poll": last}

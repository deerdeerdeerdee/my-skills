"""Generic declarative YAML HTTP template driver (zero-code onboarding for new sync/async media APIs)."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import httpx

from media_forge_pkg.providers.base import (
    ChannelSpec,
    GenerationRequest,
    enrich_result,
    extract_json_path,
    image_to_b64,
    image_to_data_uri,
    inspect_saved_image,
)
from media_forge_pkg.providers.errors import ProviderError


def _render_obj(obj: Any, ctx: dict[str, Any]) -> Any:
    if isinstance(obj, str):
        for k, v in ctx.items():
            tok = "{{" + k + "}}"
            if obj == tok:
                return v
            if tok in obj:
                obj = obj.replace(tok, "" if v is None else str(v))
        return obj
    if isinstance(obj, list):
        return [_render_obj(item, ctx) for item in obj]
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            rv = _render_obj(v, ctx)
            if rv is not None:
                out[k] = rv
        return out
    return obj


def _build_ctx(spec: ChannelSpec, req: GenerationRequest, *, task_id: str = "") -> dict[str, Any]:
    ref = req.first_frame or (req.ref_images[0] if req.ref_images else None)
    return {
        "model": spec.model,
        "prompt": req.prompt,
        "seconds": req.seconds,
        "size": req.size or "",
        "resolution": req.resolution or "",
        "task_id": task_id,
        "image_b64": image_to_b64(ref) if (ref and ref.exists() and not req.dry_run) else (f"<b64:{ref.name}>" if ref else None),
        "image_data_uri": image_to_data_uri(ref) if (ref and ref.exists() and not req.dry_run) else (f"<data-uri:{ref.name}>" if ref else None),
    }


def _headers(spec: ChannelSpec) -> dict[str, str]:
    h = {"Content-Type": "application/json", **spec.extra_headers}
    if spec.api_key and "Authorization" not in h:
        h["Authorization"] = f"Bearer {spec.api_key}"
    return h


def submit_http_template(spec: ChannelSpec, req: GenerationRequest) -> dict[str, Any]:
    tpl = spec.template or {}
    sub_tpl = tpl.get("submit") or {}
    if not sub_tpl.get("url"):
        raise ProviderError(f"Channel '{spec.name}' missing template.submit.url")
    if spec.api_key_env and not spec.api_key and not req.dry_run:
        raise ProviderError(f"Channel '{spec.name}' missing secret ({spec.api_key_env})", http_status=401)

    ctx = _build_ctx(spec, req)
    method = str(sub_tpl.get("method") or "POST").upper()
    url = str(_render_obj(sub_tpl["url"], ctx))
    body = _render_obj(sub_tpl.get("body") or {}, ctx)
    if req.dry_run:
        return enrich_result({"dry_run": True, "method": method, "endpoint": url, "payload": body}, spec, seconds=req.seconds)

    with httpx.Client(timeout=180.0, follow_redirects=True) as client:
        resp = client.request(method, url, headers=_headers(spec), json=body)
        if resp.status_code >= 400:
            raise ProviderError(f"HTTP {resp.status_code} from {spec.name} ({url}): {resp.text[:260]}", http_status=resp.status_code)
        data = resp.json()

    # Sync binary/URL/base64 extraction if configured
    b64_path = sub_tpl.get("b64_path")
    url_path = sub_tpl.get("output_url_path") or sub_tpl.get("video_url_path")
    if b64_path:
        b64_val = extract_json_path(data, str(b64_path))
        if isinstance(b64_val, str) and b64_val:
            req.out_path.parent.mkdir(parents=True, exist_ok=True)
            req.out_path.write_bytes(base64.b64decode(b64_val))
            info = inspect_saved_image(req.out_path) if req.kind == "image" else {"output_path": str(req.out_path), "size_bytes": req.out_path.stat().st_size}
            return enrich_result({"status": "completed", **info}, spec, seconds=req.seconds)
    if url_path:
        media_url = extract_json_path(data, str(url_path))
        if isinstance(media_url, str) and media_url.startswith("http"):
            req.out_path.parent.mkdir(parents=True, exist_ok=True)
            with httpx.Client(timeout=180.0, follow_redirects=True) as dl:
                r = dl.get(media_url)
                r.raise_for_status()
                req.out_path.write_bytes(r.content)
            info = inspect_saved_image(req.out_path) if req.kind == "image" else {"output_path": str(req.out_path), "size_bytes": req.out_path.stat().st_size}
            return enrich_result({"status": "completed", **info}, spec, seconds=req.seconds)

    task_id_path = str(sub_tpl.get("task_id_path") or "id")
    task_id = extract_json_path(data, task_id_path)
    if not task_id:
        raise ProviderError(f"Template submit did not find '{task_id_path}' in response from {spec.name}: {str(data)[:240]}")
    return enrich_result({"status": "submitted", "remote_task_id": str(task_id), "output_path": str(req.out_path)}, spec, seconds=req.seconds)


def poll_http_template(spec: ChannelSpec, remote_task_id: str, out_path: Path) -> dict[str, Any]:
    poll_tpl = (spec.template or {}).get("poll") or {}
    if not poll_tpl.get("url"):
        raise ProviderError(f"Channel '{spec.name}' missing template.poll.url")
    method = str(poll_tpl.get("method") or "GET").upper()
    url = str(_render_obj(poll_tpl["url"], {"task_id": remote_task_id, "model": spec.model}))

    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        resp = client.request(method, url, headers=_headers(spec))
        if resp.status_code >= 400:
            raise ProviderError(f"HTTP {resp.status_code} polling {spec.name} ({url}): {resp.text[:240]}", http_status=resp.status_code)
        data = resp.json()

    status_val = str(extract_json_path(data, str(poll_tpl.get("status_path") or "status")) or "unknown").lower()
    done_vals = {str(v).lower() for v in (poll_tpl.get("done_values") or ["succeeded", "completed", "done"])}
    fail_vals = {str(v).lower() for v in (poll_tpl.get("fail_values") or ["failed", "error", "cancelled"])}

    if status_val in done_vals:
        url_path = str(poll_tpl.get("video_url_path") or poll_tpl.get("output_url_path") or "url")
        media_url = extract_json_path(data, url_path)
        if not isinstance(media_url, str) or not media_url.startswith("http"):
            raise ProviderError(f"Template poll completed but '{url_path}' missing in {spec.name}: {str(data)[:240]}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with httpx.Client(timeout=180.0, follow_redirects=True) as dl:
            r = dl.get(media_url)
            r.raise_for_status()
            out_path.write_bytes(r.content)
        return {"status": "completed", "output_path": str(out_path), "size_bytes": out_path.stat().st_size}
    if status_val in fail_vals:
        return {"status": "failed", "raw": data}
    return {"status": status_val, "raw": data}

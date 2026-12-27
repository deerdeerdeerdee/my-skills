"""Direct OpenAI-compatible image generation & editing adapter (/v1/images/generations & /edits)."""

from __future__ import annotations

import base64
import mimetypes
from typing import Any

import httpx

from media_forge_pkg.providers.base import (
    ChannelSpec,
    GenerationRequest,
    api_v1_base,
    enrich_result,
    inspect_saved_image,
)
from media_forge_pkg.providers.errors import ProviderError


def run_openai_image(spec: ChannelSpec, req: GenerationRequest) -> dict[str, Any]:
    if not spec.base_url:
        raise ProviderError(f"Channel '{spec.name}' missing base_url")
    if not spec.api_key and not req.dry_run:
        raise ProviderError(f"Channel '{spec.name}' missing secret ({spec.api_key_env})", http_status=401)

    base = api_v1_base(spec.base_url)
    endpoint = f"{base}/images/edits" if req.ref_images else f"{base}/images/generations"
    payload: dict[str, Any] = {"model": spec.model, "prompt": req.prompt}
    for k, v in spec.extra_params.items():
        if k not in ("api_style",):
            payload[k] = v
    if req.size:
        payload["size"] = req.size
    if req.transparent:
        payload["background"] = "transparent"
        payload.setdefault("output_format", "png")

    if req.dry_run:
        return enrich_result({"dry_run": True, "endpoint": endpoint, "payload": payload}, spec)

    headers = {
        "Authorization": f"Bearer {spec.api_key}",
        "User-Agent": "openai-python/1.66.0",
        **spec.extra_headers,
    }
    req.out_path.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=180.0, follow_redirects=True) as client:
        if req.ref_images:
            field_name = str(spec.schema_profile.get("image_field") or ("image" if len(req.ref_images) == 1 else "image[]"))
            files = [
                (field_name, (p.name, p.read_bytes(), mimetypes.guess_type(str(p))[0] or "image/png"))
                for p in req.ref_images
            ]
            resp = client.post(endpoint, headers=headers, data={k: str(v) for k, v in payload.items()}, files=files)
        else:
            resp = client.post(endpoint, headers={**headers, "Content-Type": "application/json"}, json=payload)
        if resp.status_code >= 400:
            raise ProviderError(f"HTTP {resp.status_code} from {spec.name} ({endpoint}): {resp.text[:260]}", http_status=resp.status_code)
        body = resp.json()

    first = (body.get("data") or [{}])[0]
    if first.get("b64_json"):
        req.out_path.write_bytes(base64.b64decode(first["b64_json"]))
    elif first.get("url"):
        with httpx.Client(timeout=120.0, follow_redirects=True) as dl:
            r = dl.get(first["url"])
            r.raise_for_status()
            req.out_path.write_bytes(r.content)
    else:
        raise ProviderError(f"Unexpected image response from {spec.name}: {str(body)[:220]}")

    return enrich_result(inspect_saved_image(req.out_path), spec)

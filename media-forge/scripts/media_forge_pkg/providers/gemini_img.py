"""Direct Gemini native image adapter (/v1beta/models/{model}:generateContent & openai_chat wrapper)."""

from __future__ import annotations

import base64
import mimetypes
import re
from pathlib import Path
from typing import Any

import httpx

from media_forge_pkg.providers.base import (
    ChannelSpec,
    GenerationRequest,
    api_root_base,
    api_v1_base,
    enrich_result,
    image_to_data_uri,
    inspect_saved_image,
)
from media_forge_pkg.providers.errors import ProviderError


def _extract_image_from_text(text: str, out_path: Path) -> bool:
    m_b64 = re.search(r"data:image/[a-zA-Z0-9+.-]+;base64,([A-Za-z0-9+/=\s]+)", text)
    if m_b64:
        out_path.write_bytes(base64.b64decode(re.sub(r"\s+", "", m_b64.group(1))))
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


def _run_openai_chat_image(spec: ChannelSpec, req: GenerationRequest) -> dict[str, Any]:
    endpoint = f"{api_v1_base(spec.base_url)}/chat/completions"
    parts: list[Any] = [{"type": "text", "text": req.prompt}]
    for rp in req.ref_images:
        parts.append({"type": "image_url", "image_url": {"url": image_to_data_uri(rp)}})
    payload = {"model": spec.model, "messages": [{"role": "user", "content": parts if req.ref_images else req.prompt}], "stream": False}
    if req.dry_run:
        return enrich_result({"dry_run": True, "endpoint": endpoint, "api_style": "openai_chat", "model": spec.model}, spec)

    headers = {"Authorization": f"Bearer {spec.api_key}", "Content-Type": "application/json", "User-Agent": "openai-python/1.66.0", **spec.extra_headers}
    req.out_path.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=180.0, follow_redirects=True) as client:
        resp = client.post(endpoint, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise ProviderError(f"HTTP {resp.status_code} from {spec.name} ({endpoint}): {resp.text[:260]}", http_status=resp.status_code)
        body = resp.json()

    msg = ((body.get("choices") or [{}])[0].get("message") or {})
    saved = False
    for img_item in msg.get("images") or []:
        u = img_item.get("image_url", {}).get("url") if isinstance(img_item, dict) else str(img_item)
        if u and _extract_image_from_text(u, req.out_path):
            saved = True
            break
    if not saved:
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    if part.get("type") == "image_url" and _extract_image_from_text(str((part.get("image_url") or {}).get("url", "")), req.out_path):
                        saved = True
                        break
                    if part.get("text") and _extract_image_from_text(str(part["text"]), req.out_path):
                        saved = True
                        break
        elif isinstance(content, str):
            saved = _extract_image_from_text(content, req.out_path)
    if not saved:
        raise ProviderError(f"No image extracted from chat response ({spec.name}): {str(body)[:240]}")
    return enrich_result(inspect_saved_image(req.out_path), spec)


def run_gemini_image(spec: ChannelSpec, req: GenerationRequest) -> dict[str, Any]:
    if not spec.base_url:
        raise ProviderError(f"Channel '{spec.name}' missing base_url")
    if not spec.api_key and not req.dry_run:
        raise ProviderError(f"Channel '{spec.name}' missing secret ({spec.api_key_env})", http_status=401)
    if str(spec.extra_params.get("api_style") or spec.schema_profile.get("api_style") or "gemini_native") == "openai_chat":
        return _run_openai_chat_image(spec, req)

    endpoint = f"{api_root_base(spec.base_url)}/v1beta/models/{spec.model}:generateContent"
    parts: list[dict[str, Any]] = []
    for rp in req.ref_images:
        mime = mimetypes.guess_type(str(rp))[0] or "image/png"
        parts.append({"inlineData": {"mimeType": mime, "data": base64.b64encode(rp.read_bytes()).decode("ascii")}})
    parts.append({"text": req.prompt})

    gen_cfg: dict[str, Any] = {"responseModalities": ["TEXT", "IMAGE"]}
    img_cfg: dict[str, Any] = {}
    if req.size and ":" in req.size:
        img_cfg["aspectRatio"] = req.size
    elif spec.extra_params.get("aspectRatio"):
        img_cfg["aspectRatio"] = spec.extra_params["aspectRatio"]
    if req.resolution:
        img_cfg["imageSize"] = req.resolution.upper()
    elif spec.extra_params.get("imageSize"):
        img_cfg["imageSize"] = spec.extra_params["imageSize"]
    if img_cfg:
        gen_cfg["imageConfig"] = img_cfg

    payload = {"contents": [{"role": "user", "parts": parts}], "generationConfig": gen_cfg}
    if req.dry_run:
        return enrich_result({"dry_run": True, "endpoint": endpoint, "api_style": "gemini_native", "model": spec.model}, spec)

    headers = {
        "Authorization": f"Bearer {spec.api_key}",
        "x-goog-api-key": spec.api_key,
        "Content-Type": "application/json",
        "User-Agent": "google-genai/1.0",
        **spec.extra_headers,
    }
    req.out_path.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=180.0, follow_redirects=True) as client:
        resp = client.post(endpoint, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise ProviderError(f"HTTP {resp.status_code} from {spec.name} ({endpoint}): {resp.text[:260]}", http_status=resp.status_code)
        body = resp.json()

    saved = False
    for cand in body.get("candidates") or []:
        for part in (cand.get("content") or {}).get("parts") or []:
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict) and inline.get("data"):
                req.out_path.write_bytes(base64.b64decode(inline["data"]))
                saved = True
                break
            if part.get("text") and _extract_image_from_text(str(part["text"]), req.out_path):
                saved = True
                break
        if saved:
            break
    if not saved:
        raise ProviderError(f"No inline image found in Gemini response ({spec.name}): {str(body)[:240]}")
    return enrich_result(inspect_saved_image(req.out_path), spec)

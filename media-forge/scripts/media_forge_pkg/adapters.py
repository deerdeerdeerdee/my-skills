"""Quota waterfall execution engine and protocol adapters (Magpie CLI, OpenAI Images, NewAPI Video)."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable

import httpx
from PIL import Image

from media_forge_pkg.config import CooldownStore, ForgeConfig, ProviderSpec


def _windows_creationflags() -> int:
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


def _classify_error(msg: str) -> str:
    low = msg.lower()
    if any(k in low for k in ("402", "insufficient", "balance", "quota", "payment required", "欠费")):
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
    # Magpie sometimes saves with provider's native extension (.jpg instead of .png)
    stem = requested.stem
    for ext in (".jpg", ".jpeg", ".png", ".webp", ".mp4", ".webm"):
        cand = requested.with_name(stem + ext)
        if cand.exists() and cand.stat().st_size > 0:
            return cand
    return None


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
        return {
            "dry_run": True,
            "provider": spec.name,
            "tier": spec.tier,
            "protocol": spec.protocol,
            "model": spec.model,
            "est_cost_usd": spec.estimated_cost(),
            "cmd": cmd,
        }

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
    info = _inspect_saved_image(actual)
    info.update(
        {
            "provider": spec.name,
            "tier": spec.tier,
            "protocol": spec.protocol,
            "model": spec.model,
            "est_cost_usd": spec.estimated_cost(),
        }
    )
    return info


def _run_openai_image(
    spec: ProviderSpec,
    *,
    prompt: str,
    out_path: Path,
    ref_images: list[Path],
    size: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not spec.base_url:
        raise RuntimeError(f"Provider '{spec.name}' missing base_url")
    if not spec.api_key:
        raise RuntimeError(f"Provider '{spec.name}' missing secret ({spec.api_key_env})")
    base = spec.base_url if spec.base_url.endswith("/v1") else f"{spec.base_url}/v1"
    endpoint = f"{base}/images/edits" if ref_images else f"{base}/images/generations"
    payload: dict[str, Any] = {"model": spec.model, "prompt": prompt}
    if size:
        payload["size"] = size

    if dry_run:
        return {
            "dry_run": True,
            "provider": spec.name,
            "tier": spec.tier,
            "protocol": spec.protocol,
            "endpoint": endpoint,
            "model": spec.model,
            "est_cost_usd": spec.estimated_cost(),
        }

    headers = {
        "Authorization": f"Bearer {spec.api_key}",
        "User-Agent": "openai-python/1.66.0",
        **spec.extra_headers,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=150.0, follow_redirects=True) as client:
        if ref_images:
            files = [("image", (p.name, p.read_bytes(), mimetypes.guess_type(str(p))[0] or "image/png")) for p in ref_images]
            resp = client.post(endpoint, headers=headers, data=payload, files=files)
        else:
            resp = client.post(endpoint, headers={**headers, "Content-Type": "application/json"}, json=payload)
        resp.raise_for_status()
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

    info = _inspect_saved_image(out_path)
    info.update(
        {
            "provider": spec.name,
            "tier": spec.tier,
            "protocol": spec.protocol,
            "model": spec.model,
            "est_cost_usd": spec.estimated_cost(),
        }
    )
    return info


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
        return {
            "dry_run": True,
            "provider": spec.name,
            "tier": spec.tier,
            "protocol": spec.protocol,
            "model": spec.model,
            "est_cost_usd": spec.estimated_cost(seconds=seconds),
            "cmd": cmd,
        }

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
            return {
                "status": "completed",
                "output_path": str(actual),
                "size_bytes": actual.stat().st_size,
                "provider": spec.name,
                "tier": spec.tier,
                "protocol": spec.protocol,
                "model": spec.model,
                "est_cost_usd": spec.estimated_cost(seconds=seconds),
                "note": "Completed right at subprocess timeout boundary; file verified on disk.",
            }
        raise RuntimeError(f"magpie_video timed out after {cfg.video_timeout_sec}s: {exc}") from exc

    actual = _find_actual_output(out_path)
    combined = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    if actual is not None:
        return {
            "status": "completed",
            "output_path": str(actual),
            "size_bytes": actual.stat().st_size,
            "provider": spec.name,
            "tier": spec.tier,
            "protocol": spec.protocol,
            "model": spec.model,
            "est_cost_usd": spec.estimated_cost(seconds=seconds),
        }
    # Check if Magpie returned an async generation_result ID
    m = re.search(r"\b((?:vid|img|gen)_[a-zA-Z0-9_-]{6,})\b", combined)
    if res.returncode == 0 and m:
        return {
            "status": "submitted",
            "remote_task_id": m.group(1),
            "output_path": str(out_path),
            "provider": spec.name,
            "tier": spec.tier,
            "protocol": spec.protocol,
            "model": spec.model,
            "est_cost_usd": spec.estimated_cost(seconds=seconds),
        }
    raise RuntimeError(f"magpie_video failed ({spec.model}): {combined[:300]}")


def _run_newapi_video_submit(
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
    if not spec.api_key:
        raise RuntimeError(f"Provider '{spec.name}' missing secret ({spec.api_key_env})")
    ep = spec.video_endpoint if spec.video_endpoint.startswith("/") else f"/{spec.video_endpoint}"
    url = f"{spec.base_url}{ep}"
    payload: dict[str, Any] = {
        "model": spec.model,
        "prompt": prompt,
        "duration": seconds,
        **spec.extra_params,
    }
    if size:
        payload["size"] = size
    if first_frame:
        payload["image"] = _image_to_data_uri(first_frame)

    if dry_run:
        safe_payload = {**payload}
        if "image" in safe_payload:
            safe_payload["image"] = f"<data-uri:{first_frame.name if first_frame else 'img'}>"
        return {
            "dry_run": True,
            "provider": spec.name,
            "tier": spec.tier,
            "protocol": spec.protocol,
            "endpoint": url,
            "model": spec.model,
            "est_cost_usd": spec.estimated_cost(seconds=seconds),
            "payload": safe_payload,
        }

    headers = {
        "Authorization": f"Bearer {spec.api_key}",
        "Content-Type": "application/json",
        "User-Agent": "openai-python/1.66.0",
        **spec.extra_headers,
    }
    with httpx.Client(timeout=90.0, follow_redirects=True) as client:
        resp = client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        body = resp.json()

    task_id = body.get("id") or body.get("task_id") or (body.get("data") or {}).get("id")
    video_url = body.get("video_url") or (body.get("data") or {}).get("url")
    if video_url:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with httpx.Client(timeout=180.0, follow_redirects=True) as dl:
            r = dl.get(video_url)
            r.raise_for_status()
            out_path.write_bytes(r.content)
        return {
            "status": "completed",
            "output_path": str(out_path),
            "size_bytes": out_path.stat().st_size,
            "provider": spec.name,
            "tier": spec.tier,
            "protocol": spec.protocol,
            "model": spec.model,
            "est_cost_usd": spec.estimated_cost(seconds=seconds),
        }
    if not task_id:
        raise RuntimeError(f"No task id returned by {spec.name}: {str(body)[:240]}")
    return {
        "status": "submitted",
        "remote_task_id": str(task_id),
        "output_path": str(out_path),
        "provider": spec.name,
        "tier": spec.tier,
        "protocol": spec.protocol,
        "model": spec.model,
        "est_cost_usd": spec.estimated_cost(seconds=seconds),
    }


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

    if spec.protocol == "newapi_video":
        if not spec.api_key:
            raise RuntimeError(f"Provider '{spec.name}' missing secret ({spec.api_key_env})")
        ep = spec.video_endpoint if spec.video_endpoint.startswith("/") else f"/{spec.video_endpoint}"
        url = f"{spec.base_url}{ep}/{remote_task_id}"
        headers = {"Authorization": f"Bearer {spec.api_key}", "User-Agent": "openai-python/1.66.0"}
        with httpx.Client(timeout=60.0, follow_redirects=True) as client:
            resp = client.get(url, headers=headers)
            resp.raise_for_status()
            body = resp.json()
        status = str(body.get("status") or (body.get("data") or {}).get("status") or "unknown").lower()
        video_url = body.get("video_url") or (body.get("data") or {}).get("url") or body.get("url")
        if video_url and status in ("succeeded", "completed", "done", "success"):
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with httpx.Client(timeout=180.0, follow_redirects=True) as dl:
                r = dl.get(video_url)
                r.raise_for_status()
                out_path.write_bytes(r.content)
            return {"status": "completed", "output_path": str(out_path), "size_bytes": out_path.stat().st_size}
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
    dry_run: bool = False,
    runner_fn: Callable[[ProviderSpec], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    refs = ref_images or []
    cooldowns = CooldownStore(cfg.home_dir)
    chain = cfg.slot_chain(slot_or_provider)
    cd_mins = cfg.raw.get("cooldown_minutes") or {}
    attempts: list[dict[str, Any]] = []

    for spec in chain:
        if not spec.enabled:
            attempts.append({"provider": spec.name, "skipped": "disabled"})
            continue
        if not dry_run:
            cd = cooldowns.is_cooling(spec.name)
            if cd:
                attempts.append({"provider": spec.name, "skipped": f"cooldown:{cd.get('reason','')[:80]}"})
                continue
        if spec.protocol == "openai_images" and not spec.api_key and not dry_run:
            attempts.append({"provider": spec.name, "skipped": f"missing_secret:{spec.api_key_env}"})
            continue

        try:
            if runner_fn is not None:
                res = runner_fn(spec)
            elif spec.protocol == "magpie_image":
                res = _run_magpie_image(
                    cfg, spec, prompt=prompt, out_path=out_path, ref_images=refs,
                    resolution=resolution, size=size, dry_run=dry_run,
                )
            elif spec.protocol == "openai_images":
                res = _run_openai_image(
                    spec, prompt=prompt, out_path=out_path, ref_images=refs, size=size, dry_run=dry_run,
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
            attempts.append({"provider": spec.name, "error": err_msg[:220], "cooldown_min": mins})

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
    dry_run: bool = False,
    runner_fn: Callable[[ProviderSpec], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    cooldowns = CooldownStore(cfg.home_dir)
    chain = cfg.slot_chain(slot_or_provider)
    cd_mins = cfg.raw.get("cooldown_minutes") or {}
    attempts: list[dict[str, Any]] = []

    for spec in chain:
        if not spec.enabled:
            attempts.append({"provider": spec.name, "skipped": "disabled"})
            continue
        if not dry_run:
            cd = cooldowns.is_cooling(spec.name)
            if cd:
                attempts.append({"provider": spec.name, "skipped": f"cooldown:{cd.get('reason','')[:80]}"})
                continue
        if spec.protocol == "newapi_video" and not spec.api_key and not dry_run:
            attempts.append({"provider": spec.name, "skipped": f"missing_secret:{spec.api_key_env}"})
            continue

        try:
            if runner_fn is not None:
                res = runner_fn(spec)
            elif spec.protocol == "magpie_video":
                res = _run_magpie_video(
                    cfg, spec, prompt=prompt, out_path=out_path, first_frame=first_frame,
                    seconds=seconds, size=size, dry_run=dry_run,
                )
            elif spec.protocol == "newapi_video":
                res = _run_newapi_video_submit(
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
            attempts.append({"provider": spec.name, "error": err_msg[:220], "cooldown_min": mins})

    raise RuntimeError(f"All video waterfall providers failed for '{slot_or_provider}': {json.dumps(attempts, ensure_ascii=False)}")

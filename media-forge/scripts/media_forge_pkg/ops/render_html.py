"""Generic headless Edge/Chrome HTML -> PNG renderer (opaque or transparent; zero hardcoded business CSS)."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from media_forge_pkg.providers.base import windows_creationflags

RENDER_SIZES: dict[str, tuple[int, int]] = {
    "16:9": (1600, 900),
    "9:16": (1080, 1920),
    "3:4": (1080, 1440),
    "1:1": (1200, 1200),
    "og": (1200, 630),
}


def find_headless_browser() -> str | None:
    candidates = [
        shutil.which("msedge"),
        shutil.which("chrome"),
        shutil.which("chromium"),
        shutil.which("google-chrome"),
    ]
    if os.name == "nt":
        candidates.extend([
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        ])
    for c in candidates:
        if c and Path(c).exists():
            return str(c)
    return None


def parse_render_size(size_or_ratio: str) -> tuple[int, int]:
    key = size_or_ratio.strip().lower()
    if key in RENDER_SIZES:
        return RENDER_SIZES[key]
    if "x" in key:
        w_s, h_s = key.split("x", 1)
        return (int(w_s), int(h_s))
    raise ValueError(f"Unknown render size '{size_or_ratio}'. Use {sorted(RENDER_SIZES)} or WxH (e.g. 1920x1080).")


def render_html_to_png(
    *,
    html_source: Path | str,
    out_path: Path,
    size: str = "16:9",
    transparent: bool = False,
    browser_bin: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Render any HTML file or HTML snippet into a crisp PNG using throwaway headless browser profile."""
    width, height = parse_render_size(size)
    browser = find_headless_browser() if browser_bin is None else browser_bin
    if not browser and not dry_run:
        raise RuntimeError("Headless Edge/Chrome not found on PATH.")

    is_file = isinstance(html_source, Path)
    if is_file and not html_source.exists():
        raise FileNotFoundError(f"HTML file not found: {html_source}")

    if dry_run:
        return {
            "dry_run": True, "browser": browser, "width": width, "height": height,
            "transparent": transparent, "out_path": str(out_path),
        }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mf_html_") as td:
        td_path = Path(td)
        profile_dir = td_path / "profile"
        if is_file:
            target_uri = html_source.resolve().as_uri()
        else:
            hf = td_path / "render.html"
            hf.write_text(str(html_source), encoding="utf-8")
            target_uri = hf.as_uri()

        cmd = [
            str(browser), "--headless=new", "--disable-gpu", "--no-first-run",
            "--hide-scrollbars", "--force-device-scale-factor=1",
            f"--user-data-dir={profile_dir}",
            f"--window-size={width},{height}",
        ]
        if transparent:
            cmd.append("--default-background-color=00000000")
        cmd.extend([f"--screenshot={out_path}", target_uri])
        res = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, stdin=subprocess.DEVNULL, creationflags=windows_creationflags(),
        )
        if res.returncode != 0 or not out_path.exists():
            raise RuntimeError(f"Headless HTML render failed: {res.stderr[-300:]}")

    return {
        "output_path": str(out_path),
        "width": width,
        "height": height,
        "transparent": transparent,
        "size_bytes": out_path.stat().st_size,
    }

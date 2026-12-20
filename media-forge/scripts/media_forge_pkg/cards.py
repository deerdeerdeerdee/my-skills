"""Deterministic zero-garble HTML/CSS card & slate renderer via headless Chromium/Edge."""

from __future__ import annotations

import base64
import html
import mimetypes
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

CARD_SIZES: dict[str, tuple[int, int]] = {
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
        candidates.extend(
            [
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            ]
        )
    for c in candidates:
        if c and Path(c).exists():
            return str(c)
    return None


def _img_to_data_uri(path: Path | None) -> str:
    if path is None or not path.exists():
        return ""
    mime, _ = mimetypes.guess_type(str(path))
    mime = mime or "image/png"
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def render_card_html(
    *,
    template: str,
    width: int,
    height: int,
    title: str,
    subtitle: str = "",
    brand: str = "",
    footer: str = "",
    specs: list[tuple[str, str]] | None = None,
    image_path: Path | None = None,
    theme: str = "light",
) -> str:
    is_dark = theme == "dark"
    bg = "#0f1419" if is_dark else "#f8f7f4"
    panel = "#171e26" if is_dark else "#ffffff"
    ink = "#f2f5f8" if is_dark else "#14181f"
    muted = "#9aa7b5" if is_dark else "#5b6472"
    border = "#283340" if is_dark else "#e5e2dc"
    accent = "#1d6f5c" if not is_dark else "#34d399"
    img_uri = _img_to_data_uri(image_path)
    is_portrait = height > width

    specs_html = ""
    if specs:
        rows = []
        for k, v in specs:
            rows.append(
                f'<div class="spec-row"><span class="spec-k">{html.escape(k)}</span>'
                f'<span class="spec-v">{html.escape(v)}</span></div>'
            )
        specs_html = f'<div class="spec-grid">{"".join(rows)}</div>'

    if template == "brand-endcard":
        body_inner = f"""
        <div class="endcard">
          <div class="brand-mark">{html.escape(brand or title)}</div>
          <h1 class="end-title">{html.escape(title)}</h1>
          {f'<p class="end-sub">{html.escape(subtitle)}</p>' if subtitle else ''}
          {specs_html}
          {f'<div class="end-footer">{html.escape(footer)}</div>' if footer else ''}
        </div>
        """
    elif template == "feature-card":
        img_block = f'<div class="media-pane"><img src="{img_uri}" alt="" /></div>' if img_uri else ""
        body_inner = f"""
        <div class="layout {'portrait' if is_portrait else 'landscape'}">
          <div class="copy-pane">
            {f'<div class="brand-bar">{html.escape(brand)}</div>' if brand else ''}
            <h1>{html.escape(title)}</h1>
            {f'<p class="sub">{html.escape(subtitle)}</p>' if subtitle else ''}
            {specs_html}
            {f'<div class="foot">{html.escape(footer)}</div>' if footer else ''}
          </div>
          {img_block}
        </div>
        """
    else:  # spec-card (default)
        img_block = f'<div class="media-pane"><img src="{img_uri}" alt="" /></div>' if img_uri else ""
        body_inner = f"""
        <div class="layout {'portrait' if is_portrait else 'landscape'}">
          {img_block}
          <div class="copy-pane">
            {f'<div class="brand-bar">{html.escape(brand)}</div>' if brand else ''}
            <h1>{html.escape(title)}</h1>
            {f'<p class="sub">{html.escape(subtitle)}</p>' if subtitle else ''}
            {specs_html}
            {f'<div class="foot">{html.escape(footer)}</div>' if footer else ''}
          </div>
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: {width}px; height: {height}px; overflow: hidden;
    background: {bg}; color: {ink};
    font-family: "Segoe UI", "Inter", -apple-system, BlinkMacSystemFont, "Helvetica Neue", Arial, sans-serif;
    -webkit-font-smoothing: antialiased;
  }}
  .layout {{
    width: 100%; height: 100%; display: flex; padding: {int(min(width, height)*0.065)}px; gap: {int(min(width, height)*0.055)}px;
    align-items: stretch;
  }}
  .layout.portrait {{ flex-direction: column; }}
  .layout.landscape {{ flex-direction: row; }}
  .media-pane {{
    flex: 1.05; background: {panel}; border: 1px solid {border}; border-radius: 20px;
    display: flex; align-items: center; justify-content: center; overflow: hidden; padding: 24px;
  }}
  .media-pane img {{ max-width: 100%; max-height: 100%; object-fit: contain; border-radius: 10px; }}
  .copy-pane {{
    flex: 1.15; display: flex; flex-direction: column; justify-content: center; gap: 22px;
  }}
  .brand-bar {{
    font-size: {max(18, int(min(width, height)*0.024))}px; font-weight: 700; letter-spacing: 0.08em;
    text-transform: uppercase; color: {accent};
  }}
  h1 {{
    font-size: {max(34, int(min(width, height)*0.054))}px; line-height: 1.14; font-weight: 700; letter-spacing: -0.02em;
  }}
  .sub {{
    font-size: {max(20, int(min(width, height)*0.025))}px; line-height: 1.45; color: {muted};
  }}
  .spec-grid {{
    display: flex; flex-direction: column; border-top: 1px solid {border}; margin-top: 6px;
  }}
  .spec-row {{
    display: flex; justify-content: space-between; align-items: baseline; gap: 20px;
    padding: 15px 0; border-bottom: 1px solid {border};
    font-size: {max(19, int(min(width, height)*0.024))}px;
  }}
  .spec-k {{ color: {muted}; font-weight: 500; }}
  .spec-v {{ color: {ink}; font-weight: 650; text-align: right; }}
  .foot {{
    margin-top: auto; padding-top: 12px; font-size: {max(17, int(min(width, height)*0.021))}px; color: {muted};
  }}
  .endcard {{
    width: 100%; height: 100%; display: flex; flex-direction: column; align-items: center; justify-content: center;
    text-align: center; padding: 10%; gap: 26px;
  }}
  .brand-mark {{
    font-size: {max(22, int(min(width, height)*0.028))}px; font-weight: 700; letter-spacing: 0.14em;
    text-transform: uppercase; color: {accent};
  }}
  .end-title {{ font-size: {max(44, int(min(width, height)*0.068))}px; max-width: 85%; }}
  .end-sub {{ font-size: {max(22, int(min(width, height)*0.028))}px; color: {muted}; max-width: 75%; line-height: 1.45; }}
  .endcard .spec-grid {{ width: 68%; max-width: 820px; text-align: left; }}
  .end-footer {{
    margin-top: 18px; padding: 14px 28px; border-radius: 999px; border: 1px solid {border};
    background: {panel}; font-size: {max(20, int(min(width, height)*0.025))}px; font-weight: 600; color: {ink};
  }}
</style>
</head>
<body>{body_inner}</body>
</html>"""


def _pillow_fallback_card(out_path: Path, width: int, height: int, title: str, subtitle: str, specs: list[tuple[str, str]]) -> None:
    im = Image.new("RGB", (width, height), (248, 247, 244))
    draw = ImageDraw.Draw(im)
    y = 80
    draw.text((80, y), title, fill=(20, 24, 31))
    y += 50
    if subtitle:
        draw.text((80, y), subtitle, fill=(91, 100, 114))
        y += 40
    for k, v in specs:
        draw.text((80, y), f"{k}: {v}", fill=(20, 24, 31))
        y += 32
    out_path.parent.mkdir(parents=True, exist_ok=True)
    im.save(out_path, format="PNG")


def render_card(
    *,
    out_path: Path,
    template: str = "spec-card",
    ratio: str = "16:9",
    title: str,
    subtitle: str = "",
    brand: str = "",
    footer: str = "",
    specs: list[tuple[str, str]] | None = None,
    image_path: Path | None = None,
    theme: str = "light",
    browser_bin: str | None = None,
) -> dict[str, Any]:
    if ratio not in CARD_SIZES:
        raise ValueError(f"Unknown card ratio '{ratio}'. Choices: {sorted(CARD_SIZES)}")
    width, height = CARD_SIZES[ratio]
    specs_list = specs or []
    html_str = render_card_html(
        template=template,
        width=width,
        height=height,
        title=title,
        subtitle=subtitle,
        brand=brand,
        footer=footer,
        specs=specs_list,
        image_path=image_path,
        theme=theme,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    browser = find_headless_browser() if browser_bin is None else (browser_bin or None)
    engine = "headless_browser"
    if browser:
        with tempfile.TemporaryDirectory(prefix="mf_card_") as td:
            td_path = Path(td)
            html_file = td_path / "card.html"
            profile_dir = td_path / "profile"
            html_file.write_text(html_str, encoding="utf-8")
            cmd = [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--hide-scrollbars",
                "--force-device-scale-factor=1",
                f"--user-data-dir={profile_dir}",
                f"--window-size={width},{height}",
                f"--screenshot={out_path}",
                html_file.as_uri(),
            ]
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            subprocess.run(cmd, capture_output=True, check=True, timeout=30, stdin=subprocess.DEVNULL, creationflags=flags)
    else:
        engine = "pillow_fallback"
        _pillow_fallback_card(out_path, width, height, title, subtitle, specs_list)

    return {
        "output_path": str(out_path),
        "engine": engine,
        "template": template,
        "ratio": ratio,
        "width": width,
        "height": height,
        "size_bytes": out_path.stat().st_size,
    }

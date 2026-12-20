# media-forge (`mf`)

Portable cross-agent AI image & video production CLI and universal Agent Skill (`Antigravity`, `Claude Code/Desktop`, `Codex`, `DeepSeek Harness`).

## Features

- **4-Tier Quota Waterfall**: Drains host-native subscription quotas (`mf register`) -> Magpie multi-account free pools (`ai-studio`, `workbuddy-ai`) -> low-rate paid GPT-Image relays -> specialist async video relays (`NewAPI /v1/videos/generations`), with automatic failure cooldowns.
- **Two-Layer Media QA**: Layer 1 0-token deterministic checks (resolution, size limit, white-background corners, blank-frame detection, `ffprobe`) + Layer 2 `[REF | GEN + 2x crop]` diff sheets and 6-frame video contact sheets.
- **Deterministic Post-Production**: `<= 1.5 MB` iterative WebP compression, multi-ratio crops (`ig-3x4`, `hero-16x9`, `square-1x1`, `og-card`), optional `rembg` white-background cutout, and tail-frame extraction.
- **Pluggable Domain Packs**: Project-agnostic core with dedicated SOPs for `foreign-trade` (B2B sourcing `6+3` kits, provenance & owner-led `risk_notes`) and `software-dev`.

## Quick Start

```bash
uv tool install --reinstall --no-cache ./media-forge
mf init
mf doctor
```

Run unit tests:

```bash
uv run --with pillow --with pyyaml --with httpx python -m unittest media-forge/scripts/test_media_forge.py
```

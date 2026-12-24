# CAD Forge (`cad-forge` / `cadf`)

Cross-agent lightweight 2D/3D parametric CAD verification, headless Three.js PBR studio rendering, and dual-audience delivery CLI + Skill for **Antigravity**, **Claude Code**, **Codex**, **DeepSeek Harness**, and headless schedulers.

## Install

```bash
uv tool install --reinstall --no-cache "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=cad-forge"
cad-forge init --install-kernel
cad-forge doctor --json
```

## Capabilities

- **Zero IDE lock-in**: Any agent or headless task verifies `.STEP` B-Rep integrity (`cad-forge check-step`) and inspects 3D `.GLB` models via headless 4-angle PBR `qa-sheet.png` (`cad-forge render-glb`).
- **Dual-Audience Split**: Separate zero-client-identity Factory packs (`.STEP` + `.DXF` + A4 engineering blueprint PDF) from Buyer visual packs (PDF baseline + 360° interactive PBR HTML + AI photoreal concept showcase).
- **Strict-CSP Static Web Previews**: `cad-forge export-web-vendor` exports 5 flat self-hosted Three.js ESM files for private `noindex, nofollow` `/preview/<token>/` web previews with zero external CDNs.

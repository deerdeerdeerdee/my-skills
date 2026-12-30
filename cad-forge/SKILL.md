---
name: cad-forge
description: >-
  Cross-agent ultra-lightweight 2D/3D parametric CAD, B-Rep verification,
  headless Three.js PBR rendering, and dual-audience delivery CLI (`cad-forge` /
  `cadf`) built on Build123d/OpenCASCADE, ezdxf, trimesh, and headless Chromium.
  Works identically across Antigravity, Claude Code, Codex, DeepSeek Harness,
  and headless cron jobs without requiring any IDE-specific CAD plugin or
  commercial desktop CAD license. Use whenever modeling custom hardware/parts,
  verifying `.STEP` geometry, generating zero-client-ID factory blueprints
  (`.STEP`/`.DXF`/A4 PDF), or creating buyer-facing 3D PBR interactive web
  previews (`noindex` self-hosted HTML) and 2D/3D review PDFs paired with AI
  photoreal concept visuals (`media-forge`). Do NOT use when operating a
  licensed commercial desktop CAD GUI suite (SolidWorks, NX, Creo, CATIA,
  Fusion — route via `agent-hands` to `cua-driver`) or for pure 2D image/video
  generation and editing with no CAD geometry (use `media-forge`).
---

# CAD Forge (`cad-forge` / `cadf`) — Cross-Agent Dual-Audience 2D/3D Studio

> Detailed Factory vs. Buyer delivery SOP, static Cloudflare/web `noindex` CSP recipe, and `media-forge` AI pairing: [references/dual-audience-playbook.md](references/dual-audience-playbook.md).

## 1. Architecture & Zero-Lock Portability

- **Universal across all agents & headless jobs**: Pure Python kernel (`build123d` + `cadquery-ocp` + `ezdxf` + `trimesh`) managed in its own machine-local runtime (`~/.cad-forge/venv` or auto-discovered CAD venv), wrapped by a zero-dependency global CLI (`cad-forge` / `cadf`).
- **No IDE side-panel lock-in**: Antigravity users can optionally preview `.step`/`.glb` live in its Side Panel, while **Claude Code, Codex, DeepSeek Harness, and headless schedulers** inspect the exact same geometry visually by reading the auto-rendered multi-angle `qa-sheet.png` and A4 PDFs via their image/file reader.
- **Bootstrap on any new machine**:
  ```bash
  uv tool install --reinstall --no-cache <path-or-git-url>#subdirectory=cad-forge
  cad-forge doctor --json
  cad-forge init          # bootstraps ~/.cad-forge/venv + Three.js vendor cache if missing
  ```

## 2. Hard Rule: Dual-Audience Output Split

Never send the same raw CAD file to both a Chinese factory and an overseas buyer. Always generate two strictly separated packs:

| Audience | Goal | Required Deliverables | Hard Guardrails |
| --- | --- | --- | --- |
| **Factory Engineering Pack** | Accurate quoting, wire-EDM/CNC machining, heat-treat & QC execution | Watertight `.STEP` + 2D `.DXF` contour/holes + dimensioned A4 Landscape Engineering Blueprint `.PDF` (material, HRC, tolerances, process order, mass) | **Zero buyer identity** (no buyer name, store URL, email, or real brand logo); run `cad-forge check-step` before release |
| **Buyer Visual Review Pack** | Win trust, align custom specs visually, unblock stalled RFQs | **Baseline (always)**: 1–2 page localized A4 `.PDF` (spec confirmation checklist + CAD renders + optional AI photoreal concept visuals). **Showstopper (browser)**: 360° interactive PBR `.GLB` + self-contained HTML or static `'self'`-CSP `noindex` web preview (`/preview/<token>/`) | Clearly label concept CAD & AI visuals as pre-sample visual references (never fabricate real-sample photos); verify zero clipped text or missing glyphs via `read_file` |

## 3. Standard Cross-Agent Workflow

1. **Check runtime readiness**:
   ```bash
   cad-forge doctor --json
   ```
2. **Author parametric 3D model in Python (`Build123d` / `ezdxf` / `trimesh`)**:
   - Store all key dimensions in a versioned JSON spec (pitch, length, thickness, angles, tolerances, surface-split boundaries).
   - Export watertight single-solid `.STEP` (factory) and multi-material PBR `.GLB` (buyer: realistic base finish, polished zones, laser markings, and 1:1 usage context such as punched test material).
3. **Verify B-Rep geometry deterministically (0-Token)**:
   ```bash
   cad-forge check-step path/to/part-factory.step --json
   ```
   Confirm `passed: true`, `valid_solids >= 1`, `open_shells == 0`, exact bounding box (`dimensions_mm`), and calculated steel/alloy mass (`volume_mm3 * density`).
4. **Render headless studio PNGs, interactive 3D HTML & static web bundle**:
   ```bash
   cad-forge render-glb path/to/part-buyer.glb --out-dir path/to/review --title "Custom Part 3D Preview" --web-out-dir path/to/web-staging
   ```
   - Generates 4 studio angle PNGs (`hero`, `front`, `detail`, `top`), `qa-sheet.png` (2×2 visual check for any multimodal agent), offline standalone `preview.html`, and an optional static web bundle (`--web-out-dir`) using `/preview/_vendor/three/` strictly under `'self'` CSP with `<meta name="robots" content="noindex, nofollow, noarchive"/>`.
5. **Pair with AI Photoreal Concept Visuals (Optional High-Impact Upgrade)**:
   - For high-value custom B2B buyers, combine exact CAD geometry + buyer reference photos + `media-forge` (or host-native subscription image quota) to produce 1–2 photorealistic workshop finish visualizations, clearly labeled as concept visualizations alongside a **Spec Absorption & Confirmation Checklist** proving every buyer requirement was captured.
6. **Mandatory Visual Inspection Gate**:
   - Never deliver or claim a model/PDF/HTML is ready without opening `qa-sheet.png` and every generated `.PDF` page with your file/image viewer to confirm:
     - WebGL canvas actually rendered (never blank/dark frame),
     - Framing fits full part without cropping key details or markings,
     - Material contrast clearly separates finishes (e.g., matte black oxide vs. mirror silver),
     - Zero overlapping SVG/PDF dimensions and zero buyer identity leakage on factory blueprints.

## 4. Quick CLI Reference

```bash
cad-forge doctor --json                                        # Probe CAD venv, headless browser, Three.js cache
cad-forge init [--cad-python <path>] [--install-kernel]        # Configure ~/.cad-forge/config.json & optional kernel venv
cad-forge check-step <file.step> [--density 7.85] --json       # OpenCASCADE B-Rep validity, volume, bbox, mass
cad-forge render-glb <file.glb> --out-dir <dir> [--title ...] [--web-out-dir <dir>] [--vendor-url /preview/_vendor/three]
cad-forge export-web-vendor --out-dir <public/preview/_vendor/three>   # Copy self-hosted Three.js ESM files for static hosting
```

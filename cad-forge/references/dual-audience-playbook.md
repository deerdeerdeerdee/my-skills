# Dual-Audience CAD Delivery & Static Web Preview Playbook

## 1. Why Split Factory vs. Buyer Deliverables

- **Factories** need unambiguous manufacturing truth: tolerances (`±0.05 mm`), heat-treatment sequence (e.g., vacuum quench + double temper before wire-EDM/grinding, oxide blackening *before* secondary tip mirror-polishing), material grade, and zero-leakage part numbers. Never show them the overseas buyer's brand name, store URL, or retail price.
- **Overseas Buyers** (especially small workshops, specialty retailers, and brand owners) rarely read raw `.STEP` files or bare gray CAD wireframes. They respond to:
  1. **Guaranteed Baseline (PDF)**: Opens instantly in mobile/desktop email without logins or browser glitches. Pair a concise **Spec Absorption Checklist** (mirroring the buyer's exact requirements and open measurements) with 2–4 clean visuals.
  2. **Interactive Showstopper (Browser 3D)**: A private `noindex` URL (`https://<domain>/preview/<unguessable-token>/`) where the buyer drags to rotate the PBR-textured part 360°, switches variants (e.g., 5-prong / 2-prong / 1-prong), toggles context props (e.g., punched leather pad), and inspects engraved markings.

## 2. Hosting Interactive 3D Previews Under Strict CSP (Cloudflare Workers / Static Sites)

Many modern sites enforce strict Content-Security-Policy headers (`script-src 'self' 'unsafe-inline'`, blocking external CDNs and `data:` script URIs). To host private 3D previews cleanly without weakening security headers:

1. **Export self-hosted Three.js modules once** into the site's static public directory:
   ```bash
   cad-forge export-web-vendor --out-dir <site>/public/preview/_vendor/three
   ```
   This places 5 lightweight ESM files (`three.module.min.js`, `OrbitControls.js`, `GLTFLoader.js`, `RoomEnvironment.js`, `BufferGeometryUtils.js`, all well under 1.5 MB each) with relative imports patched to `./BufferGeometryUtils.js`.
2. **Enforce search-engine exclusion** in three places:
   - HTML `<meta name="robots" content="noindex, nofollow, noarchive"/>`
   - HTTP `_headers`:
     ```text
     /preview/*
       X-Robots-Tag: noindex, nofollow, noarchive
       Cache-Control: private, no-store
     ```
   - `robots.txt`: `Disallow: /preview/` (and exclude `/preview*` from Speculation Rules `prerender`!).
3. **Stage buyer bundles outside Git until approved**: Generate each buyer preview into a gitignored staging directory using `--web-out-dir`, review locally, and copy into `<site>/public/preview/<random-token>/` only when the owner approves publishing.

## 3. Pairing Parametric CAD with AI Photoreal Concept Visuals (`media-forge`)

- CAD PBR renders prove **geometric precision** (angles, pitch, mass, proportions, hole alignment).
- AI photoreal concept renders (generated via host-native subscription quota or `media-forge` grounded in buyer reference photos + exact CAD dimensions) prove **surface aesthetic & craft feel** (brushed matte oxide patina, mirror highlights, real leather texture and stitching).
- **Honesty boundary**: Always badge AI renders explicitly as concept visualizations (`Concept Visualization / 仕上がりイメージ`) and CAD models as pre-measurement drafts (`1:1 production CAD updated upon receiving caliper measurements`). Never pass AI renders off as photographs of completed physical factory samples.

## 4. Machine Migration & Zero-Secret State

- Machine-local runtime settings live in `~/.cad-forge/config.json` (CAD Python path, Three.js vendor cache path).
- Re-install on any new Windows/macOS/Linux host:
  ```bash
  uv tool install --reinstall --no-cache "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=cad-forge"
  cad-forge init --install-kernel
  cad-forge doctor --json
  ```

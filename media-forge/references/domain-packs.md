# Pluggable Domain Packs (`foreign-trade` & `software-dev`)

## Pack A: `foreign-trade` (B2B Export / Sourcing SOHO)

### Folder & Provenance Alignment
- Keep untouched supplier/1688 raw assets in the repository's gitignored raw vault (e.g., `.soho-state/media/raw-sources/<YYYY-MM-DD>/`) and create a workspace under `.soho-state/media/reprocessed/<YYYY-MM-DD>/<sku-slug>/` via `mf workspace-init ... --profile foreign-trade`.
- Always record `--ref <raw_source_path>` and `--risk-notes "<source URL/ID + watermark/factory-logo/licensing note>"` so the owner decides licensing and placement without stalling production.

### `6+3` Product Kit Recipe
1. **2 Clean White-Background Angles** (`--slot img.hero --white-bg`): primary product view (`65%–75%` frame fill) + `45°` oblique view showing structure/material thickness. Pack via `mf pack --preset webp-1500kb`.
2. **1 Verified English Spec Card**: render deterministically via `mf card --template spec-card` (never let AI draw dense spec tables or fake CE/UL/TÜV badges).
3. **3 Restrained Scene / Hand-Only Shots** (`--slot img.batch`): realistic commercial usage scenes or hands-only detail shots paired with `2–3` real phone/workshop photos.
4. **Narrated 10–20s Product Promo Video**: generate text-free 5s I2V clips (`--slot vid.i2v --image <locked_white_bg>`), synthesize free neural voiceover + captions (`mf tts --voice en-us-male --srt ...`), render a closing `mf card --template brand-endcard`, and assemble 16:9 (`1920×1080`) + 9:16 (`1080×1920`) exports with `mf compose` (auto-producing a 6-frame QA contact sheet).

### Foreign-Trade P0 QA Redlines (Reject Immediately if Any Fails)
- Product geometry, port/button/slot counts, or material finish drifts from `[REF]`.
- Residual Chinese promo text, 1688 watermarks, third-party brand logos, or garbled pseudo-English text.
- Fabricated certification logos (CE/FDA/UL/TÜV) or impossible sci-fi machinery.
- **Origin authenticity**: factory/workshop/hands shots representing a Chinese supply chain must depict authentic Chinese factory settings and East Asian hands/workers (never pass Western factories or Western models off as a Chinese production line).

### Delivery Presets
- Independent site (`<= 1.5 MB`, zero-CLS WebP): `mf pack <src> --preset webp-1500kb`
- Instagram 3:4 card (`1080×1440`): `mf pack <src> --preset ig-3x4`
- Hero banner (`1600×900`): `mf pack <src> --preset hero-16x9`

---

## Pack B: `software-dev` (Apps, Embedded Hardware, SaaS & Content)

### Typical Workflows
1. **Landing Page Hero & OG Cards**: generate clean, text-free conceptual product or hardware visuals (`--slot img.hero`), pair with `mf card --template feature-card --ratio og --theme dark` for zero-garble release/OG cards (`1200×630`), and export via `mf pack --preset hero-16x9`.
2. **Software / Hardware Launch Clips**: combine deterministic screen recordings, short AI B-roll (`--slot vid.i2v`), `mf card` feature/endcard slates, and free neural voiceover (`mf tts`) into polished 16:9 / 9:16 MP4s via `mf compose`.
3. **Consistent Series Covers**: lock one master visual palette/subject in `locked/` and pass `--ref <locked_style>` for subsequent blog/video thumbnails.

### Software-Dev P0 QA Redlines
- Garbled UI text inside generated illustrations (keep AI illustrations text-free; overlay real typography in code).
- Mismatched aspect ratio or oversized uncompressed PNGs (>1.5 MB) committed to web repos.
- Inconsistent visual style across slides/cards in the same deck or landing page.

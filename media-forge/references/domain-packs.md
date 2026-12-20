# Pluggable Domain Packs (`foreign-trade` & `software-dev`)

## Pack A: `foreign-trade` (B2B Export / Sourcing SOHO)

### Folder & Provenance Alignment
- Keep untouched supplier/1688 raw assets in the repository's gitignored raw vault (e.g., `.soho-state/media/raw-sources/<YYYY-MM-DD>/`) and create workspaces under `.soho-state/media/reprocessed/<YYYY-MM-DD>/<sku-slug>/` via `mf workspace-init ... --profile foreign-trade`.
- Always record `--ref <raw_source_path>` and `--risk-notes "<source URL/ID + watermark/factory-logo/licensing note>"` so the owner decides licensing and placement without stalling production.

### `6+3` Static Product Kit Recipe
1. **2 Clean White-Background Angles** (`--slot img.hero --white-bg`): primary product view (`65%–75%` frame fill) + `45°` oblique view showing structure/material thickness. Pack via `mf pack --preset webp-1500kb`.
2. **1 Verified English Spec Card**: render deterministically via `mf card --template spec-card` (never let AI draw dense spec tables or fake CE/UL/TÜV badges).
3. **3 Restrained Scene / Hand-Only Shots** (`--slot img.batch`): realistic commercial usage scenes or hands-only detail shots paired with `2–3` real phone/workshop photos.

### Open-World Video Direction & 6 Starter Seeds (Never a Closed Cage)
Before generating any video, create `creative_brief.json` via `mf brief` matching **Buyer × Channel × Product**. The 6 entries below are **optional cold-start seeds, NOT a closed allowlist** — agents should invent new formats freely (optionally checking 2–3 current peer videos via `web-gateway` / `video2agent-cli` just-in-time), let L1 + L3 Blind Critic (`>= 85`) validate outcomes, and graduate proven winners into `~/.media-forge/playbooks.json` via `mf playbook promote` (retiring stale styles via `mf playbook retire`). Never repeat the same style twice in a row on the same channel:

| Blueprint | Best For | Audio Policy | Overlay & Visual Style |
| --- | --- | --- | --- |
| `raw-proof` | WhatsApp / email 1-to-1 follow-up, RFQ finish & packaging proof | **No TTS** (`none` or real `foley` only) | `none` or `raw-tag`; authentic handheld daylight look, zero cinema filters |
| `pain-compare` | IG Reels / TikTok / Shorts thumb-stopper (PPF squeegee, DC53 iron, D28 lens) | `foley` / `ambient` / `none` | `industrial`; bright high-contrast functional contrast, fast cuts |
| `factory-hybrid` | LinkedIn / site B2B trust ("industrial-trading integrated" proof) | `foley` / `ambient` / optional `manager_vo` | `industrial`; AI clean hero bookends + **real 1688/Chinese workshop fast-cuts** |
| `tactile-unbox` | High-ticket B2B kits (watchmaker bench kit, vegan brush set, leather kit) | **No TTS** (`ambient` / `foley`) | `minimal`; 3–4 all-motion macro + unboxing shots (`>=90%` real motion), zero static slides |
| `private-label-morph` | Winning Low-MOQ OEM / private-label inquiries | `ambient` / `none` | `minimal`; rapid cuts across 3 custom logo/packaging variants |
| `explainer-kit` | 20–40s complex multi-part bundle breakdown on site / YouTube | Restrained `manager_vo` + ducked BGM | `minimal`; motion-backed scenes (`>=60%` real motion), never static slide decks |

### Foreign-Trade P0 & L3 Critic Redlines (Auto-Reject if Any Fails)
- **Anti-Slideshow (L1)**: Commercial/social clips with `< 75%` real motion or static holds exceeding brief limits trip `FAIL_SLIDESHOW_PPT`.
- **Channel Audio Fit (L1)**: Broadcast TTS voiceover on `whatsapp_followup`, `email_followup`, `raw-proof`, or `tactile-unbox` trips `FAIL_AUDIO_CHANNEL_MISMATCH`.
- **Corner Watermark & Blur (L1)**: Strip platform corner badges (e.g., Kling top-left `AI生成`) via `--strip-corner-badge` and trim mid-shot focus dips via `--trims`.
- **Geometry & Claim Fidelity (L2)**: Product geometry, port/button/slot counts, or material finish drifts from `[REF]`; fabricated CE/FDA/UL/TÜV logos; residual Chinese promo text or garbled English.
- **Origin Authenticity (L2/L3)**: Factory/workshop/hands shots representing a Chinese supply chain must depict authentic Chinese factory settings and East Asian hands/workers (never pass Western factories or Western models off as a Chinese production line).
- **Blind Buyer-POV Critic (L3)**: Score `< 85` from an independent reviewer model triggers structured auto-rewrite (max 2 loops before owner handoff).

### Delivery Presets
- Independent site (`<= 1.5 MB`, zero-CLS WebP): `mf pack <src> --preset webp-1500kb`
- Instagram 3:4 card (`1080×1440`): `mf pack <src> --preset ig-3x4`
- Hero banner (`1600×900`): `mf pack <src> --preset hero-16x9`

---

## Pack B: `software-dev` (Apps, Embedded Hardware, SaaS & Content)

### Typical Workflows
1. **Landing Page Hero & OG Cards**: generate clean, text-free conceptual product or hardware visuals (`--slot img.hero`), pair with `mf card --template feature-card --ratio og --theme dark` for zero-garble release/OG cards (`1200×630`), and export via `mf pack --preset hero-16x9`.
2. **Software / Hardware Launch Clips**: declare `mf brief ... --channel software_demo --blueprint explainer-kit`, combine deterministic screen recordings, short AI B-roll (`--slot vid.i2v`), transparent `mf overlay` callouts, and `mf tts` or `mf audio-bed` into polished 16:9 / 9:16 MP4s via `mf compose --sharpen`.
3. **Consistent Series Covers**: lock one master visual palette/subject in `locked/` and pass `--ref <locked_style>` for subsequent blog/video thumbnails.

### Software-Dev P0 QA Redlines
- Garbled UI text inside generated illustrations (keep AI illustrations text-free; overlay real typography in code).
- Mismatched aspect ratio or oversized uncompressed PNGs (>1.5 MB) committed to web repos.
- Inconsistent visual style across slides/cards in the same deck or landing page.

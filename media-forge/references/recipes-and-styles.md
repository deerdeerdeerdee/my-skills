# Composable Recipes, Two-Tier Style Kits & DAG Batch SOP (v2.0)

## 1. Built-In Shortcut Recipes (Freely Overridable)

Every recipe simply pre-fills the 5 orthogonal traits (`fidelity`, `style`, `motion_audio`, `consistency`, `delivery`). Override any axis inline or define project-specific recipes in `<repo>/.media-forge.yaml`.

| Recipe | Typical Use | Fidelity | Motion / Audio | Default Tier |
| --- | --- | --- | --- | --- |
| `site.product_kit` | Clean catalog hero + multi-angle SKU detail shots | `grounded_edit` | `none` | `flagship` |
| `site.bench_demo` | 5–10s silent fixed-camera industrial demo loop + poster | `grounded_edit` | `silent_bench` | `flagship` |
| `spec.technical` | Exact dimensions/tolerances/tables (prefer `cad-forge` / `render-html`) | `deterministic` | `none` | `standard` |
| `rfq.one_pager` | Real factory photo cleanup for buyer quote PDFs | `real_clean` | `none` | `standard` |
| `outreach.raw_proof` | Handheld authentic workshop proof for WhatsApp / Email | `real_only` | `raw_handheld` | `standard` |
| `social.card_carousel` | LinkedIn / IG 3:4 comparison & process cards | `grounded_edit` | `none` | `standard` |
| `social.short_video` | Reels / TikTok / Shorts high-motion hook + factory fast-cuts | `grounded_edit` | `dynamic_social` | `flagship` |
| `oem.private_label` | Private-label color / laser-mark / sleeve mockup previews | `grounded_edit` | `none` | `flagship` |
| `dev.hero` / `dev.demo` | Software / hardware landing visuals & launch walkthroughs | `concept` | `none` / `narrated` | `flagship` / `standard` |

## 2. Two-Tier Style Kits

- **Global styles**: `~/.media-forge/styles/<id>/style.yaml` (fallback seeds: `clean-white-catalog`, `raw-workshop`, `saas-dark-glass`).
- **Project styles**: `<repo>/.media-forge/styles/<id>/style.yaml` (overrides global, e.g., `pengbridge-daylight` aligned to `DESIGN.md`).
- **Golden reference curation** (hard cap 5 per Style Kit to prevent drift):
  ```bash
  mf style add-golden pengbridge-daylight <approved_hero.webp>
  mf style list
  ```

## 3. Declarative Batch Pipeline (`shots.yaml`)

Use `mf run shots.yaml` whenever producing >= 2 linked visuals for a SKU or release:
- Use `depends_on: [hero]` and `refs: ["@hero", "raw/source.jpg"]` to lock cross-shot geometry consistency.
- Set `tier: flagship` (`explore: 2`) on hero / video first-frame shots so cheap image tournament PK prevents wasting expensive video credits.
- Set `prefer_t0: true` on key images: interactive Antigravity runs with `--t0-handoff` compile prompts for free `image-generator` (followed by `mf ingest` + `mf resume`), while headless cron runs fall through to T1/T2 automatically.
- Review the single generated `batch_review_<batch>.png` board with the owner instead of opening 15 separate files.

## 4. Real-Factory First (`mf real-prep`)

When authentic factory photos or workshop inspection videos exist, always prefer deterministic prep over AI hallucination:
```bash
mf real-prep raw/1688-offer.jpg -o .soho-state/media/runs/2026-12-27/s09/clean.webp --crop "12%,0,8%,0" --origin real_factory_1688 --track S09-V2-01
mf real-prep raw/workshop.mp4 -o .soho-state/media/runs/2026-12-27/s09/qc.mp4 --start 4.0 --end 11.5 --silent --poster --track S09-V2-01
```

---
name: media-forge
description: >-
  Portable cross-agent AI image & video production engine (`mf` / `media-forge` CLI)
  with a 4-tier quota waterfall (host-native subscription quotas -> Magpie multi-account
  free pools -> low-rate paid relays -> specialist video relays), two-layer QA (L1 0-token
  deterministic checks + L2 side-by-side/6-frame multimodal inspection), WebP/multi-ratio
  delivery packing, and pluggable domain packs (`foreign-trade`, `software-dev`).
  Use whenever generating, editing, de-watermarking, visually auditing, or packing product
  images, hero visuals, social cards, or I2V promotional videos across any repository.
  Do NOT use for video transcription/OCR learning (use `video2agent-cli`), static web
  scraping (use `agent-web-gateway`), or pure text/code tasks with no visual media output.
---

# Media Forge (`mf`) — Cross-Agent Multimodal Asset Production

> Deep design, quota-waterfall setup, and machine migration live in [architecture-and-waterfall.md](references/architecture-and-waterfall.md). Foreign-trade (`6+3` kits, Chinese plant authenticity, risk notes) and software-dev SOP packs live in [domain-packs.md](references/domain-packs.md).

## 1. Architecture & Portability Rules

- **CLI + Skill primary, `magpie-image` MCP companion**: Use `mf` (`media-forge`) for structured multi-step production, waterfall failover, QA sheets, WebP packing, and provenance ledgers; use the host's mounted `magpie-image` MCP (or native subscription tool) for quick one-off interactive images.
- **Zero secrets in Git**: Machine config and relay keys live exclusively in `~/.media-forge/config.yaml` and `~/.media-forge/secrets.json` (never commit secrets or print raw API keys; never inline Base64 images to stdout).
- **Bootstrap on any new machine**:
  ```bash
  uv tool install --reinstall --no-cache <path-to-media-forge>
  mf init
  mf doctor
  ```

## 2. Four-Tier Quota Waterfall (Drain Free & Subscription Quotas First)

Always declare an **intent slot** rather than hardcoding a vendor:

| Slot | Priority Waterfall | When to Use |
| --- | --- | --- |
| `img.hero` | **T0** Host-native subscription quota (if available) -> **T1** Magpie free multi-account pool (`ai-studio/gemini-nano-banana-3`) -> **T2** Paid GPT-Image relays (`easytokens-image`, `good-0-15x`) -> **T1** `workbuddy-ai/hy-image-3.5` | Hero shots, clean white-bg master edits, watermark/logo removal, strict prompt adherence |
| `img.batch` | **T1** `workbuddy-ai/hy-image-3.5` -> **T1** `ai-studio/gemini-nano-banana-3` -> **T2** `good-0-15x/gpt-image-2.5-flare` | Batch lifestyle scenes, concept exploration, social variations |
| `vid.i2v` | **T1** `workbuddy-ai/kling-video-v3` -> **T3** Specialist paid video relay (`chuangxiang_wan3_720p` / NewAPI video) | Image-to-video product rotation, subtle motion, factory B-roll (5–10s) |
| `vid.cinema` | **T1** `workbuddy-ai/kling-video-v3` -> **T3** Specialist paid video relay | High-impact showcase clips after locking an approved first-frame master |

### Host-First Registration (Use Antigravity / Future Codex Subscription Quotas)
When running inside a host that includes native subscription image quota (e.g. Antigravity's built-in `image-generator` or a subscribed Codex session) for a high-value single shot:
1. Generate the image with the host-native tool first (while subscription quota remains).
2. Immediately register it into the shared pipeline so it gets identical QA, diff sheets, packing, and provenance:
   ```bash
   mf register <workspace> <generated_file> --slot img.hero --source host-native-sub --ref <source_img> --white-bg
   ```
3. If host quota is exhausted, running batch jobs, or running in Claude/DSH/headless mode, invoke `mf img-gen` / `mf vid-submit` directly — the waterfall automatically drains T1 free pools before touching T2/T3 paid channels and cools down failed providers (429/502/402).

## 3. Standard End-to-End Production Loop

1. **Initialize & Intake**:
   ```bash
   mf workspace-init <workspace> --profile foreign-trade   # or software-dev | generic
   mf intake <workspace>
   ```
   Visually inspect `raw/` assets first to lock invariant subject geometry, materials, and details.
2. **Generate Clean Anchor First (Never I2V from Dirty Raw Photos)**:
   - Produce a clean master image (`mf img-gen ... --slot img.hero --ref <raw_img> --white-bg --shot s01_white`) before generating lifestyle scenes or videos.
   - Always pass `--max-budget <usd>` on paid slots; confirm with the user before submitting paid video batches or >3 paid images.
3. **Two-Layer QA (Mandatory Before Delivery)**:
   - **Layer 1 (0-Token Automatic)**: `mf img-gen` / `mf qa-img` / `mf qa-vid` automatically checks resolution, file size, white-background corners (`--white-bg`), blank/solid frames, and `ffprobe` streams.
   - **Layer 2 (Multimodal Visual Audit)**: Open the generated `candidates/qa_<job_id>.png` (`[REF | GEN + 2x center crop]` or 6-frame video contact sheet) with your image-reading tool and check P0 redlines (shape fidelity, zero garbled text/watermarks, realistic physics/origin).
   - Record verdict:
     ```bash
     mf manifest-mark <workspace> <job_id> --status approved --score 90 --notes "Clean geometry and white corners" --lock master_white_bg
     ```
   - On `rejected`: diagnose root cause and mutate (local defect -> refine prompt; shape drift -> `mf clean-bg` deterministic cutout + background swap; repeated failure -> switch provider). Max 3 attempts per shot; never chain a `rejected` clip's last frame.
4. **Deterministic Delivery Packing & Multi-Clip Composition**:
   ```bash
   mf pack <approved_img> --preset webp-1500kb --out <workspace>/deliverables/hero.webp
   mf pack <approved_img> --preset ig-3x4 --out <workspace>/deliverables/ig-card.webp
   mf card --template spec-card --ratio 16:9 --brand "Brand" --title "Product Title" --spec "MOQ=500 pcs" --image <approved_img> --out <workspace>/deliverables/spec-card.png
   mf tts --voice en-us-male --text "Narration copy..." --out <workspace>/candidates/voice.mp3 --srt <workspace>/candidates/voice.srt
   mf compose --inputs <clip.mp4> <scene.webp> <spec-card.png> <endcard.png> --audio <voice.mp3> --srt <voice.srt> --ratio 16:9 --out <workspace>/deliverables/promo-16x9.mp4
   ```
   Never ask AI image/video models to render dense English spec tables, certification badges, or subtitles — keep AI outputs text-free and overlay crisp text deterministically via `mf card` (HTML/Headless Chromium) and `mf compose` (FFmpeg). Visually inspect rendered cards and `qa_promo-*.png` 6-frame contact sheets before final delivery.
5. **Owner-Led Commercial Risk Annotation**:
   - Never stall or self-censor valuable source images over negotiable watermarks, factory logos, or licensing questions. Record raw origin and potential risk clearly via `--risk-notes "..."` in `manifest.json` so the owner makes final placement/licensing decisions.

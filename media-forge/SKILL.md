---
name: media-forge
description: >-
  Portable cross-agent AI image & video production engine (`mf` / `media-forge` CLI)
  with a 4-tier quota waterfall (host-native subscription quotas -> Magpie multi-account
  free pools -> low-rate paid relays -> specialist video relays), scene-first Creative Brief
  & 6 orthogonal video blueprints (anti-homogenization guard), three-layer QA (L1 0-token
  anti-PPT/sharpness/badge/audio-fit checks + L2 visual sheets + L3 cross-model Blind
  Buyer-POV Critic with below-85 auto-rewrite loop), WebP packing, and pluggable domain packs
  (`foreign-trade`, `software-dev`). Use whenever generating, editing, de-watermarking,
  auditing, or composing product images, hero visuals, social cards, or commercial videos
  across any repository. Do NOT use for video transcription/OCR learning (`video2agent-cli`),
  static web scraping (`agent-web-gateway`), or pure text/code tasks with no visual output.
---

# Media Forge (`mf`) — Cross-Agent Multimodal Asset Production

> Waterfall setup & machine migration: [architecture-and-waterfall.md](references/architecture-and-waterfall.md). Foreign-trade 6-blueprint director matrix, anti-PPT rules, and software-dev SOP: [domain-packs.md](references/domain-packs.md).

## 1. Architecture & Portability Rules

- **CLI + Skill primary, `magpie-image` MCP companion**: Use `mf` (`media-forge`) for structured production, Creative Briefs, waterfall failover, 3-layer QA, WebP packing, and provenance ledgers; use mounted `magpie-image` MCP (or native subscription tool) for quick single interactive images.
- **Zero secrets in Git**: Machine config and relay keys live exclusively in `~/.media-forge/config.yaml` and `~/.media-forge/secrets.json` (never commit secrets or print raw API keys; never inline Base64 images to stdout).
- **Bootstrap on any new machine**:
  ```bash
  uv tool install --reinstall --no-cache <path-to-media-forge>
  mf init && mf doctor
  ```

## 2. Four-Tier Quota Waterfall (Drain Free & Subscription Quotas First)

Always declare an **intent slot** rather than hardcoding a vendor:

| Slot | Priority Waterfall | When to Use |
| --- | --- | --- |
| `img.hero` | **T0** Host-native subscription quota -> **T1** Magpie free pool (`ai-studio/gemini-nano-banana-3`) -> **T2** Paid GPT-Image relays (`easytokens-image`, `good-0-15x`) -> **T1** `workbuddy-ai/hy-image-3.5` | Hero shots, clean white-bg master edits, watermark removal, strict prompt adherence |
| `img.batch` | **T1** `workbuddy-ai/hy-image-3.5` -> **T1** `ai-studio/gemini-nano-banana-3` -> **T2** `good-0-15x/gpt-image-2.5-flare` | Batch lifestyle scenes, concept exploration, social variations |
| `vid.i2v` | **T1** `workbuddy-ai/kling-video-v3` (requests 1080p via `1920x1080`/`1080x1920`) -> **T3** Specialist video relay (`chuangxiang_wan3_720p`) | Image-to-video motion shots, macro detail, product demos (5–10s) |
| `vid.cinema` | **T1** `workbuddy-ai/kling-video-v3` -> **T3** Specialist video relay | Multi-shot all-motion showcase clips from approved 2K keyframes |

### Host-First Registration
When a host includes native subscription image quota (e.g. Antigravity `image-generator` or subscribed Codex), generate high-value single shots there first and immediately register them into the workspace ledger:
```bash
mf register <workspace> <file> --slot img.hero --source host-native-sub --ref <source_img> --white-bg
```

## 3. Scene-First Director Loop (Anti-PPT & Anti-Homogenization)

Never default to one fixed video template or a static-image narrated slideshow.

1. **Workspace & Open-World Creative Brief First (`mf brief`)**:
   ```bash
   mf workspace-init <workspace> --profile foreign-trade   # or software-dev | generic
   mf intake <workspace>
   mf brief <workspace> --audience "<buyer persona>" --channel ig_reels --goal "<conversion goal>" --blueprint "<starter-seed or any custom style>" --inspiration-ref "<optional live trend URL/ID>"
   ```
   - **Starter seeds are NOT a closed allowlist**: `mf blueprints` shows 6 optional starter seeds plus evolved local playbooks, but agents are explicitly encouraged to **invent fresh custom styles or target new platforms** (and optionally scan 2–3 current high-performing peer videos via `web-gateway` / `video2agent-cli` just-in-time before shooting).
   - Honor `diversity_warning`: do **not** repeat the same style across consecutive videos on the same channel.
   - Visually inspect `raw/` assets first; blend real factory/workshop footage whenever authenticity matters.
2. **Generate Clean Anchors & All-Motion Clips**:
   - Lock clean reference-grounded keyframes (`mf img-gen ... --slot img.hero --ref <raw_img>`) before running `mf vid-submit --slot vid.i2v --image <keyframe> --size 16:9` (auto-mapped to `1920x1080` for Magpie HD).
   - Confirm `--max-budget` before paid video batches or >3 paid images.
3. **Modular Compositing Primitives (`mf overlay`, `mf audio-bed`, `mf tts`, `mf compose`)**:
   - Compose with pluggable primitives instead of rigid slides:
     - `--crop-mode cover` (or `cover:left` / `cover:right`) for full-bleed framing without white pillarboxes;
     - `--strip-corner-badge` to cleanly remove platform corner stamps (e.g. `AI生成`);
     - `--sharpen` for 1080p micro-sharpening (`CRF 18`) and `--crossfade 0.35` for filmic dissolves;
     - `--overlays` (`mf overlay --style minimal|industrial|raw-tag`) instead of opaque subtitle boxes, or omit overlays completely on `raw-proof`;
     - `--bgm` (`mf audio-bed --mood horology|industrial|minimal`) or native foley/silence instead of robotic TTS when the channel forbids broadcast voiceover (`whatsapp_followup`, `email_followup`, `tactile-unbox`).
4. **Three-Layer QA & Autonomous Rejection Loop (Mandatory Before Delivery)**:
   - **L1 Deterministic Hard Gates (0-Token)**: `mf qa-vid --brief <workspace>/creative_brief.json` automatically catches `FAIL_SLIDESHOW_PPT` (low motion ratio or long static image hold), `FAIL_AUDIO_CHANNEL_MISMATCH` (TTS on `forbid_tts` channels), `WARN_BLUR_SEGMENT_DETECTED` (mid-shot focus dips to trim via `--trims`), and `persistent_corner_badge_suspected` (unstripped corner watermarks).
   - **L2 Visual Integrity**: Inspect `candidates/qa_*.png` (`[REF | GEN]` diff sheets or 6-frame contact sheets) with your image-reading tool for geometry drift, morphing hands, garbled text, or origin authenticity.
   - **L3 Cross-Model Blind Buyer-POV Critic (`< 85` Auto-Rewrite, Max 2 Loops)**:
     ```bash
     mf critique-prep <workspace> <candidate.mp4> --loop 1
     ```
     Hand `critic_packet_*.json` + the 6-frame contact sheet to an **independent reviewer model/subagent** (blind to author rationale) to score 0–100 across 5 commercial criteria (`anti_slideshow`, `channel_buyer_fit`, `authenticity`, `hook_offer_clarity`, `cleanliness_sharpness`). Record the verdict:
     ```bash
     mf critique-record <workspace> <candidate.mp4> --reviewer-model <model> --score <0-100> --action "<rewrite_action>" --loop 1
     ```
     - Score `>= 85` (`APPROVE`): promote to `deliverables/` and pack static derivatives (`mf pack --preset webp-1500kb`). If a custom style scores `>= 90` or wins real buyer replies, graduate it into the evolving local pool via `mf playbook promote <name> --score <score>` (and retire stale styles via `mf playbook retire <name>`).
     - Score `< 85` (`REJECT`): execute the Critic's `rewrite_actions` (e.g., switch blueprint, drop TTS, trim blur, strip badge, re-shoot) up to **2 auto-rewrite loops**; if still rejected or real physical filming is required, escalate cleanly to the owner.
5. **Owner-Led Commercial Risk Annotation**:
   - Never stall or self-censor valuable source material over negotiable watermarks, factory logos, or licensing questions. Record provenance and potential risks via `--risk-notes "..."` in `manifest.json` so the owner makes final placement/licensing decisions.

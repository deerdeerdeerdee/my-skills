---
name: media-forge
description: >-
  Cross-agent self-evolving AI image & video production, QA, and delivery engine
  (`mf` / `media-forge` v2.0) with SQLite WAL ledgers, dual-source Magpie + direct
  HTTP template routing, 5-axis composable traits + recipes, two-tier Style Kits,
  declarative DAG batch pipelines (`mf run shots.yaml`), T0 host-native quota handoff,
  4-tier RMB budget fuses, recharge advisor, and closed-loop cross-model vision critic.
  Use whenever generating, editing, de-watermarking, cropping real factory shots,
  auditing, or batch-producing product visuals, demos, social cards, or clips across
  any repository. Do NOT use for video transcription/OCR learning (`video2agent-cli`),
  static web scraping (`agent-web-gateway`), or pure text/code tasks.
---

# Media Forge v2.0 (`mf`) — Cross-Agent Visual Production Engine

> Deep references (load on demand): [architecture-and-channels.md](references/architecture-and-channels.md) · [recipes-and-styles.md](references/recipes-and-styles.md) · [qa-and-evolution.md](references/qa-and-evolution.md).

## 1. Two-Anchor Ownership & Zero-Entropy Rules

- **Machine-global (`~/.media-forge/`)**: channel definitions (`channels.d/`), secrets (`secrets.json`), global Style Kits, static CC0 audio beds (`audio-beds/`), and `global.db` (SQLite WAL: cooldowns, health, daily spend, ECPA stats, rolling lessons). Never commit secrets or personal relay domains to Git.
- **Project-local (`<repo>/.media-forge.yaml` + `<state_dir>`)**: project recipes, project Style Kits (`.media-forge/styles/`), `ledger.db` (SQLite WAL), structured runs (`runs/<YYYY-MM-DD>/<slug>/`), and business sink hook. Write-fence blocks scattering files into repo root.
- **Never mutate config from worker runs**: headless/worker agents only write bounded telemetry into SQLite; explicit commands (`mf channels sync`, `mf style add-golden`, `mf gc`) manage configuration and cleanup.

## 2. Core 10-Family Command Surface

| Command | Purpose |
| --- | --- |
| `mf image "<prompt>"` | Zero-ceremony single image gen/edit (`--recipe`/`--style`/`--tier flagship`/`--critic`/`--auto-fix 2`/`--pack`) |
| `mf video "<prompt>"` | Single video gen (**default `--wait` async poll**) + `--image` I2V + `--silent --poster` + QA |
| `mf real-prep <src> -o <out>` | First-class real factory photo/video safe crop (`--crop "10%,0,8%,0"`), trim, WebP/Web-MP4 pack & provenance |
| `mf run <shots.yaml>` | Declarative DAG batch (`@hero` refs, concurrency, Flagship 2-candidate PK, `--t0-handoff`, Batch Contact Sheet) |
| `mf resume [batch_id]` | Pull pending remote async video jobs (zero duplicate billing) and resume interrupted DAG batches |
| `mf prep` / `mf ingest <file>` | **T0 host-native quota synergy** (e.g. Antigravity `image-generator`): compile Style-Kit prompt, then ingest through full QA/pack/sink |
| `mf qa <path>` | Image/video L1 deterministic gates + L2 diff/contact sheet + `--critic` automated cross-model vision audit |
| `mf compose` / `mf render-html` | Multi-clip FFmpeg composer (crossfade, badge trim, static CC0 BGM) + generic HTML-to-PNG screenshot primitive |
| `mf channels sync\|status\|probe` / `mf relay add\|audit\|promote\|disable` | Default-deny quarantine onboarding, Magpie sync, per-relay sandbox caps, kill-switch & dialect audit |
| `mf evolve report\|recharge\|scorecard` / `mf style` / `mf gc` | Safety×Cost×Quality scorecard, ECPA analytics, small-batch recharge advisor, Style Kit & GC |

*(Legacy v0.4 aliases `img-gen`, `vid-submit`, `register`, `qa-img`, `qa-vid`, `pack`, `probe`, `tts` remain supported with deprecation notices.)*

## 3. Five Composable Traits (No Rigid Scenario Cage)

Combine 5 orthogonal axes directly—or start from a `--recipe` shortcut (`site.product_kit`, `site.bench_demo`, `rfq.one_pager`, `outreach.raw_proof`, `social.card_carousel`, `social.short_video`, `oem.private_label`, `dev.hero`) and override any axis:
1. **`--fidelity`**: `real_only` | `real_clean` | `grounded_edit` | `concept` | `deterministic`
2. **`--style`**: any Style Kit ID (e.g. `pengbridge-daylight`, `clean-white-catalog`, `raw-workshop`) or free-form description
3. **`--motion-audio`**: `none` | `silent_bench` | `raw_handheld` | `dynamic_social` | `narrated`
4. **`--tier`**: `standard` (1 shot) | `flagship` (**2-candidate cross-model PK** on key hero/first-frame images)
5. **`--pack` / `--poster`**: `webp-1500kb`, `webp-250kb`, `ig-3x4`, `hero-16x9`, `web-mp4-silent`, `web-mp4-social`

## 4. T0 Host-Native First & Four-Tier Budget Fuses

1. **Always exploit free T0/T1 quotas first**: In interactive hosts with native subscription image tools (e.g. Antigravity `image-generator`), run `mf prep` → generate with native tool → `mf ingest <file> --track <ID> --critic` so outputs share the exact same QA, packing, and provenance ledger at ¥0. In headless/cron runs, the same `shots.yaml` seamlessly routes through T1 free pools → T2/T3 paid relays.
2. **Default autonomous RMB fuses (5-tier)** (evaluated on actual Top-1 selectable channel): **¥0.80/image** · **¥5.00/video** · **¥15.00/batch** · **per-relay daily cap** (new sandbox relays default **¥3.00/day**) · **¥30.00/day global hard** (free pools only above cap) · **¥150.00/month soft**.
3. **Default-deny quarantine & drift guards**: Newly discovered/added channels enter `quarantine` (`pricing_trust: unconfirmed`) and NEVER enter production until `mf relay audit` + `mf relay promote`. Runtime guards auto-alert/suspend on resolution downgrades, 3 consecutive quality failures, or `>1.5x` balance price spikes.

## 5. Closed-Loop QA & Autonomous Recovery Redlines

- **L1 (0-Token)**: Images check resolution, size, white-bg corners + subject fill ratio, real Alpha transparency (`--transparent`), and CJK OCR (`[ocr]` extra). Videos use 8×8 Block-Max motion (safe for fixed-bench demos), conservative text-badge checks, and Web-MP4 (`yuv420p` + `faststart` + silent strip) gates.
- **L3 (Direct Gateway Blind Critic)**: `--critic` calls local Magpie HTTP Vision API with `reviewer_family != author_family` and strict non-empty per-dimension JSON validation (`>=85` APPROVE).
- **Root-Cause Recovery (`--auto-fix 2`)**: `PROMPT_OR_COMPOSITION` → patch prompt; `MODEL_WEAKNESS` → auto-switch to a different model family; `AI_PHYSICS_BOUNDARY` (wobbling ruler markings, complex mechanical gauges, fake certs) → **immediate stop-loss**, emit deterministic `cad-forge`/`render-html` hint or a 3-step phone shoot card instead of burning credits.
- **Owner-led risk notes**: Never stall production over negotiable watermarks/licensing; record provenance + `--risk-notes` for owner sign-off.

# Three-Layer QA, Autonomous Recovery & Self-Evolution (v2.0)

## 1. L1 Deterministic Gates (0-Token, Fast)

- **Image L1 (`qa/l1_image.py`)**: checks minimum resolution, file size, aspect ratio, blank frames, white-bg corner purity + **foreground subject fill ratio**, `--transparent` real Alpha transparency ratio, optional RapidOCR CJK residue (`[ocr]` extra), and visual drift advisory against `--ref`.
- **Video L1 (`qa/l1_video.py`)**:
  - Uses **8×8 Grid Block-Max Motion** (top-15% active blocks) so fixed-camera industrial bench demos with localized hand/tool motion are not falsely flagged as static slideshows.
  - Only runs corner text-badge detection when a channel has `has_corner_badge: true` or `--check-badge` is passed, requiring high-contrast text edges across a genuine scene move (zero false positives on static wood/bench corners).
  - Verifies Web-MP4 readiness (`h264`, `yuv420p`, `+faststart` moov atom, silent track removal when `silent_bench`).

## 2. L3 Automated Cross-Model Blind Critic (`qa/critic.py`)

`mf qa <path> --critic` or `mf image/video ... --auto-fix 2` calls local Magpie HTTP Vision Gateway directly:
- Automatically excludes the generator's `model_family` (`reviewer_family != author_family`).
- Supports 3 rubrics (`product-photo`, `industrial-demo`, `social-clip`) plus relative `tournament-pick` A/B comparison.
- Rejects empty or malformed JSON verdicts (`scores: {}` fails validation and falls over to the next reviewer model).

## 3. Root-Cause Recovery Ladder (`qa/recovery.py`)

| Critic `root_cause` | Autonomous Action |
| --- | --- |
| `PROMPT_OR_COMPOSITION` | Applies structured `prompt_patch`, retries up to `max_auto_fix` (default 2) |
| `MODEL_WEAKNESS` | Excludes current `model_family` and retries on a different model family (e.g. Gemini → GPT-Image; Grok → Seedance/Vidu) |
| `WEAK_ANCHOR` | Signals pipeline to regenerate/tighten the reference anchor first |
| `AI_PHYSICS_BOUNDARY` | **Immediate stop-loss** (0 wasted retries); emits deterministic `cad-forge`/`render-html` guidance + 3-step phone filming card |

## 4. Self-Evolution, Recharge Advisor & Hygiene

- **Empirical ECPA**: `mf evolve report --days 30` computes **Effective Cost Per Approved Asset** (`total_spend / approved_assets`) per channel from `global.db`; once a channel has `>=3` runs, `router.py` ranks paid channels by real ECPA & L3 score rather than static guesses.
- **Recharge Advisor**: `mf evolve recharge` inspects real capability gaps across `img.hero`, `img.batch`, `vid.i2v`, and `vid.cinema`, scores paid relays by coverage + ECPA, and recommends a small-batch safe top-up (`¥30–¥100` for ~45 days burn to limit third-party relay credit risk).
- **Anti-Entropy Hygiene**: run `mf doctor --hygiene` to surface stale/depleted channels, unpulled async video jobs, or oversized `probe_cache`; run `mf gc` to purge expired cache and temp files safely.

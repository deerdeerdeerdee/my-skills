# Media Forge v2.0 (`mf` / `media-forge`)

Cross-agent self-evolving AI image & video production, QA, and delivery engine built for **Antigravity, Claude Code, Codex, DeepSeek Harness, and headless cron jobs**.

## Key Capabilities
- **Two-Anchor Zero-Entropy Architecture**: machine-global `~/.media-forge/` (`global.db` SQLite WAL + `channels.d/` + `secrets.json`) strictly separated from project-local `.media-forge.yaml` + `ledger.db` with a write-fence blocking repo-root scatter.
- **Dual-Source Channel Bus**: `mf channels sync` auto-discovers Magpie media models, while `channels.d/relays.yaml` supports direct OpenAI/Gemini/NewAPI/OpenAI-Video drivers plus zero-code `http_async_template` YAML onboarding.
- **T0 Host-Native Quota Synergy**: `mf prep` + `mf ingest` fold free host subscription generators (e.g. Antigravity `image-generator`) into the exact same QA, packing, and provenance ledger.
- **5 Composable Traits + Two-Tier Style Kits + DAG Batch Runner**: run single zero-ceremony commands (`mf image`, `mf video`, `mf real-prep`) or multi-shot `mf run shots.yaml` with `@ref` geometry locking, Flagship 2-candidate PK, `--wait` async polling, and idempotent `mf resume`.
- **Closed-Loop 3-Layer QA & Self-Evolution**: low-false-positive L1 gates, automated HTTP Vision Blind Critic (`reviewer != generator`), root-cause recovery with immediate AI-physics stop-loss, 4-tier RMB budget fuses, ECPA empirical routing, Recharge Advisor, and `mf gc`.

## Quick Start

```bash
uv tool install --reinstall --no-cache ./media-forge
mf init
mf channels sync
mf doctor --hygiene
```

Run tests:
```bash
uv run --project ./media-forge --extra dev pytest -v ./media-forge/tests
```

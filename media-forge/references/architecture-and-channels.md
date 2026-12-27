# Architecture, Dual-Source Channel Bus & Machine Migration (v2.0)

## 1. Dual-Source Channel Bus (Magpie + Direct Drivers + Generic HTTP Template)

`media-forge` v2.0 treats all channel sources equally inside `providers/router.py`:

| Source | How Onboarded | Best Used For |
| --- | --- | --- |
| **T0 Host-Native** | `mf prep` → native host tool → `mf ingest` | Free subscription image quotas (Antigravity `image-generator`, Codex) |
| **Magpie Synced (`source: magpie`)** | `mf channels sync` → `~/.media-forge/channels.d/magpie-sync.yaml` | Free pools & Magpie-managed image/video models (`ai-studio`, `workbuddy`, `modelscope`, `opendesign/magi-2`) with zero duplicate keys |
| **Direct Drivers (`source: direct`)** | `~/.media-forge/channels.d/relays.yaml` + `~/.media-forge/secrets.json` | Dedicated image/video relays not in Magpie (`openai_images`, `gemini_native_image`, `openai_video`, `newapi_video`) |
| **Generic HTTP Template (`http_async_template`)** | 15-line YAML template in `channels.d/relays.yaml` | Zero-Python onboarding of brand-new official or niche relays (Kling, Jimeng, Fal, Replicate, Veo) |

### Fixing Relay Dialect Mismatches (`schema_profile`)
When a `newapi_video` relay uses non-default I2V field names (e.g. `reference_image_urls` or `image_urls` instead of `image`), declare `schema_profile` in `channels.d/relays.yaml`:
```yaml
channels:
  example_grok_vid:
    relay_id: example_relay
    protocol: newapi_video
    endpoint: /v1/videos/generations
    api_key_env: EXAMPLE_VID_KEY
    model: grok-imagine-video-1.5
    tier: T3_specialist_video
    real_cost_cny: 0.45
    schema_profile:
      image_field: reference_image_urls
      image_is_list: true
```
Verify any capability contract before relying on it in production:
```bash
mf channels probe example_grok_vid --live --cap i2v --max-budget-cny 0.6
```

## 2. Six-Class Fault Taxonomy & Linked Circuit Breaking

| Error Class | Trigger | Action |
| --- | --- | --- |
| `SCHEMA_MISMATCH` | HTTP 400 / `invalid_request_error` / unsupported field | Marks only `(channel, capability)=schema_error`; skips immediately on next call |
| `BALANCE_EXHAUSTED` | 402 / 403 insufficient balance / 429 credits exhausted | Linked 12h depletion across all channels sharing `(relay_id, api_key_env)` |
| `AUTH_OR_GROUP` | 401 / `GROUP_DELETED` | Linked `broken` status across `(relay_id, api_key_env)` |
| `CONTENT_POLICY` | Safety/moderation rejection | **Never cools channel**; surfaces directly for prompt rewrite |
| `RATE_LIMIT` | 429 RPM / concurrency | Short 3-minute cooldown + cross-`relay_id` failover |
| `TRANSIENT` | 5xx / timeout / TLS EOF | 10-minute cooldown + cross-`relay_id` failover |

## 3. Safety x Cost x Quality Channel Governance (v2.1)

Every new relay or auto-discovered paid Magpie model enters **`quarantine` / `sandbox` + `pricing_trust: unconfirmed`** by default (never silently promoted as free or routed in production until audited):

1. **Register in Sandbox**: `mf relay add <relay_id> <base_url> --api-key-env <ENV> --daily-cap 3.0` (writes `~/.media-forge/channels.d/relays.yaml`, discovers media models, caps spend at ¥3/day).
2. **3-Axis Admission Audit**: `mf relay audit <channel_id> --cap i2v --max-budget-cny 1.0` (auto-detects `newapi_video` I2V dialect `schema_profile`, measures actual balance delta, and compares against the current slot champion).
3. **Graduate or Kill-Switch**: `mf relay promote <channel_id> --cost-cny <real_cny> --pricing-trust confirmed_paid --daily-cap 5.0` or instant `mf relay disable <relay_id>` / `standby` / `enable`.
4. **Runtime Drift Guards & Scorecard**: Post-run checks flag `QUALITY_DRIFT_RES_DOWNGRADE`, `QUALITY_DRIFT_UNEXPECTED_BADGE`, auto-degrade channels after 3 consecutive failures (`L1 fail` or `L3 < 70`), and suspend relays on `PRICE_SPIKE_ALERT` (`actual drop > 1.5x est`). Inspect with `mf evolve scorecard`.

## 4. Clean Machine Migration Checklist

```bash
# 1. Install CLI into an isolated uv tool venv (optional: add --with rapidocr-onnxruntime for CJK OCR)
uv tool install --reinstall --no-cache ./media-forge

# 2. Sync identical skill copies across Antigravity, Claude Code, Codex, and DSH
npx --yes skills add deerdeerdeerdee/my-skills --skill media-forge -g -a antigravity claude-code --copy -y
# (And sync ~/.agents/skills/media-forge explicitly)

# 3. Bootstrap home dir & sync local Magpie channels
mf init
mf channels sync
mf doctor --hygiene
```

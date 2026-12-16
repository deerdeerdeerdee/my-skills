# Setup, Provider Tiers, Budget Caps & Machine Migration

## 1. Local State Layout (`~/.contact-gateway/`)

All credentials, cache, backups, and spending caps stay outside Git under `~/.contact-gateway/` (override via `CONTACT_GATEWAY_HOME` or `--state-dir`):

- `.env` — Allowlisted keys only (`MONID_API_KEY`, `APOLLO_API_KEY`, `HUNTER_API_KEY`)
- `limits.json` — Local hard caps (`monid_daily_usd_cap`, `monid_monthly_usd_cap`, `monid_single_run_max_usd`, daily free pool caps, cache TTLs)
- `contact_gateway.db` — Compressed SQLite response cache + daily/monthly spend ledger
- `backups/` — Timestamped backups created before `install-mcp` touches host MCP configs

## 2. Free-Tier Onboarding & Real Plan Truth

| Provider | Free Allowance | Role in Gateway | Key Setup |
| --- | --- | --- | --- |
| **Monid** (`monid.ai`) | `$1.00` signup credit (no card) + `30/day` Free LinkedIn Search + `30/day` Free People Enrich + `200/day` Free Social API + `$0` Apollo Search | Primary `$0` people search, LinkedIn `/in/` discovery, `$0` email enrich, `$0` social intel, and opt-in `$0.026` Apollo reveal | Create key at `app.monid.ai` -> set `MONID_API_KEY` |
| **Apollo.io Official** (`developer.apollo.io`) | `75-85+` free credits/month (work email account) | **Important live plan truth**: Free-plan API keys block `people/match` & `mixed_people/api_search`, but **allow** `usage_stats/credit_usage_stats` (0 credits, live monthly balance monitor) and `organizations/enrich` (1 credit, firmographics). Spend remaining monthly web credits in browser UI before month-end reset. | Create a **Scoped** read-only key (`usage_stats/credit_usage_stats`, `usage_stats/api_usage_stats`, `organizations/enrich`) at `developer.apollo.io/#/keys` -> set `APOLLO_API_KEY` |
| **Hunter.io Official** (`hunter.io`) | `50 credits/month` | Pure REST API email finder (1 credit) and email verifier (0.5 credit) fallback | Copy API key from Hunter dashboard -> set `HUNTER_API_KEY` |

## 3. Common CLI Recipes

```bash
# Zero-cost L1 decision-maker search by exact domain + target titles
contact-gateway people-search --domain decocuir.com --company "Deco Cuir" --titles Purchasing Buyer Owner

# Zero-cost email enrichment + DNS MX verification (paid fallback blocked by default)
contact-gateway email-enrich --domain flightcasewarehouse.co.uk --first-name Kerri --last-name Austin

# Opt-in gated paid reveal ($0.026 max, strictly capped by limits.json) for S/A target
contact-gateway email-enrich --apollo-person-id 66fa051cd1c6fd00018a596e --domain decocuir.com --allow-paid

# Zero-cost community pain-point research on Reddit / TikTok / YouTube / X
contact-gateway social-intel --platform reddit --action search --query "pricking iron leathercraft" --limit 5

# Check live balances & local spend ledger (0 credits)
contact-gateway quota
```

## 4. Dual-Path Machine Migration

1. **Clean Install on a New Machine**:
   - Run `uv tool install "git+https://github.com/deerdeerdeerdee/my-skills.git#subdirectory=agent-contact-gateway"`.
   - Run `contact-gateway init`, paste the 3 keys into `~/.contact-gateway/.env`, then run `contact-gateway install-mcp --all` and `contact-gateway doctor`.
2. **Fast State Copy (Same OS)**:
   - Transfer `~/.contact-gateway/.env`, `limits.json`, and optionally `contact_gateway.db` out-of-band (never commit to Git), then run `contact-gateway install-mcp --all` and `contact-gateway doctor`.

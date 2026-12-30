---
name: deep-research
description: Conduct structured, multi-perspective DeepResearch across web, technical docs, regulatory compliance, markets, and vendor trade-offs, delivering a citation-audited synthesis report with verified URLs, explicit confidence ratings, and contrarian risks. Use whenever a task requires cross-checking conflicting sources, comparing multiple options deeply, auditing recent rules/specs, or writing an evidence-backed research report ("deep research", "thorough comparison", "weigh pros/cons with sources", "regulatory & technical due diligence") — regardless of which agent host or search backend is available. Do NOT use for quick single-fact lookups or single-URL fetches (use agent-web-gateway), routine coding/file edits, single-video transcription/QA (use video2agent-cli), video/podcast knowledge ingestion into repository docs (use video-knowledge-ingest), or B2B decision-maker/email enrichment batches (use agent-contact-gateway).
license: Apache-2.0
---

# Deep Research (Channel-Agnostic & Citation-Audited)

Execute high-signal, multi-angle investigation modeled on proven orchestrator-worker, STORM perspective diversity, compression-before-synthesis, and dedicated citation-audit patterns — without locking into any single search vendor, paid scraper, or agent runtime.

## 1. Depth Tiers, Clarification & Stop Budgets

Pick the smallest tier that satisfies the user's decision goal (default to **Thorough** when depth is unspecified):

| Tier | Search Calls | Deep Fetches | Angles | Target Turnaround & Output |
|---|---|---|---|---|
| **Quick** | `<= 4` | `<= 3` URLs (`<= 4` calls) | `2` | Compact 4-section brief (`<= 800` prose words; verdict, table, risks, sources) — never use the 6-section template |
| **Thorough** | `<= 10` | `<= 8` URLs (`<= 14` calls) | `3–4` | Decision-grade synthesis, multi-perspective evidence matrix, contradiction log |
| **Exhaustive** | `<= 20` | `<= 15` URLs (`<= 24` calls) | `4–5` | Full landscape + gap follow-up + primary PDF/spec audit (`15–20` min style rigor) |

- **Pagination budget discipline**: Paginated/offset fetches count against total fetch calls (`search` + `fetch` bounded strictly by tier); fetch targeted sections instead of paging whole manuals.

- **Clarify only when high leverage**: If scope, jurisdiction, timeframe, scale, or decision criteria are materially ambiguous, ask **at most 2–3 crisp questions** before running wide searches. When intent is already actionable, state your explicit assumptions in the brief and start immediately.
- **Hard stop condition**: Stop searching once every key sub-question has `>= 2` corroborating Tier 1/2 sources (or primary docs confirm the gap) or when the tier budget is exhausted — never loop redundantly because search amplifies token usage rapidly.

## 2. Four-Stage Research Pipeline

### Stage 1: Scope & Research Brief
Write a compact internal **Research Brief** (4–6 bullets) before searching:
- Core decision question, boundaries (time window, market/jurisdiction, scale constraints), and exclusion criteria.
- **3–5 STORM-style complementary perspectives** adapted to the topic, always reserving **at least 1 contrarian / failure-modes angle** (for angle catalogs and templates, read [references/architecture-and-synthesis.md](references/architecture-and-synthesis.md)).

### Stage 2: Channel-Agnostic Discovery & Worker Compression
Follow [references/tool-routing-and-citation.md](references/tool-routing-and-citation.md) to probe available search/fetch tools in the current runtime (prefer local unified web gateways and host-native zero-cost tools first; never invent CLI calls or require paid scraper keys if absent).

Adapt orchestration to host capabilities cleanly:
- **Local `agent-scheduler` available for `Exhaustive` / heavy multi-angle runs**: Prefer scaffolding and dispatching a 3-stage `agent-scheduler workflow scaffold --pattern map-reduce` -> `workflow run --spec <job.json> --dry-run` -> `--async` pipeline (`parallel` `bulk` shards for clean per-angle discovery -> `pro` synthesis with `--idle-timeout 480` -> `review` with `forbid_agent: "$prev.agent"` and `inputs: ["gather", "synth"]` so the blind reviewer cross-checks raw shard evidence against the synthesized draft), resuming failed shards/steps via `--resume-from <run_id>`.
- **Parallel subagents available**: Dispatch read-only research workers concurrently — one per perspective — each operating in its own clean context.
- **Single-session or subagent-restricted**: Execute the exact same perspectives sequentially in bounded batches, purging irrelevant boilerplate as you go.

Require every perspective pass to emit **compressed claim-evidence notes only** (never paste raw 20KB HTML dumps into final synthesis):
`Claim | Direct Quote / Number | Exact URL | Source Tier (1/2/3) | Date`

### Stage 3: Adaptive Gap & Contradiction Round
Before drafting, inspect all compressed notes together:
1. Identify **claims backed only by Tier 3 blogs**, missing recent updates, or **direct contradictions** across sources (e.g., jurisdiction split, deprecation dates, benchmark caveats).
2. Run `1–3` targeted follow-up searches/fetches within remaining tier budget solely to resolve those gaps or verify official primary wording.

### Stage 4: Synthesis & Mandatory Citation Audit
Draft `Quick` requests strictly using the **Quick 4-section compact template** (`<= 800` prose words target, hard cap `<= 900` prose words excluding URLs/code fences, zero cross-section repetition), and `Thorough` / `Exhaustive` requests using the **Standard 6-section template** in [references/architecture-and-synthesis.md](references/architecture-and-synthesis.md). Then run a dedicated **Citation Audit** before answering:
- Verify every URL cited appears verbatim in outputs observed during this session (no guessing URLs from memory, no broken placeholders, no redirect wrappers without resolving target meaning).
- Ensure numbers, dates, status codes, and constraints trace back to verified quotes/notes rather than extrapolated prose.
- **Direct-fetch gate for exact clauses & protocol semantics**: Never state exact statutory article/annex numbers, legal numeric thresholds, or subtle concurrency/isolation rules solely from search snippets or table-of-contents titles. Verify them on a **directly fetched** primary source page observed in this session; if the primary page was not fetched (budget cap or access block), either omit the unverified sub-clause or tag it `[snippet-only]` and cap its confidence at `Medium`.
- Tag every URL in `Verified Sources` with `[Fetched]` or `[Snippet]` plus checked date, and downgrade/remove any assertion lacking observed verification (`Confidence: Low`).

## 3. Non-Negotiable Grounding & Reporting Rules

- **Primary sources outrank SEO farms**: Anchor specs, pricing, laws, and benchmarks on official docs, standards bodies, gov/regulator portals, or primary engineering posts (`Tier 1`) before citing commentary (`Tier 2/3`).
- **Surface conflicts explicitly**: When credible sources disagree or depend on conditions (scale, region, concurrency model, license), show both sides side-by-side instead of averaging them away.
- **Label confidence honestly**: Tag major findings or recommendations with `High` (`>= 2` Tier 1/2 sources agree cleanly), `Medium` (`1` solid source or contextual trade-off), or `Low` (incomplete evidence / access-blocked source).
- **Respect access boundaries**: Never solve or bypass CAPTCHAs, login walls, or anti-bot gates; if critical primary evidence is blocked, report the exact gap clearly.

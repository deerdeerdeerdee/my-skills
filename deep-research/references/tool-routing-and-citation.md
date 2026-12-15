# Channel-Agnostic Tool Routing & Citation Audit

This skill is strictly backend-agnostic: discover and use whichever search and extraction tools exist in the active host without assuming specific commercial subscriptions or paid scraper keys.

## 1. Discovery & Cost-Pool Execution Order

Inspect available tools at the start of Stage 2 and route by **payer asymmetry, capability fit, and cache reuse** (do NOT assume every host-native search is `$0`—for example, API-key-backed hosts may bill per search):

1. **Tier 0 — Native-First (Subscription / Company-Funded) & Local Zero-Marginal Fetch**
   - For routine discovery on hosts with official subscription or company-funded native search (e.g., Codex/ChatGPT subscription, Claude Code subscription, Antigravity `search_web`, or verified company relay), try native search once first (`Try-Native-Once`).
   - If native search fails, is unsupported on the active relay, lacks grounded URLs/dates, or you need multi-query cache reuse / structured metadata / Chinese supply depth, immediately route to the local unified gateway (`gw_search` / `gw_fetch` / `gw_map`).
   - For reading public HTML pages and text PDFs, prefer zero-cost `gw_fetch` (`python_l1` + `pypdf` -> `jina_l2`) or direct static fetch.
   - **Pagination budget discipline**: Count every offset/chunk fetch call against tier totals; fetch targeted sections or anchors instead of paging whole manuals.

2. **Tier 1 — Gateway Specialist Intents & Recurring Free Pools (`gw_search`)**
   - General / cross-topic synthesis when native search is absent or insufficient -> `gw_search(intent="general")` (SearXNG -> Tavily -> Firecrawl v2 -> DeepSeek).
   - Chinese regulatory / supply / domestic site verification -> `gw_search(intent="zh_supply", detail="research")` (DeepSeek Search with full summaries, dates, authority scores, and `site:`/`after:` operators).
   - Semantic / company / site lookalikes -> `gw_search(intent="lookalike")` (Exa `findSimilar`, hard-capped).
   - Developer docs & recent news -> `gw_search(intent="it_docs" | "news", recency="week" | "month")`.

3. **Tier 2 — Ephemeral Read-Only Interactive Browser & Isolated Multimodal PDF Subagent**
   - Escalate to an isolated read-only browser session ONLY when `gw_fetch` returns `needs_browser: true` (blank SPA shell, dynamic JS table, or soft browser check) — and NEVER bypass CAPTCHAs or login walls.
   - When `gw_fetch` returns `is_likely_scanned: true` on a high-value PDF (or charts/complex tables are essential), re-fetch with `save_pdf=true` and delegate `pdf_meta.local_pdf_path` to an **isolated read-only multimodal subagent** so raw PDF pages do not pollute the main research context.

4. **Tier 3 — Quota-Scarce / Metered Fallback Tools**
   - Bright Data L3, DeepSeek Fetch (`¥0.005`), and Firecrawl v2 (`scrape`/`map`/`branding`, guarded by the `200`-credit reserve floor) are invoked automatically by `gw_fetch` / `gw_map` only when lighter tiers fail and budget caps permit.

## 2. Source Quality Hierarchy

Weight evidence cleanly during both collection and synthesis:

- **Tier 1 (Authoritative Primary)**: Official product/API docs, standards bodies (ISO, W3C, IETF), national regulators & government portals (`.gov`, `.gov.uk`, `europa.eu`, official agencies), academic papers/RFCs, and first-party release blogs.
- **Tier 2 (High-Signal Technical / Trade)**: Independent reproducible benchmarks, credible law-firm compliance advisories citing statutory articles, and established engineering postmortems.
- **Tier 3 (Demote / Verify Elsewhere)**: Undated SEO listicles, affiliate "best X" roundups, AI-rewritten news farms, and anonymous forum claims. Never anchor critical decisions solely on Tier 3 pages.

## 3. Mandatory Citation Audit Checklist (Stage 4 Gate)

Run this audit pass after drafting and before emitting the final response:

1. **Verbatim URL presence**: Confirm every cited URL was returned by a search/fetch tool call in this session (zero memory-reconstructed URLs, zero `example.com` or shortened dead links).
2. **Claim-to-source alignment**: Spot-check every concrete number, version threshold, statutory article/annex number, effective date, isolation/concurrency rule, and quote against the fetched text of the exact source linked next to it. Never extrapolate exact statutory article/annex numbers or protocol isolation semantics from search snippets or table-of-contents titles alone — directly fetch the primary page or explicitly tag `[snippet-only]` and cap confidence at `Medium`.
3. **Recency & jurisdiction check**: Ensure UK vs EU vs US/CN rules are not conflated under one blanket summary, and mark effective dates (enacted vs proposed/draft).
4. **Honest scope disclosure**: If a target PDF or dynamic portal could not be fetched without violating access/CAPTCHA rules, explicitly list it in Section 5 (`Open Questions`, or Section 3/4 in Quick tier) rather than guessing its contents.
5. **Fetch-vs-snippet provenance tag**: Tag every entry in `Verified Sources` with `[Fetched]` or `[Snippet]` and its checked date so downstream readers see direct verification vs search-snippet reliance immediately.

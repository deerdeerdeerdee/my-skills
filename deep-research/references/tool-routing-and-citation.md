# Channel-Agnostic Tool Routing & Citation Audit

This skill is strictly backend-agnostic: discover and use whichever search and extraction tools exist in the active host without assuming specific commercial subscriptions or paid scraper keys.

## 1. Discovery & Tiered Execution Order

Inspect available tools at the start of Stage 2 and route by cost and fitness:

1. **Tier 0 — Local Unified Gateways & Zero-Cost Native Search**
   - Prefer any local unified search/fetch gateway MCP (such as `web-gateway` `web_search` / `web_fetch`), local CLI search pools, or built-in host search tools first.
   - Use direct static HTTP fetch / local HTML-to-Markdown clean normalizers (`web_fetch` / `curl` / Python fetch where permitted) for normal documentation and HTML tables.
- **Pagination budget discipline**: Count every offset/chunk fetch call against tier totals; fetch targeted sections or anchors instead of paging whole manuals.

2. **Tier 1 — Specialized Search MCPs (Intent-Matched)**
   - Semantic / similarity / engineering literature / company lookalikes -> semantic index search (`exa`) where mounted.
   - Cross-topic synthesis & regulatory overviews -> structured summary search (`tavily`) where mounted.
   - Domestic Chinese technical/supply queries -> CN-capable engines before English-centric ones.
3. **Tier 2 — Ephemeral Read-Only Interactive Browser**
   - Escalate to an isolated read-only browser session ONLY when static fetch returns a blank SPA shell (`#root`, `__NEXT_DATA__`), dynamic JS table, or soft browser check — and NEVER bypass CAPTCHAs or login walls.
4. **Tier 3 — Quota-Scarce / Metered Fallback Tools**
   - Reserve credit-capped heavy scrapers (`firecrawl_*`, paid per-call crawlers) strictly for stubborn JS/PDF extraction when Tiers 0–2 fail and budget permits. Routine keyword search must NOT hit scarce credit pools.

## 2. Source Quality Hierarchy

Weight evidence cleanly during both collection and synthesis:

- **Tier 1 (Authoritative Primary)**: Official product/API docs, standards bodies (ISO, W3C, IETF), national regulators & government portals (`.gov`, `.gov.uk`, `europa.eu`, official agencies), academic papers/RFCs, and first-party release blogs.
- **Tier 2 (High-Signal Technical / Trade)**: Independent reproducible benchmarks, credible law-firm compliance advisories citing statutory articles, and established engineering postmortems.
- **Tier 3 (Demote / Verify Elsewhere)**: Undated SEO listicles, affiliate "best X" roundups, AI-rewritten news farms, and anonymous forum claims. Never anchor critical decisions solely on Tier 3 pages.

## 3. Mandatory Citation Audit Checklist (Stage 4 Gate)

Run this audit pass after drafting and before emitting the final response:

1. **Verbatim URL presence**: Confirm every cited URL was returned by a search/fetch tool call in this session (zero memory-reconstructed URLs, zero `example.com` or shortened dead links).
2. **Claim-to-source alignment**: Spot-check every concrete number, version threshold, statutory article/annex number, effective date, isolation/concurrency rule, and quote against the fetched text of the exact source linked next to it. Never extrapolate exact statutory article/annex numbers (e.g., legal conformity vs obligation articles) or database/protocol isolation semantics from search snippets or table-of-contents titles alone — directly fetch the primary page or explicitly tag `[snippet-only]` and cap confidence at `Medium`.
3. **Recency & jurisdiction check**: Ensure UK vs EU vs US/CN rules are not conflated under one blanket summary, and mark effective dates (enacted vs proposed/draft).
4. **Honest scope disclosure**: If a target PDF or dynamic portal could not be fetched without violating access/CAPTCHA rules, explicitly list it in Section 5 (`Open Questions`, or Section 3/4 in Quick tier) rather than guessing its contents.
5. **Fetch-vs-snippet provenance tag**: Tag every entry in `Verified Sources` with `[Fetched]` or `[Snippet]` and its checked date so downstream readers see direct verification vs search-snippet reliance immediately.

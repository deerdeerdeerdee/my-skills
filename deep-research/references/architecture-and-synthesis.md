# Architecture Synthesis & Deliverable Templates

Design patterns synthesized from Anthropic's Multi-Agent Research System, LangChain `open_deep_research`, Stanford STORM, GPT Researcher, ByteDance DeerFlow, OpenAI Deep Research, and Gemini Deep Research.

## 1. STORM Perspective Matrix (Choose 3–5 Complementary Angles)

Selecting orthogonal perspectives upfront prevents single-query confirmation bias:

| Angle Archetype | Focus Question | Primary Targets |
|---|---|---|
| **1. Official Spec & Primary Rules** | What do authoritative docs, laws, RFCs, or release notes actually state? | Official docs, `.gov`, EU/ISO standards, changelogs |
| **2. Architecture / Mechanism** | How does it work under the hood (concurrency, storage, limits, latency)? | Engineering blogs, benchmarks, repo README/issues |
| **3. Practitioner & Real-World Usage** | What do production operators run into at scale after month 1? | Postmortems, issue trackers, case studies, compliance audits |
| **4. Economics & Operational TCO** | What are the hidden quota, token, maintenance, or vendor-lock costs? | Pricing tables, quota docs, self-host overhead analyses |
| **5. Contrarian & Failure Modes (Mandatory)** | When does this break, get rejected, violate rules, or fail silently? | Limitations pages, migration warnings, opposing viewpoints |

## 2. Compressed Worker Output Format

Workers return ONLY structured evidence notes to keep the coordinator context clean:

```markdown
### Angle: <Perspective Name>
- **Finding**: <Concise factual statement>
  - **Evidence**: "<Verbatim metric, date, threshold, or quote>"
  - **Source**: [<Source Title>](https://exact.observed.url) | Tier <1|2|3> | Date: <YYYY-MM or unknown>
  - **Confidence**: <High|Medium|Low>
- **Unresolved Gaps**: <Specific missing verification or conflicting figure, if any>
```

## 3. Deliverable Templates

### 3.1 Quick-Tier Compact Template (4 Sections, `<= 800` Prose Words)

State each fact once (zero cross-section repetition; exclude URLs and code fences from word count; hard ceiling `<= 900` prose words).

```markdown
# <Research Title>

> **Scope & Budget**: Tier Quick · <Domain/Jurisdiction> · Cutoff <YYYY-MM-DD>

## 1. Verdict & Confidence
- **Direct Answer**: <Clear decision/verdict in 1–2 sentences>
- **Confidence & Single Biggest Caveat**: <High|Medium|Low — core assumption or boundary>

## 2. Core Trade-Off Table
| Criterion / Dimension | Option A | Option B | Confidence & Primary Evidence |
|---|---|---|---|
| ... | ... | ... | High — [Source](url) |

## 3. Key Risks, Reversal Conditions & Recommended Path
- **Top Failure Mode / Mechanism Risk**: ...
- **Contradiction / Counter-Argument**: ...
- **When Verdict Reverses**: ...
- **Recommended Path**: <Concrete step-by-step coexistence or migration action>

## 4. Verified Sources
- [Title](url) — Tier <1|2|3> · `[Fetched]` or `[Snippet]` · Checked <YYYY-MM-DD>
```

### 3.2 Standard Report Template — Thorough / Exhaustive (6 Sections)

```markdown
# <Research Title>

> **Scope & Budget**: Tier `<Thorough|Exhaustive>` · Market/Jurisdiction `<...>` · Cutoff `<YYYY-MM-DD>`

## 1. Executive Summary
- Clear direct answer / verdict up front (3–5 tight bullets).
- Overall confidence & single biggest decision caveat.

## 2. Key Findings & Evidence Matrix
| Criterion / Question | Option A / Jurisdiction A | Option B / Jurisdiction B | Confidence & Primary Evidence |
|---|---|---|---|
| ... | ... | ... | High — [Source](url) |

## 3. Detailed Analysis by Perspective
Organized by substantive themes or decision dimensions (cite inline `[Label](url)` on every factual claim).

## 4. Contrarian Views, Risks & Limitations
- Explicit failure modes, opposing evidence, and side-by-side source contradictions.
- Conditions that would reverse the primary recommendation.

## 5. Open Questions & Actionable Next Steps
- Unverified edge cases or access-blocked checks remaining.
- Concrete verification experiment or phased decision steps (ordered).

## 6. Verified Sources
Grouped by Tier (`Tier 1 Primary`, `Tier 2 Engineering/Industry`, `Tier 3 Context`) with exact URLs, `[Fetched]` / `[Snippet]` tag, and checked dates.
```

## 4. Confidence & Contradiction Rubric

- **High**: Verified with `>= 1` **directly fetched** (`[Fetched]`) Tier 1/2 source (plus corroboration) observed in this session without material conflict; snippet-only claims on exact statutory article numbers or technical/isolation mechanics MUST be capped at **Medium**.
- **Medium**: Verified on `1` directly fetched Tier 1/2 source, snippet-only primary references, or `2` sources with minor version/regional differences explicitly noted.
- **Low**: Derived only from secondary commentary, stale (`> 18` months) pages on fast-moving topics, or partially blocked pages — flag visibly so downstream decisions treat it as provisional.

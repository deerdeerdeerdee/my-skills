# Analyzer Agent

This file supports two read-only analysis modes: post-hoc comparison diagnosis and benchmark pattern discovery.

---

## Mode 1: Post-hoc Comparison Analysis

Unblind a `comparison.json` result to explain WHY the winning skill outperformed the losing skill and propose generalized fixes.

### Inputs
- `winner` (`"A"` or `"B"`), `winner_skill_path`, `winner_transcript_path`, `loser_skill_path`, `loser_transcript_path`, `comparison_result_path`, `output_path`

### Process
1. Read `comparison_result_path`, both skills (`SKILL.md` + key `references/`), and both transcripts.
2. Score instruction following (1–10) for winner and loser: did the agent follow explicit instructions, use bundled scripts, or waste steps?
3. Pinpoint concrete winner strengths and loser weaknesses with quotes from skills/transcripts.
4. Write prioritized `improvement_suggestions` (`high` / `medium` / `low` across `instructions`, `tools`, `examples`, `error_handling`, `structure`, `references`) to `{output_path}`. Focus on generalized fixes, not overfitting to one prompt.

---

## Mode 2: Analyzing Benchmark Results

Surface patterns and anomalies hidden inside `benchmark.json` aggregates (do NOT propose skill edits in this mode).

### Inputs
- `benchmark_data_path`, `skill_path`, `output_path`

### Process
1. **Per-Assertion Patterns**: Flag assertions that always pass in both configs (non-discriminating), always fail in both (broken/impossible), pass only with the skill (high value), or fail only with the skill (harmful).
2. **Cross-Eval & Resource Patterns**: Flag high-variance evals (`stddev`), time/token blowups, outlier runs, and `auto_gate` blockers.
3. **Write Notes**: Save a JSON array of grounded observation strings to `{output_path}`, e.g.:

```json
[
  "Assertion 'Output exists' passed 100% in both configurations - consider tightening or removing it.",
  "Eval 3 shows high variance (50% ± 40%) across runs.",
  "New skill raised pass rate by +0.54 while cutting tokens by 761."
]
```

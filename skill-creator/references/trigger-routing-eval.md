# Cross-Agent Trigger-Routing Eval Protocol

Use this protocol for **L2 releases** or whenever a skill triggers too rarely (undertrigger) or hijacks unrelated prompts (overtrigger). It replaces OS-bound single-CLI shell harnesses with a pure routing simulation that works identically on Windows, macOS, and Linux across Antigravity, DSH, Claude Code, Codex, and Cursor.

## 1. Assemble the Visible Skill Catalog

Collect the real competing catalog (`name` + `description` only — never include `SKILL.md` bodies) from the target environment:
- Repository skills under `.agents/skills/*/SKILL.md` and `.claude/skills/*/SKILL.md` (deduplicated by `name`)
- Relevant user-global skills installed on the host

For the skill under test, evaluate candidate `<description>` variants one at a time inside that full catalog so false-trigger competition against sibling skills is realistic.

## 2. Build a 12–20 Query Eval Set

Create balanced, realistic user prompts (save as `routing_eval.json`):
- **6–10 `should_trigger: true` queries**:
  - Concrete context (paths, filenames, real workflow goals, casual phrasing or mixed CN/EN).
  - Include indirect queries where the user does not mention the skill name.
  - Include cases where this skill competes with a sibling skill and should win.
- **6–10 `should_trigger: false` near-miss queries**:
  - Share keywords or domain vocabulary with the skill, yet clearly belong to another sibling skill or direct single-step action (e.g., `<= 15` line typo edit that should NOT invoke `skill-creator`, or a general web search that should NOT trigger a browser skill).
  - Avoid trivially irrelevant negative prompts like `"write hello world"`.

Hold out ~30–40% as a validation split when iterating descriptions so changes do not overfit.

## 3. Independent Routing Simulation

Dispatch an independent read-only subagent (with NO editing tools and NO access to `SKILL.md` bodies) for each split/variant:
1. Provide ONLY the catalog (`name` + `description` list) and the shuffled query list (without `should_trigger` labels).
2. Instruct the router: *"For each query, pick which skill name(s) you would load before acting (or `NONE` if basic built-in tools handle it directly), and give a 1-sentence reason."*
3. For higher confidence on borderline cases, run `2–3` independent passes and take majority trigger rate (`>= 0.5`).

## 4. Score & Generalize

Compute:
- `precision = TP / (TP + FP)`
- `recall = TP / (TP + FN)`
- `f1 = 2 * precision * recall / (precision + recall)` (target **`F1 >= 0.90`** on held-out queries)

If `F1 < 0.90`:
- **False negatives (missed triggers)**: Broaden the intent/scenario phrasing in `description` so indirect tasks match naturally.
- **False positives (overtriggers)**: Add crisp negative exclusions ("Do NOT use for ...") naming the boundary or sibling alternative.
- Never paste specific test queries into `description`, and keep total length `<= 1024` characters without raw XML/HTML `<tag>` brackets.
- Re-run `knowledge-guard check-skill` after updating `description`.

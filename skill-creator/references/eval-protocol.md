# Behavioral Eval, Autonomous Gate & Escalation Protocol

## 1. Tier Sizing (`L1` vs `L2`)

Skip behavioral evals (`L0`) for micro-edits (`<= 15` lines of factual/typo updates that keep triggers and workflows unchanged) — run `knowledge-guard check-skill` only.

| Tier | When to Use | Cases & Runs | Extra Checks |
|---|---|---|---|
| **L1** | New project skill, workflow/routing refactor, or fixing a rule agents keep skipping | `2–3` realistic prompts × `1` run each (`new_skill` vs `old_skill` / `without_skill`), including `>= 1` regression guard | Static check + `auto_gate` |
| **L2** | Promoting a skill to `my-skills` for cross-repo release, or modifying `skill-creator` / `video-knowledge-ingest` / `knowledge-kit-bootstrap` | `3–4` prompts × `2–3` runs each (measure mean ± stddev) | Trigger-routing eval (`references/trigger-routing-eval.md`) + `ESCALATE_TO_HUMAN` release review |

## 2. Parallel Execution & Blind Grading

1. **Snapshot baseline first**: Copy the pre-edit skill directory to `<eval-dir>/skill-snapshot/` before modifying anything.
2. **Spawn in one turn**: Run `new_skill` and `baseline` (`old_skill` or `without_skill`) concurrently in separate subagents (when host allows) saving deliverables to:
   - `<eval-dir>/iteration-N/eval-<id>-<slug>/new_skill/run-1/outputs/`
   - `<eval-dir>/iteration-N/eval-<id>-<slug>/old_skill/run-1/outputs/` (or `without_skill/run-1/outputs/`)
   - Save each subagent's verbatim deliverable to `outputs/` without condensing or paraphrasing it so blind grading sees authentic outputs.
   - Keep `without_skill` baseline prompts free of excluded internal skill/script names where blind comparison is intended, instructing the baseline agent not to mention exclusion rules in its final answer.
3. **Record metrics immediately**: Capture `total_tokens` and `duration_ms` from each subagent notification (or Antigravity `transcript_full.jsonl` fields `created_at`, `output_tokens`, `type == "PLANNER_RESPONSE"`, snake-case `tool_calls`) into `timing.json`, and ensure `transcript.md` (and optional `metrics.json`) is saved cleanly. If `send_message` fails after a host restart while the final `PLANNER_RESPONSE` contains the complete deliverable, extract that deliverable directly instead of re-running the worker.
4. **Draft verifiable assertions while runs execute**: Save prompts + assertions to `eval_metadata.json` (`"critical": true` for hard redlines/constraints). Subjective style/design skills should rely on `agents/comparator.md` + `interactive` review instead of brittle assertions.
5. **Independent read-only Grader (dispatch sequentially)**: Dispatch a fresh read-only subagent **one at a time** (and likewise run trigger-routing router passes sequentially, not 3+ in parallel, to avoid upstream `HTTP 429 RESOURCE_EXHAUSTED` bursts) with [`../agents/grader.md`](../agents/grader.md) (passing only prompt, transcript, outputs, and assertions — never authoring rationale). Grader must write `grading.json` with `"reviewer": "readonly-subagent"`.
   - **Nested-subagent restriction fallback**: If the current agent itself is a subagent blocked from spawning children, do NOT self-grade. Write outputs + `eval_metadata.json`, then return **`SKILL_EVAL_PENDING_ROOT`** so the root agent dispatches independent grading.

## 3. Deterministic `auto_gate` Thresholds

Run `scripts/aggregate_benchmark.py` with `--iteration N --max-retries 2` (do not eyeball math):

- **`AUTO_PASS`** requires ALL of:
  1. `new_pass_rate >= baseline_pass_rate` (when baseline exists) AND `new_pass_rate >= 0.90`
  2. `critical_pass_rate == 1.00` (all assertions with `"critical": true` passed)
  3. `regressions == 0` (no eval scored lower than baseline)
  4. `token_ratio <= 1.50` relative to baseline, OR `pass_rate_delta >= +0.20`
  5. No forced escalation flag (`--force-escalate-reason` omitted)
- **`AUTO_RETRY`**: Gate fails AND `iteration < max_retries` (`2`) AND no regression/forced escalation blocks auto-retry → inspect failing evidence + transcript, generalize the fix, and run `iteration-(N+1)`.
- **`ESCALATE_TO_HUMAN`**: Triggered automatically when ANY of these holds:
  1. Fails after `2` auto-fix iterations (`iteration >= max_retries`);
  2. Ping-pong regression (fixing one eval degrades another vs baseline or previous iteration);
  3. Changes conflict with repository core rules (`AGENTS.md` / business redlines → pair with conflict decision card);
  4. Subjective skill quality cannot be decided reliably by objective assertions;
  5. **L2 release** (`my-skills` generic promotion or meta-skill self-modification).

## 4. Cleanup & Audit Trail

- Pass `--append-history <eval-root>/history.jsonl` and `--cleanup-on-pass` to `aggregate_benchmark.py`:
  - On `AUTO_PASS`: appends 1 compact JSON line to `history.jsonl` and deletes heavy `outputs/`, `transcript.md`, and `skill-snapshot/` artifacts inside that eval run directory while preserving `benchmark.json` / `benchmark.md` (or cleans the iteration directory per `--cleanup-on-pass`).
  - On `ESCALATE_TO_HUMAN`: preserves all artifacts and generates `<eval-dir>/iteration-N/review.html` via `scripts/generate_review.py --static`.

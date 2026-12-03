---
name: skill-creator
description: Create new skills, refactor or debug existing skills, run A/B behavioral benchmarks, test trigger-routing accuracy, and run autonomous quality gates across OS and agent hosts. Use when building a skill from scratch, upgrading workflows or rules into a skill, fixing rules agents keep ignoring, or preparing a generic skill for release. Do NOT use for tiny fact or typo edits (at most 15 lines) that do not change triggers or core workflows.
license: Apache-2.0
---

# Skill Creator

Build, test, and iteratively improve portable agent skills with measurable A/B evidence and minimal human interruption.

## 1. Execution Modes (`auto` vs `interactive`)

Choose mode from context:
- **`auto` (default for workflows, knowledge ingestion, and background/scheduled tasks)**: Execute statically + A/B benchmark + independent grading silently. Accept automatically on `AUTO_PASS`, self-fix up to `2` rounds on `AUTO_RETRY`, and stop to ask the user (with `--static` HTML) ONLY on `ESCALATE_TO_HUMAN`. Never block waiting for a browser server.
- **`interactive` (when the user asks to co-design or review outputs visually)**: Align test prompts with the user first, run A/B evaluations, open or generate the review HTML via `scripts/generate_review.py`, and iterate on `feedback.json`.

## 2. Cross-Agent Host Adaptation

Adapt execution mechanics to the current host without altering skill semantics:
1. **Parallel subagents available**: Launch `new_skill` and `baseline` (`old_skill` or `without_skill`) runs in the same turn, then dispatch an **independent read-only Grader** ([`agents/grader.md`](agents/grader.md)) isolated from authoring context.
2. **Nested-subagent restricted** (cannot spawn child agents): Never self-grade or declare `AUTO_PASS`. Save draft, eval cases, and execution outputs, then return **`SKILL_EVAL_PENDING_ROOT`** so the root session dispatches independent grading.
3. **Single-session / no subagents**: Run clean sequential task checks (loading only the target `SKILL.md` during the `new_skill` pass) and pass `knowledge-guard check-skill`. Mark generic/multi-repo releases for human spot-check.
4. **Background / headless scheduler**: Force `auto` mode. Never bind an interactive HTTP server; on `ESCALATE_TO_HUMAN`, write the `--static` HTML path and concise blockers to `.agent-scheduler/inbox/REVIEW_INBOX.md` (or the task report).

## 3. Workspace Hygiene & Cleanup

- **Inside a Git repository**: Store temporary runs under `.agents/.skill-evals/<skill-name>/<run-id>/` (auto-ignored by `.agents/*`, never pollute tracked directories).
- **Outside a Git repository**: Store temporary runs in an OS temp folder.
- **Snapshot before editing**: When updating an existing skill, copy the original folder to `<eval-dir>/skill-snapshot/` before modifying anything so `old_skill` runs stay fair.
- **Retention**: Pass `--append-history <eval-root>/history.jsonl` and `--cleanup-on-pass` to `aggregate_benchmark.py` so `AUTO_PASS` logs a 1-line summary and cleans heavy `outputs/`/`transcripts/`. Keep full artifacts on `ESCALATE_TO_HUMAN` or `interactive`.

## 4. Core Workflow

### Step 1: Capture Intent & Structure
Determine what the skill enables, when it should trigger (and near-miss boundaries where it should NOT trigger), expected outputs, and whether objective assertions apply. Follow [`references/writing-guide.md`](references/writing-guide.md):
- Keep `SKILL.md` concise (`<= 160` lines target, `<= 300` hard limit) and move deep material into `references/`.
- Write `description` as intent + boundaries (`20–1024` chars, zero raw XML/HTML `<tag>` angle brackets).
- Explain **why** rules matter instead of stacking all-caps `MUST/NEVER`; move repeated logic across runs into bundled `scripts/`.

### Step 2: Draft & Run Static Gate
Create or edit the skill, then run the deterministic static check immediately (must reach `ERROR = 0`):

```bash
knowledge-guard check-skill --path <skill-dir>
# Fallback without global CLI:
uv run <path-to-video-knowledge-ingest>/scripts/knowledge_guard.py check-skill --path <skill-dir>
```

If creating a project-owned skill under `.agents/skills/`, also run with `--repo-root . --strict-tracking` and add `!.agents/skills/<skill-name>/` to `.gitignore` when required.

### Step 3: Behavioral Eval & Grading
Follow [`references/eval-protocol.md`](references/eval-protocol.md) for tier sizing:
- **L1 (new project skill / workflow refactor / flaky-rule fix)**: `2–3` realistic prompts × `1` run each (`new_skill` vs `old_skill` or `without_skill`), including at least 1 regression guard.
- **L2 (generic `my-skills` release or meta-skill edit)**: `3–4` prompts × `2–3` runs each + cross-agent routing accuracy test ([`references/trigger-routing-eval.md`](references/trigger-routing-eval.md)).

Grade every run via [`agents/grader.md`](agents/grader.md) (flagging critical redlines with `"critical": true` in `evals.json` / `grading.json`). For subjective or close calls, optionally run [`agents/comparator.md`](agents/comparator.md) and [`agents/analyzer.md`](agents/analyzer.md). See [`references/schemas.md`](references/schemas.md) for JSON fields.

Aggregate metrics and compute the deterministic gate verdict (all scripts use `uv run` with Python `>= 3.12` and UTF-8):

```bash
uv run <this-skill>/scripts/aggregate_benchmark.py <eval-dir>/iteration-N \
  --skill-name <name> --iteration N --max-retries 2 \
  --append-history <eval-root>/history.jsonl --cleanup-on-pass
```

### Step 4: Act on Gate Verdict & Package
Check `auto_gate.verdict` in `benchmark.json`:
- **`AUTO_PASS`**: Apply the updated skill silently (or summarize 1 line in the final report: old → new pass rate, regressions = 0).
- **`AUTO_RETRY`**: Read failing `grading.json` evidence and transcripts, generalize the fix (never hardcode to test wording), and run `iteration-(N+1)`.
- **`ESCALATE_TO_HUMAN`** (or `interactive` mode): Generate a self-contained HTML review bundle and present it to the user:

```bash
uv run <this-skill>/scripts/generate_review.py <eval-dir>/iteration-N \
  --skill-name <name> --benchmark <eval-dir>/iteration-N/benchmark.json \
  --static <eval-dir>/iteration-N/review.html
```

Optional `.skill` archive distribution when requested:

```bash
uv run <this-skill>/scripts/package_skill.py <skill-dir> [output-dir]
```

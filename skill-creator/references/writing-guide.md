# Skill Writing Guide

Use these rules when drafting or refactoring any `SKILL.md` across repositories and models.

## 1. Anatomy & Progressive Disclosure

```text
skill-name/
├── SKILL.md           # Required: YAML frontmatter + lean decision shell (<=160 lines target, <=300 hard cap)
├── agents/            # Optional: openai.yaml + subagent role prompts (grader.md, etc.)
├── references/        # Optional: deep specs loaded only when needed (add TOC if >300 lines)
├── scripts/           # Optional: PEP 723 uv run Python >=3.12 tools (UTF-8, --help, --json)
└── assets/            # Optional: templates, icons, schemas
```

Three-tier context budget:
1. **Metadata (`name` + `description`)**: Always loaded (~100 words). Keep concise and high-signal.
2. **`SKILL.md` body**: Loaded when triggered. Target `<= 160` lines (never exceed `300`).
3. **Bundled `references/` & `scripts/`**: Loaded or executed only on demand.

If a skill spans multiple domains or backends, keep `SKILL.md` as a router and split domain details into `references/<variant>.md`.

## 2. Writing High-Signal `description` Fields

`description` is the primary trigger router across Antigravity, DSH, Claude Code, Codex, and Cursor:
- **Length & hygiene**: `20–1024` characters, zero raw XML/HTML angle brackets (`<tag>`, whereas operators like `>=`, `<=`, `->` are allowed), no machine-local paths.
- **Lead with user intent + triggers**: State what the skill produces and the concrete cues/contexts that warrant loading it, including indirect phrasings when the user does not name the skill.
- **State negative boundaries**: Explicitly list adjacent tasks where another skill or direct tool is preferred so near-miss queries do not false-trigger.
- **Keep it general, not overfit**: Describe intent categories rather than pasting specific test prompts.

## 3. Style for Both Frontier and Fast Models

- **Explain the *why***: Replace walls of all-caps `MUST`/`NEVER` with concrete reasons and consequences so smaller and frontier models alike generalize reliably.
- **Imperative, plain language**: One step per instruction; avoid internal jargon or multi-topic run-on sentences. Follow the target repository's native language and terminology.
- **Explicit output & example formats**: When structure matters, provide a concrete template or 1–2 short input/output examples.
- **Extract repeated scripts**: If test runs keep writing similar helper scripts (parsers, validators, exporters), move one tested PEP 723 script into `scripts/` and point to its `--help` / `--json` contract.
- **Verify documented CLIs & guards against live source**: Whenever a skill documents repo CLI subcommands, flags, enum literals, or validation redlines, check the current script source (`argparse` / `--help` / validator checks) directly in that edit turn—never cite CLI names or validation behavior from pre-compaction memory.
- **Safety & lack of surprise**: Never embed malware, exploit code, credential bypasses, or undocumented side effects.

## 4. Generalizing From Eval Feedback

- Never patch a skill just to pass one phrasing in a test case; diagnose the root ambiguity in the workflow.
- Read execution **transcripts**, not only final outputs: cut steps or prose where the model wastes tokens without improving quality.
- Before finalizing, confirm every relative markdown link exists and `knowledge-guard check-skill` returns `ERROR = 0`.

# Headless Prompt Assembly & Dual-Stage Orchestration Guide

## Static-First, Dynamic-Last Assembly (`prompt_builder.py`)

Every agent step prompt is assembled in a fixed 6-part order so the prefix stays byte-identical across runs and maximizes prompt cache hits:

1. **Static Business Prompt** (from `.agent-scheduler/prompts/*.md` or `--prompt-file`)
2. **Optional Preloaded Skills** (`preload_skills`, YAML frontmatter stripped)
3. **Tier Execution Style Hint** (`tiers.<name>.prompt_hint`)
4. **Universal Headless Discipline** (no interactive questions, must write `OUTPUT_PATH`, pause cleanly with `{"status":"NEEDS_HUMAN"}` on login/2FA/CAPTCHA)
5. **Dynamic Runtime Context** (UTC timestamp, project timezone, `CWD`, `OUTPUT_PATH`, `ARTIFACTS_DIR`, `INPUT_PATH`, `precheck` vars)
6. **Verification Correction Tail** (appended only when `verify` fails and triggers a retry)

## Balancing Strict vs. High-IQ Models via `prompt_hint`

Never hardcode model pricing or behavioral biases inside scheduler code. Instead, express execution discipline per tier in `<repo>/.agent-scheduler/scheduler.yaml`:

- **High-volume / lower-cost tier (`bulk`)**: Use a tight checklist `prompt_hint` (explicit steps, forbidden omissions, strict output JSON keys) and pair with a deterministic `verify` script (`retry_on_fail: 1`).
- **High-IQ / decision & review tier (`pro`)**: Use an open, critical-thinking `prompt_hint` (first-principles audit, challenge weak assumptions, flag missing evidence) and run on clean evidence packets produced by Stage 1.

## Inter-Stage Feedback Instead of Mid-Process Injection

Headless CLIs execute closed turns. Achieve higher reliability and cache efficiency through three clean feedback hooks:
1. **Pre-Run Injection**: `shell` precheck outputs `{"action":"run","vars":{...},"context_md":"...","input":{...}}`.
2. **Verify-Retry-Escalate**: `shell` verify outputs `{"ok":false,"errors":[...]}` to append exact failures at the prompt tail for 1 retry, then escalate to `escalate_tier` if configured.
3. **Cross-Agent Blind Review**: Add a `kind: review` step with `forbid_agent: "$prev.agent"` and a stronger `tier`.

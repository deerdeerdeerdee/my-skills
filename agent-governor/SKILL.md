---
name: agent-governor
description: >-
  Cross-repo, cross-host agent capability governance CLI (`agent-governor` /
  `agov`) providing zero-copy capability graph compilation, 0-Token intent
  routing and discovery (`agov find`), fail-closed SQLite Receipt Gates
  (`agov receipt`), thin 4-host lifecycle hook and plugin adapters for
  Antigravity, Claude Code, Codex, and DeepSeek Harness (`agov hook`,
  `agov sync`, `agov sync-dsh`), anti-drift auditing (`agov audit`), and
  usage/miss telemetry (`agov telemetry`). Use when onboarding a repository to
  capability governance, finding an existing project script/skill/card before
  writing ad-hoc code, issuing or verifying Class A gate receipts, syncing host
  hooks across machines, or auditing capability drift and zero-hit tools. Do
  NOT use for scheduling background cron jobs (use `multi-agent-scheduler`),
  browser routing (use `agent-hands`), or web scraping (use `agent-web-gateway`).
---

# Agent Governor (`agov`)

A host-agnostic capability control plane separating **deterministic enforcement (Class A)**, **0-Token contextual push (Class B)**, and **low-friction on-demand discovery (Class C)** across interactive, headed, headless, and background agents.

## 10 Core Verbs (Always `--json`)

```bash
# 1. Onboard any new repository (scaffolds .agent-governor/governor.yaml + portable .agents/hooks.json)
agov init --repo . --id my-project --json

# 2. Recompile index, render repo-scoped .agents/.claude/.codex hooks, and check parity
agov sync --repo . --json

# 2b. Mount the zero-dependency DSH Cordis plugin across headless/web/desktop via official CLI
agov sync-dsh --json

# 3. Audit 4-host CLIs, hooks (agy/claude/codex/dsh), external tools, index health, and receipt DB
agov doctor --repo . --json

# 4. Find existing scripts, skills, playbook cards, or external CLIs BEFORE writing ad-hoc code
agov find "<what I am about to do>" --repo . --top 5 --json

# 5. Run deterministic context routing (used by hooks and background pipelines)
agov route --mode session_start --repo . --json
agov route --mode turn_intent --text "<user message>" --repo . --json
agov route --mode path_trigger --path "<repo/rel/path>" --operation read --repo . --json
agov route --mode task_prefetch --domain "<domain>" --workspace-mode isolated --repo . --json

# 6. Issue, verify, inspect, or prune fail-closed Class A receipts
agov receipt issue --repo . --kind <gate_kind> --subject <key> --content-hash <sha256> --issuer <script> --ttl-hours 72 --json
agov receipt verify --repo . --rule <rule_id> --subject <key> --content-hash <sha256> --json
agov receipt list --repo . --json
agov receipt gc --repo . --json

# 7. Validate registry governance fields, dangling gate refs, CLI commands, and routing evals
agov audit --repo . --json

# 8. Inspect usage frequency, intercepted misses, zero-hit stale assets, and repeating ephemeral scripts
agov telemetry report --repo . --days 30 --json
```

## Standard Operating Rules

1. **Search before DIY**: Whenever unsure whether a repo already has a script, skill, playbook card, or CLI for a task—and before writing any temporary `.py` scraper/helper—run `agov find "<intent>" --repo . --json` first.
2. **Never bypass Class A Receipt Gates**: If a downstream command blocks with `gate_blocked` and returns `next_command`, run the exact upstream verification command instead of inventing workarounds. CLI self-overrides are disabled by default; reserve `AGOV_EMERGENCY_OVERRIDE` strictly for explicit out-of-band human-authorized emergencies.
3. **Keep metadata co-located (Zero Dual-Write)**: Maintain script governance fields (`enforcement`, `intent_tags`, `replaces_diy`, `canonical_cmd`, `preconditions`) directly in the repo's single script registry and skill/card YAML frontmatters; run `agov audit --repo . --json` after adding, renaming, or retiring any tool.
4. **Shadow-Before-Enforce rollout**: When introducing a new Class A gate to an active repo, start with `mode: warn_only` in `.agent-governor/governor.yaml`, inspect `capability-misses.jsonl` for 3–7 days to close hidden legitimate paths, then switch to `mode: enforce`.
5. **Cross-machine portability & zero cross-project interference**: Commit `.agent-governor/governor.yaml` and path-free `.agents/hooks.json` in Git; keep compiled index caches, receipts, telemetry logs, and rendered `.claude/settings.json` / `.codex/hooks.json` out of Git and rebuild them on any machine via `agov sync --repo . --json`. Never pollute global `~/.codex/hooks.json`; for DSH, install `adapters/dsh` (`dsh-agov-guard`) via `agov sync-dsh --json` (which runs `dsh plugin --profile <name> add`) so ungoverned repositories short-circuit in memory (`< 0.01ms`, zero subprocesses).

## v2 Configuration Blocks (Backward-Compatible with `schema_version: 1`)

- **`bypass_guards[].scope`**: Optional list (`["command"]` by default; supports `"command"` and `"file_content"`). Command guards scan both per-segment and full comment-stripped multiline scripts (`re.DOTALL`, catching here-strings and inline interpreters). File-content guards scan code/script writes (`write_file`/`edit_file`/`Write`/`Edit`/`apply_patch`) outside `allow_paths` while skipping documentation extensions by default.
- **`diy_guard`**: Gates temporary script creation (`enabled`, `mode: off|warn_only|deny`, `target_globs`, `extensions`, `allow_ephemeral_globs`, `require_agov_find_in_turn`, `enforce_ephemeral_subdir`, `top_k`). When an agent attempts to write a matching script before running `agov find`, `PreToolUse` runs a 0-Token lookup and denies with Top-K existing tools; after `agov find`, writes to `allow_ephemeral_globs` pass immediately.
- **`routing.concept_aliases`**: 0-Token colloquial synonym expansion applied before `route_turn_intent` and `agov find` (accepts `canonical: [alias1, alias2]`, `alias: canonical`, or a list of `{canonical, aliases}` mappings).
- **`routing.path_triggers`**: Mid-trajectory file read/write triggers (`id`, `domain`, optional `route_id`, `patterns` glob/regex, optional `operations: [read, write]`, `hint`, `boost_ids`, `max_bytes <= 400`) with per-session deduplication across `PreInvocation`, `PreToolUse`, and `PostToolUse`.
- **Dual-Sensor 4-State Telemetry (`agov telemetry report --json`)**: Combines runtime usage logs with static reachability from `.agent-scheduler/scheduler.yaml` (configurable via `telemetry.scheduler_config`) and Python AST `import`/`subprocess` graphs under `scripts/` to classify capabilities into `ACTIVE_DIRECT`, `ACTIVE_EMBEDDED` (with `embedded_by` and `suggest_hide_from_agent_menu`), `DORMANT_STAGE`, and `TRUE_ZERO_HIT`.

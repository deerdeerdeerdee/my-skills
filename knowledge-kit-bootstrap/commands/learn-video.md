---
description: Triage, inspect, cross-calibrate, and organically integrate a video, creator, or primary text into the current repository.
---

Load `video-knowledge-ingest` and `video2agent-cli` to process `$ARGUMENTS`:

1. Read this repository's `README.md`, `AGENTS.md`, project skills (`.agents/skills/`), and native check scripts first.
2. List metadata via `video2agent --json` (zero download), filter out seen/rejected IDs via `knowledge-guard triage-ledger --action filter` (or `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py triage-ledger --action filter`), record skipped items, and serially `ingest` approved videos.
3. Keep a strict L1/L2/L3 split: for every approved and learned video, generate a Git-tracked illustrated source doc under repo-root `视频学习/<platform-creator-or-topic>/<video_id>-<short-title>.md` + `assets/<video_id>/` (indexed in `视频学习/README.md`, following `video-knowledge-ingest`'s `references/source-doc.md` as L2 human review + cross-machine on-demand cache, excluded from default L1 context; split `>= 8`-video batches across 4–6-video parallel subagents).
4. Keep only real practical insights in L1 execution docs/skills, verify policy/legal/statistical claims against primary texts (`[TEXT <ID> § ... @ YYYY-MM-DD]`), and write in the repo's own plain language (zero methodology jargon).
5. If findings clash with existing repo rules, stop and present a 5-part decision card for user choice (never silently overwrite). Otherwise update docs, execution skills, and native checks; ensure new project-owned skills in `.agents/skills/` are `.gitignore`-allowlisted (or promoted to `my-skills` if reusable), verify 1-hop reachability, and run `check-anchors --path 视频学习 --ledger .agents/.video-triage-ledger.json --strict-coverage`, `check-skill --path .agents/skills --repo-root .`, and native repo checks.
6. End every learning pass by auditing live project status/queues and the active execution stack (`prompts/`, project `SKILL.md`s, and scripts), reporting all **4 buckets** (**Already Applied** / **Gap Fixes & Low-Cost Experiments** / **Staged for Trigger** / **Owner Sign-Off Needed** — never archive-only closure), verifying via `knowledge-guard check-handoff --report <review-doc> --repo-root . --strict`, and `/compact`ing or starting a fresh session before heavy execution.

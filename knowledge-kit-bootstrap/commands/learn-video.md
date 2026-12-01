---
description: Triage, inspect, cross-calibrate, and organically integrate a video, creator, or primary text into the current repository.
---

Load `video-knowledge-ingest` and `video2agent-cli` to process `$ARGUMENTS`:

1. Read this repository's `README.md`, `AGENTS.md`, project skills (`.agents/skills/`), and native check scripts first.
2. List metadata via `video2agent --json` (zero download), filter out seen/rejected IDs via `knowledge_guard.py triage-ledger --action filter`, record skipped items, and serially `ingest` approved videos.
3. For every approved and learned video, generate a Git-tracked illustrated source doc for human reading under `<topic>/源文档/` + `assets/<video_id>/` (following `video-knowledge-ingest`'s `references/source-doc.md`, kept out of default Agent execution context).
4. Keep only real practical insights in execution docs/skills, verify policy/legal/statistical claims against primary texts (`[TEXT <ID> § ... @ YYYY-MM-DD]`), and write in the repo's own plain language (zero methodology jargon).
5. If findings clash with existing repo rules, stop and present a 5-part decision card for user choice (never silently overwrite). Otherwise update both docs AND matching execution skills/native checks, verify 1-hop reachability, and run `check-anchors` + native repo checks.
6. End every learning pass by mapping takeaways onto the repository's live status and queues: separate **Immediate Actions** (executable now) from **Deferred Reserve** (for later milestones), record immediate priorities in the active plan if applicable, and `/compact` or start a fresh session before heavy execution.

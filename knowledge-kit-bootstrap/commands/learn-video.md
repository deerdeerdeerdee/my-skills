---
description: Triage, inspect, cross-calibrate, and organically integrate a video, creator, or primary text into the current repository.
---

Load `video-knowledge-ingest` and `video2agent-cli` to process `$ARGUMENTS`:

1. Read this repository's `README.md`, `AGENTS.md`, project skills (`.agents/skills/`), and native check scripts first.
2. List metadata via `video2agent --json` (zero download), filter out seen/rejected IDs via `knowledge_guard.py triage-ledger --action filter`, record skipped items, and serially `ingest` approved videos.
3. Keep only real practical insights, verify policy/legal/statistical claims against primary texts (`[TEXT <ID> § ... @ YYYY-MM-DD]`), and write in the repo's own plain language (zero methodology jargon).
4. If findings clash with existing repo rules, stop and present a 5-part decision card for user choice (never silently overwrite). Otherwise update both docs AND matching execution skills/native checks, verify 1-hop reachability, run `check-anchors` + native repo checks, and `/compact` or start a fresh session before heavy execution.

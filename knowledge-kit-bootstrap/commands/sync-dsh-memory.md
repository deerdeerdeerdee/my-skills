---
description: Inspect DSH local insights safely (never shards/) and promote durable cross-Agent rules into tracked repo files.
---

Sync durable insights from `.dsh-project-memory/insights.json` into tracked repository assets without polluting context:

1. Run `knowledge-guard inspect-dsh-memory --root .` (or fallback `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py inspect-dsh-memory --root .`; strictly NEVER read `.dsh-project-memory/shards/`, `vectors.json`, or `*.jsonl`).
2. Review only items marked `candidate_for_promotion` (plus any explicit target `$ARGUMENTS`).
3. Merge truly durable operational, compliance, or workflow rules into existing repo docs, `.agents/skills/`, or `AGENTS.md`; ignore temporary scratch habits.
4. Run `knowledge-guard check-anchors --path .` (or `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py check-anchors --path .`) after editing.

---
description: Idempotently wire the current repository for video & primary-text knowledge engineering without creating blank directories.
---

Follow `knowledge-kit-bootstrap` for the current repository:

1. Run `knowledge-guard setup-repo --root .` (or fallback `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py setup-repo --root .`; pass `--dry-run` first if the user wants to preview diffs).
2. Review any missing host tools reported by `doctor`, and keep existing repository directories untouched (never create preset empty domain folders).
3. Optional user args: $ARGUMENTS

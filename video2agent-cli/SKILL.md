---
name: video2agent-cli
description: Operate the local `video2agent` CLI (`v2a`, v0.8.0+) with `--json` to discover, preview, triage, ingest (including burned-in hardsub OCR), transcribe, run on-demand OCR, extract keyframes, inspect UI motion/events, compare videos, and retrieve timestamped evidence from YouTube, Bilibili, Douyin, or local video files. Use in terminal/IDE agents without a native Video2Agent plugin or MCP server whenever the user shares a video URL/ID, creator profile (including Bilibili UID or space URL), playlist, or local recording. When the host already provides a native `video2agent` tool (e.g., DeepSeek Harness) or MCP tools, defer normal tasks there and use this skill only for CLI-only ops (`stats`, `gc`, `frames --out`, `models`, `doctor`). Do NOT use for full multi-video repo knowledge distillation into Markdown docs (use video-knowledge-ingest) or non-video web research (use deep-research).
---

# Video2Agent CLI

Operate the local `video2agent` (`v2a`) Python CLI directly with `--json` via shell commands so Antigravity, Codex, Claude Code, or any terminal agent shares the exact same video index (`~/.video2agent`) and ASR/OCR engine as DeepSeek Harness — without needing the DSH desktop host running.

## Host Routing

If the current host already provides a native `video2agent` tool (e.g. DeepSeek Harness plugin) or connected Video2Agent MCP tools (`video_discover`, `video_ingest`, `video_search`, etc.), prefer those native/MCP tools for normal video tasks. They share the exact same `~/.video2agent` library while serializing ingests through an internal queue, guarding engine updates, and rendering inline frame cards directly in chat (in DSH, use `find(scope:"library", query:"<term>")` for in-library full-text search rather than shelling out to `search`).

Use this shell CLI skill only when:
- running in a host without the plugin or Video2Agent MCP server (e.g. Antigravity, Codex, Claude Code CLI), or
- running CLI-only operations not exposed by the host tool: cache inspection/cleanup (`stats`, `gc`), exporting verified keyframes directly to a repository file path for Markdown source docs (`frames --out <path>`), direct `models` CLI maintenance, or diagnosing plugin/environment issues (`doctor --json`).

**Queue safety**: Never run a shell `video2agent ingest` while a host plugin ingest or engine update is active, because bypassing the plugin queue races writes to `~/.video2agent` media cache and `library.db`.

### DSH 0.8 actions

- Bilibili uploads: use `find(creator:"<UID or space URL>")`. Pass only the same creator and returned `next_cursor` as `cursor` for subsequent pages. Keep keyword and date filters local. Stop on completion, blocked access, missing or repeated cursor, or the requested count. Report partial coverage and preserve the cursor for resumption. Listing alone never warrants ingest.
- One indexed video: use `read(video_id:"<id>", queries:["term1","term2"])` for up to eight distinct terms. Retry only `unsearched_queries` in smaller batches. Check timestamps and frames before citing a match. Use `find(scope:"library", query:"<term>")` across videos.
- Local video preview (0.8.2+): pass an absolute local path as `video_id` to `frames` without ingesting first; omit times for a 10-frame overview (`count` 2–16) or pass `at`/`start`/`end` (ranges/time lists auto-sheet unless `sheet:false`), then reuse the returned `video_id`.

## Cross-OS Setup & Pre-flight

`video2agent` is an Apache-2.0 Python CLI (`Harm0ny-AI/Video2Agent`, `v0.8.0+`). Install or upgrade official releases on **Windows / macOS / Linux**:

- **Install FFmpeg + CLI**: install FFmpeg (`winget install Gyan.FFmpeg` / `brew install ffmpeg` / `sudo apt install -y ffmpeg`), then `uv tool install --with "av<17" "video2agent[asr,fast-asr,ocr,browser]>=0.8.0"` (`fast-asr` adds 4-tier `sherpa-onnx` local ASR with `sensevoice` ~229 MB default, `parakeet-v3`, `whisper-turbo`, `firered-asr`; `asr` + `av<17` preserves `faster-whisper` compatibility; `0.6.0+` also bundles built-in `lite_ocr` PP-OCRv4 + burned-in subtitle OCR `hardsub_ocr` via `onnxruntime`, and `yt-dlp[default]` with automatic Node JS challenge fallback)
- **Sync CLI updates safely**: before running `uv tool upgrade video2agent` on Windows, stop any background local ASR sidecar holding `<v2a-tool-scripts>/pythonw.exe` to avoid file-lock errors, then restart it after `video2agent doctor --json` passes. For `main` builds: `uv tool install --python 3.12 --with "av<17" "video2agent[asr,fast-asr,ocr,browser] @ https://github.com/Harm0ny-AI/Video2Agent/archive/refs/heads/main.zip" --force`.
- **Sync DSH profiles**: if DeepSeek Harness is installed, update every profile (`desktop`, `headless`, `web`) with `dsh plugin --profile <name> add dsh-video2agent@latest` (or explicit `@<version>` within 24h of a release so pnpm updates `minimumReleaseAgeExclude` instead of staying on the prior version), rather than clicking DSH's pip engine-upgrade button (which bypasses `uv` and may drop `av<17`).
- **Optional / Settings UI**: `video2agent models setup`, `video2agent ui --no-open`, `video2agent biliauth`, `video2agent douyin login` (persists session under `~/.video2agent/browser-profiles/douyin`)

Check readiness anytime with `video2agent doctor --json`. If local ASR fallback fails with `E_ASR: Local speech recognition failed.` while PyAV `>=17` is installed, pin `av<17` in the tool venv (`uv pip install --python <v2a-python> "av<17"`).

In Windows PowerShell 5.1, set UTF-8 encoding before capturing or parsing stdout:

```powershell
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
```

## Core CLI Subcommands (`--json`)

| Stage | Command | Key Flags | Purpose |
|---|---|---|---|
| **Discover / Resolve** | `video2agent discover "<query>" --json` | `--platform {auto,all,bilibili,douyin,youtube,youtube_bilibili}`, `--uploader`, `--after`, `--before`, `--limit`, `--cookies`, `--no-covers` | Search YouTube/Bilibili/Douyin candidates without downloading |
| | `video2agent discover --creator "<UID or space URL>" --limit 20 --no-covers --json` | Repeat with `--cursor "<next_cursor>"` for the same creator | Bilibili uploads only. Apply the DSH stopping rules above and deduplicate BV IDs across pages. |
| | `video2agent resolve "<url>" --json` | `--community`, `--playlist` | Preview title/cover/duration, chapters, Bilibili parts/collections, YouTube playlists, and optional top comments/danmaku without downloading |
| | `video2agent douyin videos --url "<url-or-sec_uid>" --json` | `--tab {works,likes,favorites}`, `--limit` | List creator's Douyin works for pre-ingest triage |
| | `video2agent account <action> --json` | `status`, `folders`, `favorites`, `history`, `--folder`, `--limit` | Read Bilibili account library |
| **Ingest (Serial Only)** | `video2agent ingest "<source>" --json` | `--profile {auto,fast,standard,deep,source_only}`, `--media {auto,lazy,full}`, `--cookies`, `--language`, `--collection`, `--detach` / `--bg`, `--wait` | Download/index one video at a time (**never run concurrent ingests**; `0.6.0+` lets captioned clips finish without waiting behind long uncaptioned jobs and reads burned-in subtitles via `VIDEO2AGENT_HARDSUB_OCR=auto\|always\|off`) |
| | `video2agent jobs --json` | `--id`, `--wait`, `--wait-for {ready,transcript}` | Check or wait for detached ingest jobs |
| **Read & Search** | `video2agent list --json` | `--limit` | List already indexed videos in `~/.video2agent` |
| | `video2agent overview <video_id> --json` | `--state` | Metadata, chapters, segment/OCR counts, capabilities (`--state` checks indexed evidence, media availability, and FPS without fetching or decoding media; DSH: `outline(detail="state")`) |
| | `video2agent digest <video_id> --compact --json` | `--max-chars`, `--max-ocr`, `--frames` | Compact transcript + OCR + contact-sheet digest |
| | `video2agent transcript <video_id> --compact --json` | `--start`, `--end`, `--max-chars` | Read timestamped transcript (`next_start_ms` paginates) |
| | `video2agent search "<query>" --json` | `--video`, `--modalities transcript,ocr`, `--queries q1 q2`, `--compact` | Search inside indexed videos with synonym variants (0.8.2+ matches phrases split across adjacent cues and includes `end_timecode` in `--compact`) |
| | `video2agent compare <id1> <id2> --compact --json` | `--aspects a,b`, `--per-video`, `--max-chars` | Compare 2–10 videos side-by-side |
| **Evidence & Visuals** | `video2agent evidence <video_id> --at <time> --json` | `--images 0\|1\|2`, `--max-images`, `--detail {overview,read,zoom}`, `--ocr-tiles` | Retrieve exact transcript + on-demand OCR + frame(s) at timestamp |
| | `video2agent ocr-window <video_id> --start <s> --end <e> --json` | `--fps 1..4`, `--max 1..15`, `--tiles` | Dense OCR across a changing-text window (slides, tables, UI) |
| | `video2agent frames <video_id_or_path> --json` | `--at`, `--start`, `--end`, `--count`, `--sheet` / `--no-sheet`, `--windows`, `--crop`, `--out` | Extract exact frame or labelled montage sheet (0.8.2+: pass an absolute local video path directly without ingesting; omit times for a whole-video overview, auto-sheets local ranges/time lists) |
| | `video2agent map <video_id> --json` | `--types`, `--start`, `--end`, `--limit` | Visual segment map |
| | `video2agent candidates <video_id> --json` | `--query`, `--limit`, `--images` | Candidate shots for a query |
| | `video2agent perceive <video_id> --brief --json` | `--start`, `--end`, `--fps`, `--roi x,y,w,h`, `--events`, `--track x,y`, `--compare <VID_B>` | Motion/cut/change numeric map (>10m requires window); `--events` inspects brief visual peaks + sound onsets within 8s (optional `--track x,y` point follow, single video only); `moments[].crop` feeds `frames --crop`; `--roi` focuses small UI regions; `--compare` diffs before/after recordings |
| **Cache & Models** | `video2agent models <action> --json` | `status`, `setup`, `select`, `download`, `uninstall`, `select-ocr`, `uninstall-ocr`, `--model` | One-step local ASR setup/management (`fast-asr` + legacy Whisper) and OCR model config |
| | `video2agent cloud <action> --json` | `status`, `test`, `set`, `clear-key` (or `video2agent.cloud` Python API) | Inspect/configure SiliconFlow or local `http://127.0.0.1` OpenAI-compatible ASR endpoints |
| | `video2agent stats --json` | — | Inspect local `~/.video2agent` storage usage and counts |
| | `video2agent gc --json` | `--sources --older-than-days 30 --max-gb 15`, `--purge`, `--dry-run` | Free cached video media (keeping index); pass explicit `--sources --older-than-days --max-gb` with `--dry-run` first (since `--auto` may use built-in `7d/20GB` defaults instead of `config.json`) |

## Operating Rules

1. **Triage before bulk ingest**: When given a creator URL, collection, playlist, or single video link, preview metadata first (Bilibili `discover --creator`, `douyin videos`, `discover`, or `resolve "<url>" --community --playlist --json`), deduct already-indexed items (`list`), filter out irrelevant/out-of-scope videos, and only `ingest` selected items one by one — zero-download preview avoids wasting time and context on off-topic episodes.
2. **Short vs. long video reading**:
   - Clips under ~6 minutes: call `video2agent transcript <id> --compact --json` directly.
   - Longer videos: call `video2agent digest <id> --compact --json` first, then paginate `transcript` with `--start` / `--end` or search with `--queries`.
   - Partial captions & gaps (0.8.3+): watch for `PARTIAL_CAPTIONS_RETAINED` warnings when captions cover `<35%`; treat `TRANSCRIPT_EMPTY_RANGE` as missing caption/transcript text, never as proof of silence—widen the range or inspect frames.
3. **`ingest` does NOT run full-video frame OCR**: On-screen text outside burned-in subtitle bands (`hardsub_ocr`) is read on demand unless `ocr-index` / `ocr-window` is used. Whenever a video shows tables, slides, chat logs, or UI screens, explicitly inspect with `evidence --at <t> --json` or `ocr-window --start <s> --end <e> --json`.
4. **Read frames visually when needed**: Use `frames <id> --at <t> --out <scratch_path>` (or `--sheet`) and view the exported image with `read_file` if OCR confidence is low (`OCR_LOW_CONFIDENCE`).
5. **Respect ASR noise**: Preserve raw ASR quotes in evidence notes and normalize proper nouns/brand names separately so speech errors and ASR mishearings stay distinguishable.
6. **Never fabricate on error**: If any command outputs `{"ok": false, "error": ...}` or fails login/anti-bot checks, report the exact `code`, `message`, and `remedy` and stop. Never bypass login/CAPTCHA gates.
7. **Knowledge distillation handoff**: When the user asks to retain video experience for future agent tasks, combine with `video-knowledge-ingest` (filter via `triage-ledger` → `ingest` → verify primary texts → write in repo's plain language & update execution skills → `knowledge-guard` or `uv run .agents/skills/video-knowledge-ingest/scripts/knowledge_guard.py` fallback + native repo checks).
8. **Local custom ASR sidecar & timed provider switchover**: When migrating off a paid cloud ASR provider without sacrificing punctuation/mixed-language quality, keep built-in `sensevoice` selected as local auto-fallback and deploy a lightweight `127.0.0.1` OpenAI-compatible endpoint reusing `video2agent`'s bundled `sherpa-onnx` runtime (`OfflineRecognizer.from_qwen3_asr`) rather than a heavy PyTorch/CUDA venv; see [references/local-asr-server.md](references/local-asr-server.md).

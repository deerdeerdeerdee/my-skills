"""Free neural TTS narration (edge-tts) with optional SRT caption export and OpenAI TTS fallback."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from media_forge_pkg.qa import ffprobe_info

VOICE_PRESETS: dict[str, str] = {
    "en-us-male": "en-US-AndrewNeural",
    "en-us-female": "en-US-AvaNeural",
    "en-gb-male": "en-GB-RyanNeural",
    "en-gb-female": "en-GB-SoniaNeural",
    "zh-cn-male": "zh-CN-YunxiNeural",
    "zh-cn-female": "zh-CN-XiaoxiaoNeural",
}


def resolve_voice(voice_or_preset: str) -> str:
    return VOICE_PRESETS.get(voice_or_preset.lower(), voice_or_preset)


def _fmt_srt_ts(offset_100ns: int) -> str:
    total_ms = max(0, offset_100ns // 10_000)
    hours, rem = divmod(total_ms, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{mins:02d}:{secs:02d},{ms:03d}"


async def _edge_tts_async(
    *,
    text: str,
    voice: str,
    out_audio: Path,
    out_srt: Path | None,
    rate: str,
) -> dict[str, Any]:
    import edge_tts  # type: ignore

    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    out_audio.parent.mkdir(parents=True, exist_ok=True)
    sub_events: list[tuple[int, int, str]] = []

    with out_audio.open("wb") as f:
        async for chunk in communicate.stream():
            ctype = chunk.get("type")
            if ctype == "audio" and chunk.get("data"):
                f.write(chunk["data"])
            elif ctype in ("SentenceBoundary", "WordBoundary") and chunk.get("text"):
                sub_events.append((int(chunk.get("offset", 0)), int(chunk.get("duration", 0)), str(chunk["text"]).strip()))

    srt_written: str | None = None
    if out_srt is not None and sub_events:
        # Group word boundaries into readable caption lines (~8 words) if SentenceBoundary wasn't emitted
        lines_out: list[str] = []
        # Prefer chunking into <= 10-word segments
        grouped: list[tuple[int, int, str]] = []
        buf_words: list[str] = []
        buf_start = 0
        buf_end = 0
        for off, dur, txt in sub_events:
            if not buf_words:
                buf_start = off
            buf_words.append(txt)
            buf_end = off + dur
            if len(buf_words) >= 8 or txt.endswith((".", "!", "?", "。", "！", "？")):
                grouped.append((buf_start, buf_end, " ".join(buf_words)))
                buf_words = []
        if buf_words:
            grouped.append((buf_start, buf_end, " ".join(buf_words)))

        for idx, (st, en, caption) in enumerate(grouped, 1):
            lines_out.append(f"{idx}\n{_fmt_srt_ts(st)} --> {_fmt_srt_ts(en)}\n{caption}\n")
        out_srt.parent.mkdir(parents=True, exist_ok=True)
        out_srt.write_text("\n".join(lines_out), encoding="utf-8")
        srt_written = str(out_srt)

    return {"audio_path": str(out_audio), "srt_path": srt_written}


def synthesize_tts(
    *,
    text: str,
    out_audio: Path,
    voice: str = "en-us-male",
    rate: str = "+0%",
    out_srt: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    resolved_voice = resolve_voice(voice)
    if dry_run:
        return {
            "dry_run": True,
            "engine": "edge-tts",
            "voice": resolved_voice,
            "rate": rate,
            "text_chars": len(text),
            "out_audio": str(out_audio),
            "out_srt": str(out_srt) if out_srt else None,
        }

    res = asyncio.run(
        _edge_tts_async(
            text=text,
            voice=resolved_voice,
            out_audio=out_audio,
            out_srt=out_srt,
            rate=rate,
        )
    )
    meta = {}
    try:
        meta = ffprobe_info(out_audio)
    except Exception:
        pass
    return {
        "engine": "edge-tts",
        "voice": resolved_voice,
        "rate": rate,
        "audio_path": res["audio_path"],
        "srt_path": res["srt_path"],
        "size_bytes": out_audio.stat().st_size,
        "duration_sec": meta.get("duration_sec"),
    }

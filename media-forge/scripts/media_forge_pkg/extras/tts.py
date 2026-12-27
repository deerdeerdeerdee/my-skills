"""Optional neural TTS synthesis via edge-tts (not loaded on core image/video paths)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from media_forge_pkg.qa.l1_video import ffprobe_info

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


async def _edge_tts_async(*, text: str, voice: str, out_audio: Path, out_srt: Path | None, rate: str) -> dict[str, Any]:
    try:
        import edge_tts  # type: ignore
    except ImportError as exc:
        raise RuntimeError("Optional extra 'edge-tts' not installed. Install `media-forge[tts]`.") from exc

    comm = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    out_audio.parent.mkdir(parents=True, exist_ok=True)
    events: list[tuple[int, int, str]] = []
    with out_audio.open("wb") as f:
        async for chunk in comm.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                f.write(chunk["data"])
            elif chunk.get("type") in ("SentenceBoundary", "WordBoundary") and chunk.get("text"):
                events.append((int(chunk.get("offset", 0)), int(chunk.get("duration", 0)), str(chunk["text"]).strip()))

    srt_written = None
    if out_srt is not None and events:
        grouped: list[tuple[int, int, str]] = []
        buf: list[str] = []
        st = en = 0
        for off, dur, txt in events:
            if not buf:
                st = off
            buf.append(txt)
            en = off + dur
            if len(buf) >= 8 or txt.endswith((".", "!", "?", "。", "！", "？")):
                grouped.append((st, en, " ".join(buf)))
                buf = []
        if buf:
            grouped.append((st, en, " ".join(buf)))
        lines = [f"{i}\n{_fmt_srt_ts(a)} --> {_fmt_srt_ts(b)}\n{c}\n" for i, (a, b, c) in enumerate(grouped, 1)]
        out_srt.parent.mkdir(parents=True, exist_ok=True)
        out_srt.write_text("\n".join(lines), encoding="utf-8")
        srt_written = str(out_srt)
    return {"audio_path": str(out_audio), "srt_path": srt_written}


def synthesize_tts(*, text: str, out_audio: Path, voice: str = "en-us-male", rate: str = "+0%", out_srt: Path | None = None, dry_run: bool = False) -> dict[str, Any]:
    rv = resolve_voice(voice)
    if dry_run:
        return {"dry_run": True, "engine": "edge-tts", "voice": rv, "rate": rate, "text_chars": len(text), "out_audio": str(out_audio)}
    res = asyncio.run(_edge_tts_async(text=text, voice=rv, out_audio=out_audio, out_srt=out_srt, rate=rate))
    meta = {}
    try:
        meta = ffprobe_info(out_audio)
    except Exception:
        pass
    return {"engine": "edge-tts", "voice": rv, "rate": rate, **res, "size_bytes": out_audio.stat().st_size, "duration_sec": meta.get("duration_sec")}

"""Аудио для Telegram-бота: OGG/Opus ↔ PCM16 и распознавание через Groq.

Зачем отдельный модуль: в Telegram голос приходит как OGG/Opus, а Groq STT и
Silero TTS работают с PCM16. Конвертация — через ffmpeg (он уже в образе,
Dockerfile), без платного OpenAI. Тот же движок, что у сайта: распознаём Groq,
отвечаем Silero, отправляем голосовое сообщение OGG/Opus.
"""

from __future__ import annotations

import asyncio
import logging

from app.voice.stt import SttError

logger = logging.getLogger(__name__)

PCM_RATE = 16000
TTS_RATE = 24000


async def _ffmpeg(args: list[str], data: bytes) -> bytes:
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("ffmpeg не установлен в образе") from exc
    out, err = await proc.communicate(data)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg: {err.decode('utf-8', 'ignore')[:300]}")
    return out


async def ogg_to_pcm(data: bytes, rate: int = PCM_RATE) -> bytes:
    """Голосовое сообщение Telegram → PCM16 mono нужной частоты."""
    return await _ffmpeg(
        ["-i", "pipe:0", "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(rate), "pipe:1"],
        data,
    )


async def pcm_to_ogg(pcm: bytes, rate: int = TTS_RATE) -> bytes:
    """PCM16 mono → OGG/Opus для `answer_voice` (формат голосовых Telegram)."""
    return await _ffmpeg(
        ["-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", "pipe:0", "-c:a", "libopus", "-b:a", "32k", "-f", "ogg", "pipe:1"],
        pcm,
    )


async def transcribe_ogg(data: bytes, api_key: str = "", hint: str = "") -> str:
    """Распознать голосовое сообщение: Fal (ключ картинок) или Groq. Без OpenAI."""
    from app.voice.fal_stt import make_fal_or_groq

    stt = make_fal_or_groq()
    if not stt.enabled:
        raise SttError("Распознавание речи не настроено: нет IMAGE_API_KEY и GROQ_API_KEY")
    pcm = await ogg_to_pcm(data)
    if not pcm:
        return ""
    result = await stt.transcribe(pcm, PCM_RATE, hint)
    return result.text


async def transcribe_any(data: bytes, api_key: str = "", hint: str = "") -> str:
    """Любой аудиофайл (OGG, WAV, MP3) → текст. Тот же путь, что у звонка."""
    return await transcribe_ogg(data, api_key, hint)

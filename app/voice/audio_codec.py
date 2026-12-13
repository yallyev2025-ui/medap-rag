"""Сжатие речи перед отправкой в Fal.

Зачем: голосовой режим собирает PCM16 16 кГц. Без сжатия 20 секунд речи — это
почти мегабайт в Base64, и такой JSON долго летит в модель. WebM/Opus на
24 кбит/с весит в десятки раз меньше, а Fal принимает webm как обычный вход.

Если ffmpeg нет или он не умеет opus, возвращаем WAV: распознавание должно
работать всегда, даже ценой размера.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import subprocess

from app.voice.stt import wav_bytes

logger = logging.getLogger(__name__)


def _webm_opus(pcm: bytes, sample_rate: int) -> bytes:
    """PCM16 mono → WebM/Opus. Пусто — значит, сжатие недоступно."""
    try:
        done = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "s16le", "-ar", str(sample_rate), "-ac", "1", "-i", "pipe:0",
                "-c:a", "libopus", "-b:a", "24k", "-application", "voip",
                "-f", "webm", "pipe:1",
            ],
            input=pcm,
            capture_output=True,
            timeout=8,
        )
    except Exception as exc:
        logger.warning("Сжатие речи недоступно: %s", exc)
        return b""
    if done.returncode != 0 or not done.stdout:
        logger.warning("ffmpeg не сжал речь: %s", (done.stderr or b"")[:200])
        return b""
    return done.stdout


async def encode_for_stt(pcm: bytes, sample_rate: int = 16000) -> tuple[str, str]:
    """PCM16 → (data URL, mime). WebM/Opus, при сбое — WAV."""
    compressed = await asyncio.to_thread(_webm_opus, pcm, sample_rate)
    if compressed:
        payload, mime = compressed, "audio/webm"
    else:
        payload, mime = wav_bytes(pcm, sample_rate), "audio/wav"
    data_url = f"data:{mime};base64," + base64.b64encode(payload).decode("ascii")
    return data_url, mime

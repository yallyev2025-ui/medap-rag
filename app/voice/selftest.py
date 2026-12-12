"""Самопроверка распознавания на встроенном образце речи.

Зачем: «не расслышал» может означать что угодно — нет ключа, Fal недоступен,
неверный адрес, битый звук или проблема в микрофоне клиента. Один короткий
заведомо понятный WAV прогоняется через тот же Fal, что и звонок, при старте
процесса. Результат виден в `/ready` → `voice.stt.selftest`: `ok`, `empty` или
`error` с текстом. Это отделяет сервер от клиента без логов и без боевого
токена.

Образец — синтезированная фраза, не голос человека: приватности не касается.
"""

from __future__ import annotations

import asyncio
import logging
import time
import wave
from pathlib import Path

logger = logging.getLogger(__name__)

SAMPLE = Path(__file__).with_name("selftest.wav")
EXPECTED = "У пациента острая боль в груди и одышка"
_state: dict[str, object] = {"status": "pending"}


def status() -> dict[str, object]:
    return dict(_state)


def _read_pcm() -> tuple[bytes, int]:
    with wave.open(str(SAMPLE), "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        frames = handle.getnframes()
        pcm = handle.readframes(frames)
    if channels != 1 or width != 2 or rate != 16000:
        raise ValueError(f"образец должен быть 16 кГц моно PCM16, а он {rate} Гц / {channels} канал / {width} байт")
    return pcm, rate


async def run() -> None:
    """Один прогон при старте. Ошибка не валит процесс — она видна в /ready."""
    global _state
    started = time.monotonic()
    try:
        # Проверяем тот же путь, что у голосовых сообщений Telegram: файл →
        # ffmpeg → PCM16 → Fal. Звонок идёт проще (PCM уже готов), поэтому
        # успешная самопроверка покрывает и его.
        from app.voice.bot_audio import transcribe_any
        from app.voice.fal_stt import make_stt

        stt = make_stt()
        if not stt.enabled:
            _state = {"status": "off", "at": int(time.time())}
            return
        _read_pcm()  # заодно проверяем, что образец не испорчен
        text = (await transcribe_any(SAMPLE.read_bytes(), hint="боль в груди, одышка")).strip()
        took = round((time.monotonic() - started) * 1000)
        info = stt.status()
        _state = {
            "status": "ok" if text else "empty",
            "at": int(time.time()),
            "ms": took,
            "model": info.get("model"),
            "route": info.get("route"),
            "route_ms": info.get("route_ms"),
            "expected": EXPECTED,
            "text": text[:300],
        }
        logger.info("Голос: самопроверка STT — %s за %d мс: %r", _state["status"], took, text[:120])
    except Exception as exc:
        _state = {"status": "error", "at": int(time.time()), "error": str(exc)[:300]}
        logger.warning("Голос: самопроверка STT не удалась: %s", exc)


def start() -> "asyncio.Task[None] | None":
    """Запустить в фоне при старте приложения."""
    try:
        return asyncio.create_task(run())
    except RuntimeError:  # нет запущенного loop — вызывающий сам разберётся
        return None

"""Синтез речи: Inworld TTS 1.5 Max через Fal — единственный провайдер.

Inworld-клиент живёт в `app/voice/inworld_tts.py`: русские голоса, PCM16 24 кГц.
Этот модуль оставляет общий результат `TtsResult`, кэш, утилиты PCM и точку
входа `get_tts()`. Если Fal не ответил, ответ остаётся текстом, а не уходит
второму сервису: запасного синтеза нет.

Текст приходит уже очищенным от разметки и меток эмоций, с раскрытыми
сокращениями.
"""

from __future__ import annotations

import asyncio
import logging
import math
import threading
from array import array
from collections import OrderedDict
from dataclasses import dataclass

from app.voice import config as vc

logger = logging.getLogger(__name__)

CROSSFADE_MS = 5


@dataclass(frozen=True)
class TtsResult:
    audio: bytes
    fmt: str  # pcm16 | mp3
    sample_rate: int
    cost_usd: float
    provider: str
    cached: bool = False


class LruCache:
    """Кэш аудио по ключу с ограничением в мегабайтах: повторная фраза звучит мгновенно."""

    def __init__(self, max_mb: int = 256) -> None:
        self.max_bytes = max(1, max_mb) * 1024 * 1024
        self._items: OrderedDict[str, TtsResult] = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> TtsResult | None:
        with self._lock:
            item = self._items.get(key)
            if item is None:
                self.misses += 1
                return None
            self._items.move_to_end(key)
            self.hits += 1
            return item

    def peek(self, key: str) -> TtsResult | None:
        """Посмотреть без сети и без счётчиков: есть ли фраза уже в кэше."""
        with self._lock:
            item = self._items.get(key)
            if item is not None:
                self._items.move_to_end(key)
            return item

    def put(self, key: str, value: TtsResult) -> None:
        size = len(value.audio)
        if size > self.max_bytes // 4:
            return
        with self._lock:
            old = self._items.pop(key, None)
            if old is not None:
                self._bytes -= len(old.audio)
            self._items[key] = value
            self._bytes += size
            while self._bytes > self.max_bytes and self._items:
                _, removed = self._items.popitem(last=False)
                self._bytes -= len(removed.audio)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._bytes = 0

    @property
    def size_bytes(self) -> int:
        return self._bytes


def resample_pcm16(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Линейная интерполяция: темп и высота меняются вместе (как asetrate), без щелчков и без ffmpeg."""
    if src_rate == dst_rate or not pcm:
        return pcm
    src = array("h")
    src.frombytes(pcm[: len(pcm) // 2 * 2])
    if len(src) < 2:
        return pcm
    ratio = dst_rate / src_rate
    out_len = max(1, int(len(src) * ratio))
    out = array("h", bytes(out_len * 2))
    last = len(src) - 1
    for i in range(out_len):
        pos = i / ratio
        left = int(pos)
        if left >= last:
            out[i] = src[last]
            continue
        frac = pos - left
        out[i] = int(src[left] * (1 - frac) + src[left + 1] * frac)
    return out.tobytes()


def concat_pcm16(parts: list[bytes], fade_ms: int = CROSSFADE_MS, sample_rate: int = 24000) -> bytes:
    """Склейка фрагментов с кроссфейдом: без щели и щелчка на стыке."""
    if not parts:
        return b""
    fade = max(0, int(sample_rate * fade_ms / 1000))
    result = array("h")
    result.frombytes(parts[0])
    for part in parts[1:]:
        nxt = array("h")
        nxt.frombytes(part)
        if fade and len(result) > fade and len(nxt) > fade:
            for i in range(fade):
                gain = i / fade
                result[-fade + i] = int(result[-fade + i] * (1 - gain) + nxt[i] * gain)
            result.extend(nxt[fade:])
        else:
            result.extend(nxt)
    return result.tobytes()


class TtsChain:
    """Обёртка над одним провайдером синтеза (Inworld через Fal).

    Оставлена ради единого контракта для `/ready`, `live()` и тестов: звук
    отдаёт только основной провайдер, запасного платного синтеза нет.
    """

    def __init__(self, primary: object | None, fallback: object | None = None) -> None:
        self.primary = primary
        self.fallback = fallback

    def live(self, voice: str, rate: float = 1.0):
        """Потоковый канал основного провайдера. `None` — обычный `synth`."""
        factory = getattr(self.primary, "open_live", None)
        if callable(factory):
            return factory(voice, rate)
        return None

    @property
    def enabled(self) -> bool:
        return self.primary is not None and bool(getattr(self.primary, "enabled", False))

    @property
    def sample_rate(self) -> int:
        provider = self.primary if self.primary is not None else self.fallback
        return int(getattr(provider, "sample_rate", vc.INWORLD_TTS_SAMPLE_RATE) or vc.INWORLD_TTS_SAMPLE_RATE)

    @property
    def name(self) -> str:
        if self.primary is not None:
            return str(getattr(self.primary, "name", "?"))
        return "none"

    async def synth(self, text: str, voice: str, rate: float = 1.0, **kwargs: object) -> TtsResult | None:
        if self.primary is None:
            return None
        try:
            return await self.primary.synth(text, voice, rate, **kwargs)  # type: ignore[attr-defined]
        except Exception as exc:
            logger.warning("%s TTS не удался: %s", getattr(self.primary, "name", "?"), exc)
            return None

    async def warmup(self) -> None:
        if self.primary is None:
            return
        try:
            await self.primary.warmup()  # type: ignore[attr-defined]
        except Exception as exc:
            logger.warning("Прогрев %s не удался: %s", getattr(self.primary, "name", "?"), exc)

    async def warm_phrases(self, items: list[tuple[str, str, float]], concurrency: int = 4) -> int:
        """Заранее синтезировать короткие реплики в кэш: потом они звучат мгновенно."""
        if self.primary is None or not items:
            return 0
        sem = asyncio.Semaphore(max(1, concurrency))

        async def one(text: str, voice: str, rate: float) -> int:
            async with sem:
                return 1 if await self.synth(text, voice, rate) is not None else 0

        done = await asyncio.gather(*(one(*item) for item in items), return_exceptions=True)
        return sum(1 for item in done if item == 1)

    def cached(self, text: str, voice: str, rate: float = 1.0) -> TtsResult | None:
        """Готовая фраза из кэша (без сети). None — в кэше нет."""
        lookup = getattr(self.primary, "cached", None)
        if not callable(lookup):
            return None
        try:
            return lookup(text, voice, rate)
        except Exception:
            return None

    def stats(self) -> dict[str, object]:
        return {
            "provider": self.name,
            "primary": self.primary.stats() if self.primary is not None else None,  # type: ignore[attr-defined]
            "fallback": None,
        }


_singleton: object | None = None
_singleton_lock = threading.Lock()


def get_tts():
    """Один экземпляр на процесс: WS-звонок, Telegram-бот и сайт делят кэш.

    Синтез — только Inworld TTS 1.5 Max через Fal (ключ Fal `IMAGE_API_KEY`).
    """
    global _singleton
    if _singleton is None:
        with _singleton_lock:
            if _singleton is None:
                from config import settings

                primary = None
                try:
                    if settings.IMAGE_API_KEY:
                        from app.voice.inworld_tts import InworldTts

                        primary = InworldTts(
                            settings.IMAGE_API_KEY,
                            # Прямой Fal, как в рабочей версии до Deepgram:
                            # IMAGE_BASE_URL на проде может указывать на релей,
                            # который тормозит или не принимает Inworld.
                            vc.FAL_BASE_URL,
                            vc.INWORLD_TTS_MODEL,
                            vc.INWORLD_TTS_TIMEOUT,
                            sample_rate=vc.INWORLD_TTS_SAMPLE_RATE,
                            cache_mb=vc.TTS_CACHE_MB,
                        )
                except Exception as exc:
                    logger.warning("Inworld TTS не подключился: %s", exc)
                _singleton = TtsChain(primary, None)
    return _singleton


def pcm16_seconds(pcm: bytes, sample_rate: int) -> float:
    return len(pcm) / 2 / sample_rate if sample_rate else 0.0


def loudness_hint(pcm: bytes) -> float:
    """Средняя амплитуда 0…1 — для метрик «слишком тихо» без внешних библиотек."""
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    if not samples:
        return 0.0
    return sum(abs(s) for s in samples) / len(samples) / 32768.0


def db(value: float) -> float:
    return 20 * math.log10(max(value, 1e-6))

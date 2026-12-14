"""Синтез речи: Deepgram Flux TTS основной, Silero — только ручной откат.

Основной путь — `app/voice/deepgram_tts.py`: потоковый `/v2/speak`, русские
голоса, PCM16 24 кГц. Этот модуль оставляет выбор провайдера, кэш, локальный
Silero и общую цепочку `TtsChain`: если Deepgram не ответил, ответ остаётся
текстом, а не уходит второму платному сервису. Silero включается только явно
(`TTS_PROVIDER=silero` или `TTS_FALLBACK=silero` + `TTS_FALLBACK_ENABLED=true`).

Текст приходит уже очищенным от разметки и меток эмоций, с раскрытыми
сокращениями. Для Deepgram ударения не нужны; для Silero — `prepare_for_silero`.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import logging
import math
import threading
import time
from array import array
from collections import OrderedDict
from dataclasses import dataclass

from app.voice import config as vc
from app.voice.text import prepare_for_silero, split_tts

logger = logging.getLogger(__name__)

# Голоса Silero (v4/v5 ru). Пять персонажей из плана §3.5.
VOICES = ("aidar", "eugene", "baya", "kseniya", "xenia")
# Если в настройках остался голос OpenAI (старые записи), переводим его в Silero.
VOICE_ALIASES = {
    "onyx": "eugene",
    "nova": "baya",
    "echo": "aidar",
    "shimmer": "xenia",
    "fable": "kseniya",
    "alloy": "eugene",
}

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
    """Кэш аудио по ключу с ограничением в мегабайтах: повторная фраза не грузит CPU."""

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


def normalize_peak(pcm: bytes, target: float = 0.89) -> bytes:
    """Пик ≤ −1 dBFS: громкие фрагменты не клиппуют, тихие не проваливаются."""
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    if not samples:
        return pcm
    peak = max(abs(s) for s in samples) / 32768.0
    if peak <= 0.001 or peak >= target:
        return pcm
    gain = target / peak
    return array("h", (int(max(-32768, min(32767, s * gain))) for s in samples)).tobytes()


class SileroTts:
    """Один экземпляр на процесс. Потокобезопасность — через семафор и `to_thread`."""

    name = "silero"

    def __init__(
        self,
        *,
        model_id: str = vc.SILERO_MODEL_ID,
        fallback_model_id: str = vc.SILERO_FALLBACK_MODEL_ID,
        sample_rate: int = vc.SILERO_SAMPLE_RATE,
        workers: int = vc.SILERO_WORKERS,
        queue: int = vc.SILERO_QUEUE,
        threads: int = vc.SILERO_THREADS,
        cache_mb: int = vc.TTS_CACHE_MB,
        max_chars: int = vc.TTS_MAX_CHARS,
        timeout: float = vc.TTS_TIMEOUT,
        enabled: bool = True,
    ) -> None:
        self.model_id = model_id
        self.fallback_model_id = fallback_model_id
        self.sample_rate = sample_rate
        self.max_chars = max_chars
        self.timeout = timeout
        self.enabled = enabled
        self.cache = LruCache(cache_mb)
        self._semaphore = asyncio.Semaphore(max(1, workers))
        self._queue_limit = max(1, queue)
        self._threads = max(1, threads)
        self._model = None
        self._torch = None
        self._load_failed = False
        self._failed_at = 0.0
        self._load_error = ""
        self._load_lock = threading.Lock()
        self._inflight = 0
        self.dropped = 0

    # --- загрузка -----------------------------------------------------------
    def _load_sync(self) -> bool:
        with self._load_lock:
            if self._model is not None:
                return True
            # Провал загрузки не навсегда: временная сеть или ещё не прогретый
            # диск не должны оставлять звонок без голоса до перезапуска.
            if self._load_failed and time.monotonic() - self._failed_at < 60:
                return False
            last_error = ""
            try:
                import torch

                torch.set_num_threads(self._threads)
                model = None
                for model_id in (self.model_id, self.fallback_model_id):
                    if not model_id:
                        continue
                    try:
                        model, _ = torch.hub.load("snakers4/silero-models", model="silero_tts", language="ru", speaker=model_id, trust_repo=True)
                        self.model_id = model_id
                        break
                    except Exception as exc:
                        last_error = f"{model_id}: {exc}"
                        logger.warning("Silero %s не загрузилась: %s", model_id, exc)
                if model is None:
                    self._load_failed = True
                    self._failed_at = time.monotonic()
                    self._load_error = last_error[:300]
                    return False
                model.to(torch.device("cpu"))
                self._model = model
                self._torch = torch
                self._load_failed = False
                self._load_error = ""
                logger.info("Silero TTS загружен: %s, %d потоков", self.model_id, self._threads)
                return True
            except Exception as exc:
                self._load_failed = True
                self._failed_at = time.monotonic()
                self._load_error = str(exc)[:300]
                logger.warning("Silero TTS недоступен: %s", exc)
                return False

    async def warmup(self) -> bool:
        """Прогрев на старте: первый настоящий ответ не платит за загрузку весов."""
        if not self.enabled:
            return False
        return await asyncio.to_thread(self._load_sync)

    # --- синтез -------------------------------------------------------------
    def _synth_chunks_sync(self, chunks: list[str], voice: str) -> bytes:
        model = self._model
        if model is None:
            raise RuntimeError("Silero не загружена")
        parts: list[bytes] = []
        for chunk in chunks:
            try:
                audio = model.apply_tts(text=chunk, speaker=voice, sample_rate=self.sample_rate, put_accent=True, put_yo=True)
            except TypeError:
                # У части версий модели нет put_accent/put_yo — ударения уже стоят в тексте.
                audio = model.apply_tts(text=chunk, speaker=voice, sample_rate=self.sample_rate)
            pcm = audio.mul(32767).clamp(-32768, 32767).short().numpy().tobytes()
            parts.append(normalize_peak(pcm))
        return concat_pcm16(parts, sample_rate=self.sample_rate)

    def _key(self, text: str, voice: str, rate: float) -> str:
        return hashlib.sha256(f"{voice}|{rate:.3f}|{self.sample_rate}|{text}".encode("utf-8")).hexdigest()

    async def synth(self, text: str, voice: str, rate: float = 1.0, *, llm=None, openai_voice: str | None = None) -> TtsResult | None:
        """Готовый PCM16 нужной частоты. `None` — звука нет, ответ остаётся текстом.

        `llm` и `openai_voice` оставлены в подписи для совместимости со старыми
        вызовами, но платный OpenAI больше не используется (решение владельца 07.12.2026).
        """
        spoken = prepare_for_silero(text)
        if not spoken:
            return None
        voice = VOICE_ALIASES.get(voice, voice)
        voice = voice if voice in VOICES else "eugene"
        rate = min(1.2, max(0.8, float(rate or 1.0)))
        key = self._key(spoken, voice, rate)

        cached = self.cache.get(key)
        if cached is not None:
            return TtsResult(cached.audio, cached.fmt, cached.sample_rate, 0.0, cached.provider, cached=True)

        if self.enabled:
            if not await asyncio.to_thread(self._load_sync):
                return None
            # Ограничение очереди: лучше потерять фрагмент, чем копить память и задержку.
            if self._inflight >= self._queue_limit:
                self.dropped += 1
                logger.warning("Silero TTS: очередь переполнена, фрагмент пропущен")
                return None
            chunks = split_tts(spoken, limit=self.max_chars)
            if not chunks:
                return None
            self._inflight += 1
            try:
                async with self._semaphore:
                    started = time.monotonic()
                    pcm = await asyncio.wait_for(asyncio.to_thread(self._synth_chunks_sync, chunks, voice), timeout=self.timeout)
                    took = time.monotonic() - started
                pcm = resample_pcm16(pcm, self.sample_rate, int(self.sample_rate / rate))
                result = TtsResult(pcm, "pcm16", int(self.sample_rate / rate), 0.0, "silero")
                self.cache.put(key, result)
                logger.debug("Silero: %.2f с, %d байт, %s", took, len(pcm), voice)
                return result
            except Exception as exc:
                # Без платного отката: текст уже ушёл субтитрами, разговор не рвётся.
                logger.warning("Silero TTS не ответил за %.1f с: %s", self.timeout, exc)
                return None
            finally:
                self._inflight -= 1

        return None

    def stats(self) -> dict[str, float | int | str]:
        result: dict[str, float | int | str] = {
            "provider": "silero" if self._model is not None else ("off" if not self.enabled else "not_loaded"),
            "model": self.model_id,
            "cache_hits": self.cache.hits,
            "cache_misses": self.cache.misses,
            "cache_mb": round(self.cache.size_bytes / 1024 / 1024, 1),
            "queue": self._inflight,
            "dropped": self.dropped,
        }
        if self._model is None and self._load_error:
            # Причина видна в /ready без доступа к логам (без ключей и секретов).
            result["error"] = self._load_error
        return result


class TtsChain:
    """Основной синтез (Deepgram Flux TTS) и необязательный запасной.

    По умолчанию запасного нет: если Deepgram не ответил, ответ остаётся
    текстом. Старый синтез подключается только явным `TTS_FALLBACK`, чтобы
    «на всякий случай» не было второго платного провайдера.
    """

    def __init__(self, primary: object | None, fallback: object | None) -> None:
        self.primary = primary
        self.fallback = fallback

    def live(self, voice: str, rate: float = 1.0):
        """Потоковый канал основного провайдера. `None` — только обычный `synth`."""
        factory = getattr(self.primary, "open_live", None)
        if callable(factory):
            return factory(voice, rate)
        return None

    @property
    def enabled(self) -> bool:
        return self.primary is not None or bool(getattr(self.fallback, "enabled", False))

    @property
    def sample_rate(self) -> int:
        provider = self.primary if self.primary is not None else self.fallback
        return int(getattr(provider, "sample_rate", vc.DEEPGRAM_TTS_SAMPLE_RATE) or vc.DEEPGRAM_TTS_SAMPLE_RATE)

    @property
    def name(self) -> str:
        if self.primary is not None:
            if self.fallback is not None:
                return f"{getattr(self.primary, 'name', '?')}+{getattr(self.fallback, 'name', '?')}"
            return str(getattr(self.primary, "name", "?"))
        return str(getattr(self.fallback, "name", "none"))

    async def synth(self, text: str, voice: str, rate: float = 1.0, **kwargs: object) -> TtsResult | None:
        if self.primary is not None:
            try:
                result = await self.primary.synth(text, voice, rate, **kwargs)  # type: ignore[attr-defined]
                if result is not None:
                    return result
                if self.fallback is not None:
                    logger.warning("%s не озвучил фразу, пробую запасной", getattr(self.primary, "name", "?"))
            except Exception as exc:
                logger.warning("%s TTS не удался: %s", getattr(self.primary, "name", "?"), exc)
        if self.fallback is not None:
            return await self.fallback.synth(text, voice, rate, **kwargs)  # type: ignore[attr-defined]
        return None

    async def warmup(self) -> None:
        for provider in (self.primary, self.fallback):
            if provider is None:
                continue
            try:
                await provider.warmup()  # type: ignore[attr-defined]
            except Exception as exc:
                logger.warning("Прогрев %s не удался: %s", getattr(provider, "name", "?"), exc)

    def stats(self) -> dict[str, object]:
        return {
            "provider": self.name,
            "primary": self.primary.stats() if self.primary is not None else None,  # type: ignore[attr-defined]
            "fallback": self.fallback.stats() if self.fallback is not None else None,  # type: ignore[attr-defined]
        }


_singleton: object | None = None
_singleton_lock = threading.Lock()


def get_tts():
    """Один экземпляр на процесс: WS-звонок, Telegram-бот и сайт делят кэш.

    По умолчанию — Deepgram Flux TTS (русские голоса). `TTS_PROVIDER=silero`
    оставляет только локальный синтез, `TTS_PROVIDER=inworld` — прежний Fal.
    Запасной голос включается только явным `TTS_FALLBACK=silero`.
    """
    global _singleton
    if _singleton is None:
        with _singleton_lock:
            if _singleton is None:
                from config import settings

                provider = (settings.TTS_PROVIDER or "deepgram").strip().lower()
                fallback_on = (settings.TTS_FALLBACK or "").strip().lower() in {"1", "silero", "true", "yes"} and bool(settings.TTS_FALLBACK_ENABLED)
                silero = None
                if fallback_on or provider == "silero":
                    silero = SileroTts(
                        model_id=vc.SILERO_MODEL_ID,
                        fallback_model_id=vc.SILERO_FALLBACK_MODEL_ID,
                        sample_rate=vc.SILERO_SAMPLE_RATE,
                        workers=vc.SILERO_WORKERS,
                        queue=vc.SILERO_QUEUE,
                        threads=vc.SILERO_THREADS,
                        cache_mb=vc.TTS_CACHE_MB,
                        max_chars=vc.TTS_MAX_CHARS,
                        timeout=vc.TTS_TIMEOUT,
                        enabled=True,
                    )
                primary = None
                if provider in {"deepgram", "auto"}:
                    try:
                        if settings.DEEPGRAM_API_KEY:
                            from app.voice.deepgram_tts import DeepgramTts

                            primary = DeepgramTts(settings.DEEPGRAM_API_KEY, ws_url=settings.DEEPGRAM_WS_URL, sample_rate=vc.DEEPGRAM_TTS_SAMPLE_RATE)
                        elif provider == "auto" and settings.IMAGE_API_KEY:
                            # Временный auto-режим: ключа Deepgram нет, остался Fal.
                            from app.voice.inworld_tts import InworldTts

                            primary = InworldTts(settings.IMAGE_API_KEY, vc.FAL_BASE_URL, vc.INWORLD_TTS_MODEL, vc.INWORLD_TTS_TIMEOUT)
                    except Exception as exc:
                        logger.warning("Основной TTS не подключился: %s", exc)
                elif provider == "inworld":
                    # Ручной откат: явно выбран прежний голос, даже если ключ
                    # Deepgram ещё лежит в env.
                    try:
                        if settings.IMAGE_API_KEY:
                            from app.voice.inworld_tts import InworldTts

                            primary = InworldTts(settings.IMAGE_API_KEY, vc.FAL_BASE_URL, vc.INWORLD_TTS_MODEL, vc.INWORLD_TTS_TIMEOUT)
                    except Exception as exc:
                        logger.warning("Inworld TTS не подключился: %s", exc)
                _singleton = TtsChain(primary, silero)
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

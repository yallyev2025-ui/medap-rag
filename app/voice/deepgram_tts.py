"""Синтез речи Deepgram Flux TTS (`/v2/speak`).

Почему Flux: у Aura/Aura-2 нет русского, а у Flux есть живые русские голоса и
потоковый звук. Текст уходит законченными смысловыми фрагментами (80–120 знаков),
звук приходит и играется сразу, без ожидания всего ответа.

Два пути:
- `synth()` — один короткий текст → PCM16 (Telegram, `/voice/speak` сайта, кэш).
- `open_live()` — постоянный канал на разговор: каждый фрагмент — отдельный
  `Speak`+`Flush`, звук отдаётся по мере генерации. Перебивание закрывает канал,
  следующий фрагмент открывает новый. Смена персонажа или скорости — тоже новый
  канал: голос задаётся при подключении.

Текст уже подготовлен `prepare_for_speech` (без разметки и меток эмоций,
сокращения и единицы раскрыты). Ударения для Flux не нужны.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, AsyncIterator
from urllib.parse import urlencode

from app.voice import config as vc
from app.voice.text import prepare_for_speech, split_for_speech
from app.voice.tts import LruCache, TtsResult
from app.voice.usage import USAGE

logger = logging.getLogger(__name__)

try:  # websockets ≥ 13
    from websockets.asyncio.client import connect as _ws_connect

    _HEADER_KW = "additional_headers"
except ImportError:  # старый websockets
    from websockets.client import connect as _ws_connect  # type: ignore[no-redef]

    _HEADER_KW = "extra_headers"


class DeepgramTtsError(RuntimeError):
    """Синтез не удался. Текст ответа уже ушёл субтитрами — звонок не рвётся."""


def voice_model(voice: str) -> str:
    """Персонаж (mentor/kind/…) или старое имя голоса → модель Flux."""
    name = (voice or "").strip()
    return vc.DEEPGRAM_VOICES.get(name) or vc.DEEPGRAM_VOICE_ALIASES.get(name, vc.DEEPGRAM_VOICES["mentor"])


def normalized_speed(rate: float) -> float:
    """Скорость Deepgram: 0,5–1,5 с шагом 0,05."""
    value = min(1.5, max(0.5, float(rate or 1.0)))
    return round(value * 20) / 20


class DeepgramLiveTts:
    """Один голосовой канал на разговор: Speak/Flush на фрагмент, звук потоком."""

    def __init__(
        self,
        api_key: str,
        voice: str,
        rate: float = 1.0,
        *,
        ws_url: str = vc.DEEPGRAM_WS_URL,
        sample_rate: int = vc.DEEPGRAM_TTS_SAMPLE_RATE,
        timeout: float = vc.DEEPGRAM_TTS_TIMEOUT,
        first_audio_timeout: float = vc.DEEPGRAM_TTS_FIRST_AUDIO_TIMEOUT,
        idle_timeout: float = vc.DEEPGRAM_TTS_IDLE_TIMEOUT,
    ) -> None:
        self.api_key = api_key
        self.voice = voice_model(voice)
        self.speed = normalized_speed(rate)
        self.ws_url = ws_url.rstrip("/")
        self.sample_rate = sample_rate
        self.timeout = timeout
        self.first_audio_timeout = first_audio_timeout
        self.idle_timeout = idle_timeout
        self._conn: Any = None
        self._reader: asyncio.Task | None = None
        self._queue: asyncio.Queue[bytes | None] | None = None
        self._connected = asyncio.Event()
        self._fatal = ""
        self._closed = False

    @property
    def alive(self) -> bool:
        return self._conn is not None and not self._closed and not self._fatal

    async def connect(self) -> None:
        if self.alive:
            return
        if self._conn is not None:
            await self.close()
        params = urlencode(
            [
                ("model", self.voice),
                ("encoding", "linear16"),
                ("sample_rate", str(self.sample_rate)),
                ("normalize_volume", "true"),
                ("tag", "medap"),
            ]
        )
        url = f"{self.ws_url}/v2/speak?{params}"
        headers = {"Authorization": f"Token {self.api_key}"}
        try:
            self._conn = await asyncio.wait_for(
                _ws_connect(
                    url,
                    **{_HEADER_KW: headers},
                    max_size=16 * 1024 * 1024,
                    open_timeout=8.0,
                    ping_interval=20,
                    ping_timeout=20,
                ),
                timeout=10.0,
            )
        except Exception as exc:
            self._conn = None
            USAGE.error("tts_connect")
            raise DeepgramTtsError(f"Deepgram TTS connect: {exc}") from exc
        self._closed = False
        self._fatal = ""
        self._connected.clear()
        self._reader = asyncio.create_task(self._read())
        if abs(self.speed - 1.0) > 0.001:
            # Скорость задаём отдельно: не все языки/голоса её поддерживают, а
            # неизвестный query-параметр уронил бы всё соединение. При отказе
            # остаёмся на обычном темпе — это не сбой разговора.
            try:
                await self._conn.send(json.dumps({"type": "Configure", "speed": self.speed}))
            except Exception:
                pass

    async def speak(self, text: str) -> AsyncIterator[bytes]:
        """Отправить фрагмент и отдавать PCM16, пока сервер не закончит ход."""
        chunk = " ".join(prepare_for_speech(text).split())
        if not chunk:
            return
        await self.connect()
        if self._fatal:
            raise DeepgramTtsError(self._fatal)
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._queue = queue
        try:
            await self._conn.send(json.dumps({"type": "Speak", "text": chunk[:8000]}))
            await self._conn.send(json.dumps({"type": "Flush"}))
        except Exception as exc:
            await self.close()
            raise DeepgramTtsError(f"Deepgram TTS send: {exc}") from exc
        started = time.monotonic()
        finished = False
        got_audio = False
        try:
            while True:
                limit = self.idle_timeout if got_audio else self.first_audio_timeout
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=limit)
                except asyncio.TimeoutError:
                    await self.close()
                    raise DeepgramTtsError(f"Deepgram TTS не ответил за {limit:.1f} с") from None
                if item is None:
                    if self._fatal:
                        raise DeepgramTtsError(self._fatal)
                    finished = True
                    break
                got_audio = True
                yield item
        finally:
            if self._queue is queue:
                self._queue = None
            if not finished and not self._closed and not self._fatal:
                # Потребитель ушёл раньше (перебивание): ход надо прервать,
                # иначе сервер продолжит синтез и спишет знаки.
                try:
                    await self._conn.send(json.dumps({"type": "Interrupt"}))
                except Exception:
                    pass
                await self.close()
            logger.debug("Deepgram TTS: %.1f с на фрагмент, %d знаков", time.monotonic() - started, len(chunk))

    async def close(self) -> None:
        self._closed = True
        if self._reader is not None and not self._reader.done():
            self._reader.cancel()
        self._reader = None
        if self._conn is not None:
            try:
                await self._conn.send(json.dumps({"type": "Close"}))
            except Exception:
                pass
            try:
                await self._conn.close()
            except Exception:
                pass
        self._conn = None
        if self._queue is not None:
            try:
                self._queue.put_nowait(None)
            except Exception:
                pass

    async def _read(self) -> None:
        try:
            async for raw in self._conn:
                if isinstance(raw, (bytes, bytearray)):
                    if self._queue is not None:
                        self._queue.put_nowait(bytes(raw))
                    continue
                try:
                    event = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                kind = event.get("type")
                if kind == "Connected":
                    self._connected.set()
                elif kind == "SpeechMetadata":
                    USAGE.tts(int(event.get("billable_character_count") or 0))
                    if self._queue is not None:
                        self._queue.put_nowait(None)
                elif kind == "SpeechInterrupted":
                    if self._queue is not None:
                        self._queue.put_nowait(None)
                elif kind == "Warning":
                    logger.info("Deepgram TTS: предупреждение %s", event.get("code"))
                elif kind == "Error":
                    self._fatal = str(event.get("description") or "Deepgram TTS error")[:300]
                    USAGE.error("tts_error")
                    logger.warning("Deepgram TTS: %s", self._fatal)
                    if self._queue is not None:
                        self._queue.put_nowait(None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fatal = str(exc)[:300]
            logger.warning("Deepgram TTS: чтение прервалось: %s", exc)
            if self._queue is not None:
                self._queue.put_nowait(None)
        finally:
            # Штатное закрытие сервером — тоже сбой: иначе следующий фрагмент
            # уйдёт в мёртвый сокет и будет ждать таймаута.
            if not self._closed and not self._fatal:
                self._fatal = "Deepgram TTS: соединение закрыто"
                USAGE.error("tts_closed")
                logger.warning("Deepgram TTS: соединение закрыто сервером")
                if self._queue is not None:
                    self._queue.put_nowait(None)


class DeepgramTts:
    name = "deepgram"

    def __init__(
        self,
        api_key: str,
        *,
        ws_url: str = vc.DEEPGRAM_WS_URL,
        sample_rate: int = vc.DEEPGRAM_TTS_SAMPLE_RATE,
        timeout: float = vc.DEEPGRAM_TTS_TIMEOUT,
    ) -> None:
        self.api_key = api_key
        self.ws_url = ws_url.rstrip("/")
        self.sample_rate = sample_rate
        self.timeout = timeout
        self.cache = LruCache(vc.TTS_CACHE_MB)
        self.last_error = ""
        self.last_voice = ""

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def stats(self) -> dict[str, object]:
        result: dict[str, object] = {
            "provider": "deepgram" if self.enabled else "off",
            "enabled": self.enabled,
            "model": "flux",
            "last_voice": self.last_voice or voice_model("mentor"),
            "voices": dict(vc.DEEPGRAM_VOICES),
            "sample_rate": self.sample_rate,
            "cache_hits": self.cache.hits,
            "cache_misses": self.cache.misses,
            "cache_mb": round(self.cache.size_bytes / 1024 / 1024, 1),
            "usage": USAGE.snapshot(),
        }
        if self.last_error:
            result["error"] = self.last_error[:300]
        return result

    def open_live(self, voice: str, rate: float = 1.0) -> DeepgramLiveTts:
        self.last_voice = voice_model(voice)
        return DeepgramLiveTts(self.api_key, voice, rate, ws_url=self.ws_url, sample_rate=self.sample_rate, timeout=self.timeout)

    async def synth(self, text: str, voice: str, rate: float = 1.0, **_unused: object) -> TtsResult | None:
        if not self.enabled:
            return None
        spoken = " ".join(prepare_for_speech(text).split())
        if not spoken:
            return None
        model = voice_model(voice)
        speed = normalized_speed(rate)
        key = f"deepgram|{model}|{speed:.2f}|{spoken}"
        cached = self.cache.get(key)
        if cached is not None:
            return TtsResult(cached.audio, cached.fmt, cached.sample_rate, 0.0, "deepgram", cached=True)
        live = self.open_live(voice, rate)
        parts: list[bytes] = []
        started = time.monotonic()
        try:
            # Один канал на весь текст: длинный ответ режется на части до 1800
            # знаков, но соединение не переоткрывается и ничего не обрезается.
            for piece_text in split_for_speech(spoken, 1800):
                async for piece in live.speak(piece_text):
                    parts.append(piece)
        except Exception as exc:
            self.last_error = str(exc)[:300]
            logger.warning("Deepgram TTS: %s", exc)
            return None
        finally:
            await live.close()
        if not parts:
            self.last_error = "Deepgram TTS: пустой звук"
            return None
        audio = b"".join(parts)
        result = TtsResult(audio, "pcm16", self.sample_rate, len(spoken) / 1000 * vc.DEEPGRAM_TTS_USD_PER_1K_CHARS, "deepgram")
        self.cache.put(key, result)
        self.last_error = ""
        logger.info("Deepgram TTS: %.1f с, %d байт, %s", time.monotonic() - started, len(audio), model)
        return result

    async def warmup(self) -> bool:
        """Бесплатный прогрев соединения: открыть и сразу закрыть канал, без текста."""
        if not self.enabled:
            return False
        live = self.open_live("mentor", 1.0)
        try:
            await live.connect()
            return live.alive
        except Exception as exc:
            logger.warning("Deepgram TTS: прогрев не удался: %s", exc)
            return False
        finally:
            await live.close()

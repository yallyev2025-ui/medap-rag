"""Озвучка Inworld TTS 1.5 Max через Fal (`fal-ai/inworld-tts`).

Русские голоса (Dmitry, Svetlana, Nikolai, Elena), PCM16 24 кГц. Запасного
синтеза нет: если Fal не ответил, ответ остаётся текстом.

Скорость:
- один постоянный HTTP-клиент с keep-alive на процесс — без нового TLS на каждой
  фразе;
- фразы одного ответа синтезируются параллельно (семафор), звук уходит по
  порядку с первой готовой;
- повтор уже озвученных фраз берётся из кэша мгновенно;
- WAV разбирается в отдельном потоке, event loop не блокируется.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import subprocess
import time
import wave

import httpx

from app.voice import config as vc
from app.voice.text import split_tts
from app.voice.tts import LruCache, TtsResult, concat_pcm16, resample_pcm16
from app.voice.usage import USAGE

logger = logging.getLogger(__name__)

# Голоса персонажей звонка и старые имена голосов → голос Inworld.
VOICE_MAP = {
    # Персонажи (mentor/kind/strict/cheerful/professor)
    "mentor": "Dmitry (ru)",
    "kind": "Svetlana (ru)",
    "strict": "Nikolai (ru)",
    "cheerful": "Elena (ru)",
    "professor": "Svetlana (ru)",
    # Старые имена Silero
    "eugene": "Dmitry (ru)",
    "baya": "Svetlana (ru)",
    "aidar": "Nikolai (ru)",
    "xenia": "Elena (ru)",
    "kseniya": "Svetlana (ru)",
    # Старые имена OpenAI (сохранённые предпочтения студентов)
    "onyx": "Dmitry (ru)",
    "nova": "Svetlana (ru)",
    "echo": "Nikolai (ru)",
    "shimmer": "Elena (ru)",
    "fable": "Svetlana (ru)",
    "alloy": "Dmitry (ru)",
}


class InworldTts:
    """Клиент Inworld TTS на Fal. Без ключа Fal `enabled` = False."""

    name = "inworld"

    def __init__(
        self,
        api_key: str,
        base_url: str = vc.FAL_BASE_URL,
        model: str = vc.INWORLD_TTS_MODEL,
        timeout: float = vc.INWORLD_TTS_TIMEOUT,
        *,
        sample_rate: int = vc.INWORLD_TTS_SAMPLE_RATE,
        cache_mb: int = vc.TTS_CACHE_MB,
        concurrency: int = vc.INWORLD_TTS_CONCURRENCY,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.sample_rate = sample_rate
        self.cache = LruCache(cache_mb)
        self._client: httpx.AsyncClient | None = None
        self._sem = asyncio.Semaphore(max(1, concurrency))
        self.last_error = ""
        self.last_error_at = ""
        self.last_ok_at = ""
        self.failures = 0
        self.cancelled = 0
        self.last_cancel_at = ""
        self.last_cancel_ms: int | None = None
        self.last_ms: int | None = None
        self.last_post_ms: int | None = None
        self.last_audio_ms: int | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def stats(self) -> dict[str, object]:
        result: dict[str, object] = {
            "provider": "inworld" if self.enabled else "off",
            "enabled": self.enabled,
            "model": self.model,
            "sample_rate": self.sample_rate,
            "cache_hits": self.cache.hits,
            "cache_misses": self.cache.misses,
            "cache_mb": round(self.cache.size_bytes / 1024 / 1024, 1),
        }
        # Видно в /ready: сколько занял последний синтез и где именно время —
        # ответ Fal (post_ms) или скачивание WAV (audio_ms).
        if self.last_ms is not None:
            result["last_ms"] = self.last_ms
        if self.last_post_ms is not None:
            result["post_ms"] = self.last_post_ms
        if self.last_audio_ms is not None:
            result["audio_ms"] = self.last_audio_ms
        if self.last_ok_at:
            result["last_ok_at"] = self.last_ok_at
        if self.failures:
            result["failures"] = self.failures
        if self.cancelled:
            result["cancelled"] = self.cancelled
        if self.last_cancel_at:
            result["cancelled_at"] = self.last_cancel_at
        if self.last_cancel_ms is not None:
            result["cancel_ms"] = self.last_cancel_ms
        if self.last_error:
            result["error"] = self.last_error[:300]
        if self.last_error_at:
            result["error_at"] = self.last_error_at
        return result

    def _speaker(self, voice: str) -> str:
        return VOICE_MAP.get(voice, VOICE_MAP["mentor"])

    def _key(self, clean: str, speaker: str, rate: float) -> str:
        return hashlib.sha256(f"inworld|{self.model}|{speaker}|{rate:.3f}|{clean}".encode("utf-8")).hexdigest()

    def cached(self, text: str, voice: str, rate: float = 1.0) -> TtsResult | None:
        """Готовая фраза из кэша без сети и без изменения счётчиков.

        Нужен базовым репликам: они синтезируются при старте и должны звучать
        сразу, не ожидая Fal и не сдвигая статистику промахов.
        """
        clean = " ".join(text.replace("**", "").split())
        if not clean or not self.enabled:
            return None
        rate = max(0.5, min(1.5, float(rate or 1.0)))
        key = self._key(clean, self._speaker(voice), rate)
        item = self.cache.peek(key)
        if item is None:
            return None
        return TtsResult(item.audio, item.fmt, item.sample_rate, 0.0, "inworld", cached=True)

    def _new_client(self) -> httpx.AsyncClient:
        """Новый HTTP-клиент со стандартными таймаутами и лимитами пула."""
        return httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout, connect=vc.INWORLD_TTS_CONNECT_TIMEOUT),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8, keepalive_expiry=90.0),
        )

    def _http(self) -> httpx.AsyncClient:
        """Постоянный клиент: соединение и TLS переиспользуются между фразами."""
        if self._client is None or self._client.is_closed:
            self._client = self._new_client()
        return self._client

    async def warmup(self) -> bool:
        # Fal держит модель на своей стороне: короткий запрос прогревает её и
        # открывает соединение до первой настоящей фразы.
        if not self.enabled:
            return False
        try:
            result = await self.synth("Привет", "baya", 1.0)
            return result is not None
        except Exception as exc:
            logger.warning("Inworld TTS: прогрев не удался: %s", exc)
            return False

    async def _fetch_audio(self, client: httpx.AsyncClient, text: str, speaker: str) -> tuple[bytes, int, int]:
        # Safety checker выключен: это лишний проход по тексту на каждой фразе
        # (в схеме Fal авторизованный ключ может его отключить).
        payload = {
            "text": text,
            "voice": speaker,
            "sample_rate_hertz": self.sample_rate,
            "enable_safety_checker": False,
        }
        async with self._sem:
            started = time.monotonic()
            response = await client.post(
                f"{self.base_url}/{self.model}",
                headers={"Authorization": f"Key {self.api_key}"},
                json=payload,
            )
            post_ms = round((time.monotonic() - started) * 1000)
            if response.status_code in (401, 403):
                raise RuntimeError(f"Inworld {response.status_code}: ключ не принят")
            if response.status_code >= 400:
                raise RuntimeError(f"Inworld {response.status_code}: {response.text[:200]}")
            url = str((response.json().get("audio") or {}).get("url") or "")
            if not url:
                raise RuntimeError("Inworld не вернул ссылку на звук")
            download = time.monotonic()
            audio = await client.get(url)
            audio_ms = round((time.monotonic() - download) * 1000)
            if audio.status_code != 200 or not audio.content:
                raise RuntimeError(f"Inworld audio {audio.status_code}")
            return audio.content, post_ms, audio_ms

    @staticmethod
    def _now() -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    async def _fetch_with_retry(self, text: str, speaker: str) -> tuple[bytes, int, int]:
        """Один запрос в Fal; при обрыве/таймауте сети — одна попытка через свежий клиент.

        Свежий клиент не ломает параллельные фразы на общем keep-alive-клиенте:
        старые соединения продолжают работать, а повтор получает чистое TLS-соединение.
        """
        try:
            return await self._fetch_audio(self._http(), text, speaker)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            logger.warning("Inworld TTS: сбой соединения (%s) — одна повторная попытка", exc)
            async with self._new_client() as fresh:
                return await self._fetch_audio(fresh, text, speaker)

    async def synth(self, text: str, voice: str, rate: float = 1.0, **_unused: object) -> TtsResult | None:
        clean = " ".join(text.replace("**", "").split())
        if not clean or not self.enabled:
            return None
        rate = max(0.5, min(1.5, float(rate or 1.0)))
        speaker = self._speaker(voice)
        key = self._key(clean, speaker, rate)
        cached = self.cache.get(key)
        if cached is not None:
            return TtsResult(cached.audio, cached.fmt, cached.sample_rate, 0.0, "inworld", cached=True)

        # Fal принимает до 2000 знаков на запрос: длинный текст режем по
        # предложениям и склеиваем PCM, чтобы хвост не пропал.
        pieces = [clean] if len(clean) <= 2000 else (split_tts(clean, limit=1900) or [clean[:1900]])
        started = time.monotonic()
        try:
            parts: list[bytes] = []
            for piece in pieces:
                data, post_ms, audio_ms = await self._fetch_with_retry(piece, speaker)
                self.last_post_ms = post_ms
                self.last_audio_ms = audio_ms
                pcm_part = await asyncio.to_thread(_decode_pcm, data, self.sample_rate)
                if not pcm_part:
                    raise RuntimeError("Inworld: не удалось разобрать звук")
                parts.append(pcm_part)
        except asyncio.CancelledError:
            # Ход перебили, пока Inworld отвечал: это не ошибка сети, но в /ready
            # должно быть видно, что запрос был и не дошёл. Причину прошлой
            # настоящей ошибки не затираем — у неё своя метка времени.
            self.cancelled += 1
            self.last_cancel_at = self._now()
            self.last_cancel_ms = round((time.monotonic() - started) * 1000)
            logger.info("Inworld TTS отменён через %.1f с", time.monotonic() - started)
            raise
        except Exception as exc:
            self.failures += 1
            self.last_error = str(exc)[:300]
            self.last_error_at = self._now()
            self.last_ms = round((time.monotonic() - started) * 1000)
            logger.warning("Inworld TTS не ответил за %.1f с: %s", time.monotonic() - started, exc)
            return None

        pcm = concat_pcm16(parts, sample_rate=self.sample_rate) if len(parts) > 1 else parts[0]
        out_rate = self.sample_rate
        if abs(rate - 1.0) > 0.01:
            out_rate = int(self.sample_rate / rate)
            pcm = await asyncio.to_thread(resample_pcm16, pcm, self.sample_rate, out_rate)
        result = TtsResult(pcm, "pcm16", out_rate, 0.0, "inworld")
        self.cache.put(key, result)
        USAGE.tts(len(clean))
        self.last_ms = round((time.monotonic() - started) * 1000)
        self.last_ok_at = self._now()
        logger.info(
            "Inworld TTS: %.2f с (Fal %d мс, WAV %d мс), %d байт, %s",
            time.monotonic() - started,
            self.last_post_ms or 0,
            self.last_audio_ms or 0,
            len(pcm),
            speaker,
        )
        return result


def _decode_pcm(data: bytes, sample_rate: int) -> bytes:
    """WAV → PCM16 mono. Если пришёл не WAV — ffmpeg (он есть в образе)."""
    try:
        with wave.open(io.BytesIO(data)) as wav:
            channels = wav.getnchannels()
            width = wav.getsampwidth()
            rate = wav.getframerate()
            frames = wav.readframes(wav.getnframes())
        if width == 2 and channels == 1 and rate == sample_rate:
            return frames
        if width == 2 and channels == 2:
            out = bytearray(len(frames) // 2)
            for i in range(0, len(frames) - 3, 4):
                left = int.from_bytes(frames[i:i + 2], "little", signed=True)
                right = int.from_bytes(frames[i + 2:i + 4], "little", signed=True)
                out[i // 2:i // 2 + 2] = ((left + right) // 2).to_bytes(2, "little", signed=True)
            return resample_pcm16(bytes(out), rate, sample_rate) if rate != sample_rate else bytes(out)
    except Exception:
        pass
    try:
        done = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", str(sample_rate), "pipe:1"],
            input=data,
            capture_output=True,
            timeout=20,
        )
        return done.stdout if done.returncode == 0 else b""
    except Exception as exc:
        logger.warning("Inworld: ffmpeg не разобрал звук: %s", exc)
        return b""

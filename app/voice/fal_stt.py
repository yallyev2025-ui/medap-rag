"""Распознавание речи через Fal напрямую.

Основная модель — `fal-ai/wizper` (Whisper large-v3 turbo), запасная —
`fal-ai/whisper`. Обе принимают `audio_url`; мы передаём аудио прямо в JSON как
data URL, без загрузки в хранилище Fal и без публичных ссылок.

Почему прямой data URL: раньше аудио сначала уходило в Fal Storage, и при
неработающем публичном адресе один ход занимал 10–15 секунд. Теперь один
синхронный POST на `https://fal.run/<модель>`: язык и `chunk_level=none`
передаются в теле, ответ — сразу текст.

Перед отправкой PCM16 сжимается в WebM/Opus (см. `audio_codec.py`). Если ffmpeg
недоступен, уходит WAV — распознавание важнее размера.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time

from app.voice import config as vc
from app.voice.audio_codec import encode_for_stt
from app.voice.stt import SttError, SttResult, clean_text

logger = logging.getLogger(__name__)


class FalAccessError(SttError):
    """Ключ не принят: повторять бессмысленно, вторая модель не поможет."""


class FalStt:
    """Прямой клиент Fal STT: PCM16 → data URL → wizper/whisper → текст."""

    name = "fal"

    def __init__(
        self,
        api_key: str,
        base_url: str = vc.FAL_BASE_URL,
        model: str = vc.FAL_STT_MODEL,
        fallback_model: str = vc.FAL_STT_FALLBACK_MODEL,
        timeout: float = vc.FAL_STT_TIMEOUT,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.fallback_model = fallback_model
        self.timeout = timeout
        self.last_error = ""
        self.last_model = ""
        self.last_route = ""
        self.last_route_ms = 0
        # Один HTTP-клиент на процесс: переиспользуем TLS-соединение вместо
        # нового handshake на каждую фразу.
        self._client: object | None = None
        # Последние попытки: видно модель, маршрут, время и причину отказа.
        self.route_trace: list[dict[str, object]] = []

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def status(self) -> dict[str, object]:
        chain = [self.model] + ([self.fallback_model] if self.fallback_model and self.fallback_model != self.model else [])
        result: dict[str, object] = {
            "provider": "fal" if self.enabled else "off",
            "enabled": self.enabled,
            "chain": chain,
            "model": self.last_model or self.model,
        }
        if self.last_route:
            result["route"] = self.last_route
            result["route_ms"] = self.last_route_ms
        if self.route_trace:
            result["route_trace"] = self.route_trace[-8:]
        if self.last_error:
            result["error"] = self.last_error[:400]
        return result

    async def transcribe(self, pcm: bytes, sample_rate: int = 16000, hint: str = "", *, tail: bool = False, language: str = "ru") -> SttResult:
        """PCM16 → текст. Один data URL, один прямой POST на модель."""
        if not self.enabled:
            raise SttError("IMAGE_API_KEY не задан: распознавание Fal выключено")
        if not pcm:
            return SttResult("", "fal", 0.0, 0.0, 0.0)
        seconds = len(pcm) / 2 / sample_rate if sample_rate else 0.0
        if seconds <= 0:
            return SttResult("", "fal", 0.0, 0.0, 0.0)

        started = time.monotonic()
        data_url, mime = await encode_for_stt(pcm, sample_rate)
        logger.info("Fal STT: %.1f с речи, формат %s, data URL %.0f КБ", seconds, mime, len(data_url) / 1024)

        models = [self.model]
        if self.fallback_model and self.fallback_model != self.model:
            models.append(self.fallback_model)
        deadline = time.monotonic() + vc.FAL_STT_BUDGET
        answered = False
        last_error: Exception | None = None

        for model in models:
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                break
            payload = self._payload(model, language, hint, data_url)
            attempt = time.monotonic()
            try:
                text = await asyncio.wait_for(self._request(model, payload, timeout=min(self.timeout, remaining)), timeout=remaining)
                answered = True
                ok = bool(text.strip())
                self._trace(model, "data", attempt, ok)
                if ok:
                    self.last_model = model
                    self.last_route = "data"
                    self.last_route_ms = round((time.monotonic() - started) * 1000)
                    self.last_error = ""
                    logger.info("Fal STT %s: %.1f с, символов %d", model, time.monotonic() - attempt, len(text))
                    return self._result(text, seconds)
            except FalAccessError:
                raise
            except asyncio.TimeoutError:
                last_error = SttError("Fal не ответил за отведённое время")
                self._trace(model, "data", attempt, False, str(last_error))
                logger.warning("Fal STT %s: таймаут", model)
            except SttError as exc:
                # HTTP-ответ модели (не сеть): пробуем запасную модель.
                answered = True
                last_error = exc
                self._trace(model, "data", attempt, False, str(exc))
                logger.warning("Fal STT %s: %s", model, exc)
            except Exception as exc:
                last_error = exc
                self._trace(model, "data", attempt, False, str(exc))
                logger.warning("Fal STT %s: сеть/ошибка: %s", model, exc)

        if not answered:
            self.last_error = (str(last_error) if last_error is not None else "Fal недоступен")[-400:]
            raise SttError(self.last_error)
        self.last_error = (str(last_error) if last_error is not None else "пустой текст после всех попыток")[-400:]
        logger.warning("Fal STT: все модели вернули пустой текст (речь %.1f с)", seconds)
        return SttResult("", "fal", seconds, max(0.0, seconds), 0.0)

    @staticmethod
    def _payload(model: str, language: str, hint: str, data_url: str) -> dict[str, object]:
        base: dict[str, object] = {
            "task": "transcribe",
            "language": language,
            "chunk_level": "none",
            "audio_url": data_url,
        }
        if model.startswith("fal-ai/whisper"):
            base["batch_size"] = 64
            if hint:
                base["prompt"] = hint[:400]
        return base

    def _trace(self, model: str, route: str, started: float, ok: bool, error: str = "") -> None:
        self.route_trace.append(
            {
                "model": model,
                "route": route,
                "ok": ok,
                "ms": round((time.monotonic() - started) * 1000),
                "error": error[:200] if error else None,
            }
        )
        if len(self.route_trace) > 12:
            del self.route_trace[:-12]

    def _http(self):
        import httpx

        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.timeout,
                limits=httpx.Limits(max_keepalive_connections=5, max_connections=10),
            )
        return self._client

    async def _request(self, model: str, payload: dict[str, object], *, timeout: float | None = None) -> str:
        """Один прямой POST на fal.run. Без очередей и хранилища."""
        headers = {"Authorization": f"Key {self.api_key}", "Content-Type": "application/json"}
        response = await self._http().post(f"{self.base_url}/{model}", headers=headers, json=payload, timeout=timeout or self.timeout)
        if response.status_code in (401, 403):
            self.last_error = f"Fal {response.status_code}: ключ не принят"
            raise FalAccessError(self.last_error)
        if response.status_code >= 400:
            self.last_error = f"Fal {response.status_code}: {response.text[:200]}"
            raise SttError(self.last_error)
        text = str(response.json().get("text") or "")
        if not text.strip():
            logger.warning("Fal STT: пустой ответ %s: %s", model, response.text[:300])
        return text

    def _result(self, text: str, seconds: float) -> SttResult:
        return SttResult(clean_text(text), "fal", seconds, max(0.0, seconds), 0.0)

    async def warmup(self) -> None:
        """0,3 с тишины в wizper: модель просыпается до первой фразы человека."""
        pcm = b"\x00\x00" * int(16000 * 0.3)
        try:
            data_url, _ = await encode_for_stt(pcm, 16000)
            payload = self._payload(self.model, "ru", "", data_url)
            await self._request(self.model, payload, timeout=min(self.timeout, 10.0))
            logger.info("Fal STT: прогрев %s выполнен", self.model)
        except Exception as exc:
            logger.warning("Fal STT: прогрев не удался: %s", exc)
        finally:
            self.last_error = ""


class FallbackStt:
    """Обёртка с именем и статусом для `/ready` (провайдер теперь один — Fal)."""

    def __init__(self, *providers: object) -> None:
        self.providers = [p for p in providers if p is not None and getattr(p, "enabled", False)]

    @property
    def names(self) -> list[str]:
        return [str(getattr(p, "name", "?")) for p in self.providers]

    @property
    def name(self) -> str:
        return ">".join(self.names) or "none"

    @property
    def enabled(self) -> bool:
        return bool(self.providers)

    def status(self) -> dict[str, object]:
        result: dict[str, object] = {"provider": self.name, "enabled": self.enabled, "chain": self.names}
        if self.providers:
            sub = getattr(self.providers[0], "status", None)
            if callable(sub):
                info = sub()
                for key, value in info.items():
                    if key not in {"provider", "enabled"}:
                        result[key] = value
        return result

    async def transcribe(self, pcm: bytes, sample_rate: int = 16000, hint: str = "", *, tail: bool = False, language: str = "ru") -> SttResult:
        last: Exception | None = None
        for provider in self.providers:
            try:
                return await provider.transcribe(pcm, sample_rate, hint, tail=tail, language=language)  # type: ignore[attr-defined]
            except Exception as exc:
                last = exc
                logger.warning("STT %s не удался: %s", getattr(provider, "name", "?"), exc)
        raise SttError(str(last or "Распознавание речи не настроено"))

    async def warmup(self) -> None:
        for provider in self.providers:
            fn = getattr(provider, "warmup", None)
            if callable(fn):
                try:
                    await fn()
                except Exception as exc:
                    logger.warning("Прогрев STT не удался: %s", exc)
                return


_stt_singleton: FallbackStt | None = None
_stt_lock = threading.Lock()


def make_stt() -> FallbackStt:
    """Распознавание — Fal на ключе картинок, один экземпляр на процесс."""
    global _stt_singleton
    if _stt_singleton is not None:
        return _stt_singleton
    with _stt_lock:
        if _stt_singleton is not None:
            return _stt_singleton
        from config import settings

        fal = FalStt(settings.IMAGE_API_KEY) if settings.IMAGE_API_KEY else FalStt("")
        _stt_singleton = FallbackStt(fal)
        return _stt_singleton

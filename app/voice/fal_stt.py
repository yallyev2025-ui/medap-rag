"""Распознавание речи через Fal (fal-ai/whisper) с запасным Groq.

Зачем: у владельца уже подключён ключ Fal для картинок (`IMAGE_API_KEY`),
отдельный ключ покупать не нужно. Groq остаётся запасным. Ключ только на
бэкенде, в браузер не попадает.

Fal принимает не поток, а готовый файл: 10-секундное окно PCM превращается в
WAV. Отдаём его двумя способами: data-URL (быстро, но не всякий прокси/модель
принимает такой «адрес») и загрузкой в хранилище Fal с обычной ссылкой. Если
первый способ отвергнут — второй всё равно сработает, и звонок не превратится
в «не расслышал».
"""

from __future__ import annotations

import base64
import logging
import time

from app.voice import config as vc
from app.voice.stt import SttError, SttResult, clean_text, wav_bytes

logger = logging.getLogger(__name__)

FAL_WHISPER = "fal-ai/whisper"
# Официальный адрес загрузки файлов fal (используется их же клиентом).
FAL_STORAGE_INITIATE = "https://rest.alpha.fal.ai/storage/upload/initiate"


class FalAccessError(SttError):
    """Ключ не принят: повторять бессмысленно, второй способ не поможет."""


class FalStt:
    """Клиент Fal Whisper с той же подписью, что у GroqStt."""

    name = "fal"

    def __init__(self, api_key: str, base_url: str = "https://fal.run", model: str = FAL_WHISPER, timeout: float = 25.0) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    async def transcribe(self, pcm: bytes, sample_rate: int = 16000, hint: str = "", *, tail: bool = False, language: str = "ru") -> SttResult:
        if not self.enabled:
            raise SttError("IMAGE_API_KEY не задан: распознавание Fal выключено")
        if not pcm:
            return SttResult("", "fal", 0.0, 0.0, 0.0)
        seconds = len(pcm) / 2 / sample_rate if sample_rate else 0.0
        wav = wav_bytes(pcm, sample_rate)
        payload: dict[str, object] = {
            "task": "transcribe",
            "language": language,
            "chunk_level": "none",
            "batch_size": 64,
        }
        if hint:
            payload["prompt"] = hint[:400]

        problems: list[str] = []
        # 1) data-URL: один запрос, самый быстрый путь.
        data_url = "data:audio/wav;base64," + base64.b64encode(wav).decode("ascii")
        try:
            text = await self._request({**payload, "audio_url": data_url})
            return self._result(text, seconds)
        except FalAccessError:
            raise
        except Exception as exc:
            problems.append(f"data-url: {exc}")
            logger.warning("Fal STT: data-URL не принят: %s", exc)

        # 2) Загрузка файла в хранилище Fal и обычная ссылка.
        try:
            url = await self._upload(wav)
            text = await self._request({**payload, "audio_url": url})
            return self._result(text, seconds)
        except FalAccessError:
            raise
        except Exception as exc:
            problems.append(f"upload: {exc}")
            logger.warning("Fal STT: загрузка файла не удалась: %s", exc)

        raise SttError("; ".join(problems)[:400])

    def _result(self, text: str, seconds: float) -> SttResult:
        return SttResult(clean_text(text), "fal", seconds, max(0.0, seconds), 0.0)

    async def _request(self, payload: dict[str, object]) -> str:
        import httpx

        headers = {"Authorization": f"Key {self.api_key}", "Content-Type": "application/json"}
        started = time.monotonic()
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(f"{self.base_url}/{self.model}", headers=headers, json=payload)
        if response.status_code in (401, 403):
            raise FalAccessError(f"Fal {response.status_code}: ключ не принят")
        if response.status_code >= 400:
            raise SttError(f"Fal {response.status_code}: {response.text[:200]}")
        body = response.json()
        text = str(body.get("text") or "")
        logger.info("Fal STT: %.1f с, символов %d", time.monotonic() - started, len(text))
        return text

    async def _upload(self, wav: bytes) -> str:
        """Файл → ссылка fal-cdn. Нужна, если модель не принимает data-URL."""
        import httpx

        headers = {"Authorization": f"Key {self.api_key}"}
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            init = await client.post(
                FAL_STORAGE_INITIATE,
                params={"storage_type": "fal-cdn-v3"},
                headers={**headers, "Content-Type": "application/json"},
                json={"content_type": "audio/wav", "file_name": "call.wav"},
            )
            if init.status_code in (401, 403):
                raise FalAccessError(f"Fal storage {init.status_code}: ключ не принят")
            if init.status_code >= 400:
                raise SttError(f"Fal storage {init.status_code}: {init.text[:200]}")
            data = init.json()
            upload_url = str(data.get("upload_url") or "")
            file_url = str(data.get("file_url") or "")
            if not upload_url or not file_url:
                raise SttError("Fal storage не вернул адреса загрузки")
            put = await client.put(upload_url, content=wav, headers={"Content-Type": "audio/wav"})
            if put.status_code >= 400:
                raise SttError(f"Fal upload {put.status_code}: {put.text[:200]}")
            return file_url


class FallbackStt:
    """Цепочка провайдеров: пробуем по порядку, отдаём первый непустой результат.

    Пустой текст — не сбой: тишину и шум распознавание честно вернёт пустым, и
    второй провайдер не нужен. Сбой (сеть, 5xx, таймаут) — повод для запасного.
    Провайдер, который только что упал, на время убирается из начала цепочки:
    иначе каждая реплика снова ждёт медленный/сломанный сервис.
    """

    def __init__(self, *providers: object) -> None:
        self.providers = [p for p in providers if p is not None and getattr(p, "enabled", False)]
        self._down_until: dict[str, float] = {}

    @property
    def names(self) -> list[str]:
        return [str(getattr(p, "name", "?")) for p in self.providers]

    @property
    def name(self) -> str:
        # ASCII-разделитель: имя уходит в /ready и консоль, стрелка там
        # превращалась в «в†’».
        return ">".join(self.names) or "none"

    @property
    def enabled(self) -> bool:
        return bool(self.providers)

    def status(self) -> dict[str, object]:
        now = time.monotonic()
        return {
            "provider": self.name,
            "enabled": self.enabled,
            "chain": self.names,
            "down": [name for name, until in self._down_until.items() if until > now],
        }

    def _mark_down(self, provider: object, seconds: float) -> None:
        self._down_until[str(getattr(provider, "name", "?"))] = time.monotonic() + seconds

    async def transcribe(self, pcm: bytes, sample_rate: int = 16000, hint: str = "", *, tail: bool = False, language: str = "ru") -> SttResult:
        now = time.monotonic()
        order = [p for p in self.providers if self._down_until.get(str(getattr(p, "name", "?")), 0.0) <= now]
        # Все провайдеры «отдыхают» — всё равно пробуем: лучше шанс, чем молчание.
        if not order:
            order = list(self.providers)
        last: Exception | None = None
        for provider in order:
            started = time.monotonic()
            try:
                result = await provider.transcribe(pcm, sample_rate, hint, tail=tail, language=language)  # type: ignore[attr-defined]
                self._down_until.pop(str(getattr(provider, "name", "?")), None)
                logger.info("STT %s: %.1f с, символов %d", getattr(provider, "name", "?"), time.monotonic() - started, len(result.text))
                return result
            except FalAccessError as exc:
                # Ключ не принят — повторять бессмысленно, второй провайдер нужен надолго.
                self._mark_down(provider, 600)
                last = exc
                logger.warning("STT %s: ключ не принят: %s", getattr(provider, "name", "?"), exc)
            except Exception as exc:
                self._mark_down(provider, 120)
                last = exc
                logger.warning("STT %s не удался (%.1f с): %s", getattr(provider, "name", "?"), time.monotonic() - started, exc)
        raise SttError(str(last or "Распознавание речи не настроено"))


_stt_singleton: FallbackStt | None = None


def make_fal_or_groq() -> FallbackStt:
    """Автовыбор с откатом: Fal (ключ картинок) → Groq, или наоборот, если задан провайдер.

    Экземпляр один на процесс: иначе «провайдер отдыхает» сбрасывалось бы на
    каждом новом звонке, и первая же реплика снова ждала сломанный сервис.
    """
    global _stt_singleton
    if _stt_singleton is not None:
        return _stt_singleton
    from config import settings
    from app.voice.stt import GroqStt

    provider = (settings.STT_PROVIDER or "auto").strip().lower()
    fal = FalStt(settings.IMAGE_API_KEY, settings.IMAGE_BASE_URL, vc.FAL_STT_MODEL, vc.FAL_STT_TIMEOUT) if settings.IMAGE_API_KEY else None
    groq = GroqStt(settings.GROQ_API_KEY) if settings.GROQ_API_KEY else None
    if provider == "groq":
        chain = [groq, fal]
    elif provider == "fal":
        chain = [fal, groq]
    else:
        chain = [fal, groq]
    known = [p for p in chain if p is not None]
    if not known:
        # Понятная ошибка вместо тишины: в сессии это станет «распознавание недоступно».
        _stt_singleton = FallbackStt(GroqStt(""))
    else:
        _stt_singleton = FallbackStt(*known)
    return _stt_singleton

"""Распознавание речи через Fal (fal-ai/whisper).

Зачем: у владельца уже подключён ключ Fal для картинок (`IMAGE_API_KEY`),
отдельный ключ покупать не нужно. Groq остаётся запасным. Ключ только на
бэкенде, в браузер не попадает.

Fal принимает не поток, а готовый файл: 10-секундное окно PCM превращается в
WAV и уходит data-URL. Поэтому задержка чуть выше, чем у Groq, зато цена и
доступность — на уже оплаченном ключе.
"""

from __future__ import annotations

import base64
import logging
import time

from app.voice import config as vc
from app.voice.stt import SttError, SttResult, clean_text, wav_bytes

logger = logging.getLogger(__name__)

FAL_WHISPER = "fal-ai/whisper"


class FalStt:
    """Клиент Fal Whisper с той же подписью, что у GroqStt."""

    def __init__(self, api_key: str, base_url: str = "https://fal.run", model: str = FAL_WHISPER, timeout: float = 20.0) -> None:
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
        data_url = "data:audio/wav;base64," + base64.b64encode(wav).decode("ascii")
        payload = {
            "audio_url": data_url,
            "task": "transcribe",
            "language": language,
            "chunk_level": "none",
            "batch_size": 64,
        }
        if hint:
            payload["prompt"] = hint[:400]
        last: Exception | None = None
        for delay in (0.2, 0.8):
            started = time.monotonic()
            try:
                text = await self._post(payload)
                return SttResult(clean_text(text), "fal", seconds, max(0.0, seconds), 0.0)
            except Exception as exc:
                last = exc
                logger.warning("Fal STT: попытка не удалась (%.1f с): %s", time.monotonic() - started, exc)
                import asyncio

                await asyncio.sleep(delay)
        raise SttError(str(last or "Fal STT недоступен"))

    async def _post(self, payload: dict[str, object]) -> str:
        import httpx

        headers = {"Authorization": f"Key {self.api_key}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(f"{self.base_url}/{self.model}", headers=headers, json=payload)
        if response.status_code >= 400:
            raise SttError(f"Fal {response.status_code}: {response.text[:200]}")
        body = response.json()
        return str(body.get("text") or "")


def make_fal_or_groq():
    """Автовыбор: Fal при наличии ключа картинок, иначе Groq."""
    from config import settings
    from app.voice.stt import GroqStt

    provider = (settings.STT_PROVIDER or "auto").strip().lower()
    if provider == "groq" and settings.GROQ_API_KEY:
        return GroqStt(settings.GROQ_API_KEY)
    if settings.IMAGE_API_KEY:
        return FalStt(settings.IMAGE_API_KEY, settings.IMAGE_BASE_URL, vc.FAL_STT_MODEL, vc.FAL_STT_TIMEOUT)
    return GroqStt(settings.GROQ_API_KEY)

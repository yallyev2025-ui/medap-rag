"""Выбор провайдера распознавания по настройкам (без автоматического отката).

`STT_PROVIDER=deepgram` — только Deepgram: если ключа нет или провайдер отказал,
человек получает понятное сообщение, а не незаметный вызов старого сервиса.
`auto` — Deepgram при наличии ключа, иначе Fal: это нужно только на время
переезда, чтобы деплой без ключа не оставил звонок без распознавания.

Старый `fal_stt.py` остаётся рабочим: откат — смена env и рестарт.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from app.voice import config as vc

logger = logging.getLogger(__name__)

_instance: Any = None
_lock = threading.Lock()


def make_stt() -> Any:
    global _instance
    if _instance is not None:
        return _instance
    with _lock:
        if _instance is not None:
            return _instance
        from config import settings

        provider = (settings.STT_PROVIDER or "auto").strip().lower()
        key = settings.DEEPGRAM_API_KEY or ""
        if provider in {"deepgram", "auto"} and (key or provider == "deepgram"):
            from app.voice.deepgram_stt import DeepgramStt

            _instance = DeepgramStt(
                key,
                rest_url=settings.DEEPGRAM_REST_URL or vc.DEEPGRAM_REST_URL,
                ws_url=settings.DEEPGRAM_WS_URL or vc.DEEPGRAM_WS_URL,
                model=vc.DEEPGRAM_STT_MODEL,
                language=vc.DEEPGRAM_STT_LANGUAGE,
            )
            logger.info(
                "STT: Deepgram %s/%s (%s)",
                vc.DEEPGRAM_STT_MODEL,
                vc.DEEPGRAM_STT_LANGUAGE,
                "включён" if key else "нет ключа",
            )
        else:
            from app.voice.fal_stt import FalStt, FallbackStt

            _instance = FallbackStt(FalStt(settings.IMAGE_API_KEY or ""))
            logger.info("STT: Fal (Deepgram выбран, но ключа нет или STT_PROVIDER=%s)", provider)
        return _instance

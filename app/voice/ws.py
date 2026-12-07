"""WebSocket-эндпоинт голосового режима v2: `wss://<rag-host>/voice/ws?t=…`.

Аутентификация — тот же HMAC-токен, что у страницы `/call` (2 часа). Одно соединение
на сессию. Живёт в том же FastAPI-приложении, что бот и /v1: второй процесс с моделью
Silero не нужен.

Ограничения включены всегда: размер JSON, размер кадра, время жизни, простой,
количество одновременных сессий. При выключенном `VOICE_V2` эндпоинт отвечает
закрытием с кодом 1013 — старый HTTP-путь продолжает работать.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.voice import protocol
from app.voice.call_link import verify_call_token
from app.voice.session import VoiceSession, make_stt
from app.voice.tts import SileroTts

logger = logging.getLogger(__name__)

router = APIRouter()

_active = 0
_active_lock = asyncio.Lock()
_tts: SileroTts | None = None
_tts_lock = asyncio.Lock()


async def _try_acquire(limit: int) -> bool:
    global _active
    async with _active_lock:
        if _active >= limit:
            return False
        _active += 1
        return True


async def _release() -> None:
    global _active
    async with _active_lock:
        _active = max(0, _active - 1)


def _settings():
    from config import settings

    return settings


async def get_tts(settings=None) -> SileroTts:
    """Один экземпляр на процесс: модель Silero грузится ровно один раз."""
    global _tts
    settings = settings or _settings()
    if _tts is None:
        async with _tts_lock:
            if _tts is None:
                _tts = SileroTts(
                    model_id=settings.SILERO_MODEL_ID,
                    fallback_model_id=settings.SILERO_FALLBACK_MODEL_ID,
                    sample_rate=settings.SILERO_SAMPLE_RATE,
                    workers=settings.SILERO_TTS_WORKERS,
                    queue=settings.SILERO_TTS_QUEUE,
                    threads=settings.SILERO_TTS_THREADS,
                    cache_mb=settings.VOICE_TTS_CACHE_MB,
                    max_chars=settings.VOICE_TTS_MAX_CHARS,
                    timeout=settings.VOICE_TTS_TIMEOUT,
                    enabled=settings.VOICE_TTS_MODE == "ws",
                )
    return _tts


async def warmup() -> None:
    """Прогрев в фоне при старте приложения: первый ответ не платит за загрузку весов."""
    settings = _settings()
    if not settings.VOICE_V2 or settings.VOICE_TTS_MODE != "ws":
        return
    try:
        tts = await get_tts(settings)
        await tts.warmup()
        logger.info("Голос v2: TTS прогрет (%s)", tts.stats())
    except Exception as exc:
        logger.warning("Голос v2: прогрев TTS не удался: %s", exc)


def _site_url(settings) -> str:
    return (settings.VOICE_SITE_URL or settings.SLIDES_SITE_URL or "").rstrip("/")


def status() -> dict[str, object]:
    """Готовность голоса для /ready: включён ли путь и загружена ли модель (без загрузки по требованию)."""
    settings = _settings()
    return {
        "enabled": bool(settings.VOICE_V2),
        "tts_mode": settings.VOICE_TTS_MODE,
        "tts": _tts.stats() if _tts is not None else "not_loaded",
        "sessions": _active,
    }


@router.websocket("/voice/ws")
async def voice_ws(ws: WebSocket) -> None:
    settings = _settings()
    if not settings.VOICE_V2:
        await ws.close(code=1013, reason="voice v2 disabled")
        return
    token = ws.query_params.get("t") or ""
    verdict = verify_call_token(settings.SERVICE_TOKEN, token)
    if verdict is None:
        await ws.close(code=1008, reason="bad token")
        return
    site = _site_url(settings)
    if not site:
        await ws.close(code=1011, reason="site url not configured")
        return
    if not await _try_acquire(settings.VOICE_WS_MAX_SESSIONS):
        await ws.close(code=1013, reason="too many sessions")
        return

    session: VoiceSession | None = None
    try:
        await ws.accept()
        mode = ws.query_params.get("mode") or "talk"
        subject = ws.query_params.get("subject")
        persona = ws.query_params.get("persona") or "mentor"
        tts = await get_tts(settings)
        llm = None
        try:
            from app.llm import provider as llm  # запасной OpenAI TTS живёт там же
        except Exception:
            llm = None
        session = VoiceSession(
            ws,
            token,
            verdict,
            mode=mode,
            subject=subject,
            persona=persona,
            site_url=site,
            settings=settings,
            stt=make_stt(settings),
            tts=tts,
            llm=llm,
            glossary=ws.query_params.get("hint") or "",
        )
        await session.hello()
        # VAD грузится в фоне: первые кадры обрабатываются по энергии, затем — моделью.
        asyncio.create_task(session.prepare())
        await _loop(ws, session, settings)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.warning("Голос v2: сессия завершилась ошибкой: %s", exc)
        try:
            await ws.send_json(protocol.error("ws_failed", "Соединение прервалось, переподключитесь.", retryable=True))
        except Exception:
            pass
    finally:
        if session is not None:
            session.closed = True
            await session.close()
        await _release()
        try:
            await ws.close()
        except Exception:
            pass


async def _loop(ws: WebSocket, session: VoiceSession, settings) -> None:
    idle = settings.VOICE_WS_IDLE_MINUTES * 60
    deadline = asyncio.get_running_loop().time() + settings.VOICE_WS_MAX_MINUTES * 60
    while not session.closed:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            await ws.send_json(protocol.error("exam_expired", "Время голосовой сессии закончилось.", turn_id=session.turn_id))
            break
        try:
            message = await asyncio.wait_for(ws.receive(), timeout=min(idle, remaining))
        except asyncio.TimeoutError:
            # Простой дольше лимита: закрываем, клиент переподключится с resumeFrom.
            await ws.close(code=1001, reason="idle")
            return
        if message.get("type") == "websocket.disconnect":
            return
        if message.get("bytes") is not None:
            data = message["bytes"]
            if len(data) > settings.VOICE_WS_MAX_FRAME_BYTES * 4:
                await ws.send_json(protocol.error("ws_failed", "Слишком большой аудиокадр.", retryable=False))
                continue
            await session.feed(data)
            continue
        raw = message.get("text")
        if raw is None:
            continue
        try:
            parsed = protocol.parse(raw, settings.VOICE_WS_MAX_JSON_BYTES)
        except ValueError as exc:
            await ws.send_json(protocol.error("ws_failed", str(exc), retryable=False))
            continue
        await session.handle(parsed)

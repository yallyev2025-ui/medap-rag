"""WebSocket-эндпоинт голосового режима v2: `wss://<rag-host>/voice/ws?t=…`.

Аутентификация — тот же HMAC-токен, что у страницы `/call` (2 часа). Одно соединение
на сессию. Живёт в том же FastAPI-приложении, что бот и /v1: отдельный сервис и
лишний сетевой хоп не нужны.

Ограничения включены всегда: размер JSON, размер кадра, время жизни, простой,
количество одновременных сессий. При выключенном `VOICE_V2` эндпоинт отвечает
закрытием с кодом 1013: другого звонка нет, сайт показывает понятный отказ.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Response, WebSocket, WebSocketDisconnect

from app.voice import audio_store
from app.voice import config as vc
from app.voice import protocol
from app.voice.call_link import verify_call_token
from app.voice.metrics import last_turn, recent_probes
from app.voice.session import VoiceSession, make_stt
from app.voice.tts import get_tts
from app.voice.vad import SileroVad, status as vad_status

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/voice/audio/{name}")
async def voice_audio(name: str) -> Response:
    """Фрагмент речи по короткой ссылке — совместимость со старым Fal-путём.

    Сейчас Deepgram получает PCM напрямую, поэтому ссылка нужна только для
    ручного отката на Fal. Ссылка живёт 5 минут, куки не требуются.
    """
    key = name[:-4] if name.endswith(".wav") else name
    if not (16 <= len(key) <= 64):
        raise HTTPException(status_code=404)
    data = audio_store.get(key)
    if data is None:
        raise HTTPException(status_code=404)
    return Response(content=data, media_type="audio/wav", headers={"cache-control": "no-store"})


_active = 0
_active_lock = asyncio.Lock()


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


_warm_status: dict[str, int] = {"acks": 0, "greetings": 0, "acks_total": 0, "greetings_total": 0}


async def warmup() -> None:
    """Прогрев в фоне при старте приложения: первый ответ не платит за загрузку весов."""
    settings = _settings()
    if not settings.VOICE_V2:
        return
    tts = None
    try:
        tts = get_tts()
        await tts.warmup()
        logger.info("Голос v2: TTS прогрет (%s)", tts.stats())
    except Exception as exc:
        logger.warning("Голос v2: прогрев TTS не удался: %s", exc)
        tts = None
    # Базовые реплики и приветствия под каждый персонаж: после старта и в
    # начале звонка звучат сразу из кэша, не ожидая Fal. Приветствие — тоже
    # готовая фраза, а не ход LLM: иначе на холодном кэше первый звук висел
    # до таймаута (и мог не дойти вовсе).
    if tts is not None:
        try:
            from app.voice.session import PERSONAS

            greetings = list(dict.fromkeys(vc.GREETINGS.values()))
            ack_items = [
                (phrase, persona.voice, persona.rate)
                for persona in PERSONAS.values()
                for phrase in vc.INWORLD_TTS_ACK_PHRASES
            ]
            greet_items = [
                (text, persona.voice, persona.rate)
                for persona in PERSONAS.values()
                for text in greetings
            ]
            acks = await tts.warm_phrases(ack_items)
            greeted = await tts.warm_phrases(greet_items)
            _warm_status.update(
                acks=acks,
                greetings=greeted,
                acks_total=len(ack_items),
                greetings_total=len(greet_items),
            )
            logger.info(
                "Голос v2: в кэше базовых реплик %d/%d, приветствий %d/%d",
                acks,
                len(ack_items),
                greeted,
                len(greet_items),
            )
        except Exception as exc:
            logger.warning("Голос v2: базовые реплики не прогрелись: %s", exc)
    try:
        # VAD нужен, чтобы шум и эхо не запускали реплику; энергия — только запасной путь.
        vad = SileroVad()
        await asyncio.to_thread(vad.load)
    except Exception as exc:
        logger.warning("Голос v2: Silero VAD не загрузился: %s", exc)


def _site_url(settings) -> str:
    return (settings.SLIDES_SITE_URL or "").rstrip("/")


def status() -> dict[str, object]:
    """Готовность голоса для /ready: включён ли путь и загружена ли модель (без загрузки по требованию)."""
    try:
        stt = make_stt().status()
    except Exception as exc:  # не даём /ready упасть из-за настроек распознавания
        stt = {"provider": "?", "enabled": False, "error": str(exc)[:200]}
    # Последние попытки: видно, дошёл ли звук и что ответил провайдер.
    # Самопроверка на встроенном образце отделяет сервер от микрофона клиента.
    stt = {**stt, "recent": recent_probes()}
    return {
        "enabled": bool(_settings().VOICE_V2),
        "tts": get_tts().stats(),
        "tts_warmup": dict(_warm_status),
        "stt": stt,
        "last_turn": last_turn(),
        "vad": vad_status(),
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
    if not await _try_acquire(vc.WS_MAX_SESSIONS):
        await ws.close(code=1013, reason="too many sessions")
        return

    session: VoiceSession | None = None
    try:
        await ws.accept()
        mode = ws.query_params.get("mode") or "talk"
        subject = ws.query_params.get("subject")
        persona = ws.query_params.get("persona") or "mentor"
        tts = get_tts()
        session = VoiceSession(
            ws,
            token,
            verdict,
            mode=mode,
            subject=subject,
            persona=persona,
            site_url=site,
            stt=make_stt(),
            tts=tts,
            glossary=ws.query_params.get("hint") or "",
        )
        await session.hello()
        # VAD грузится в фоне: первые кадры обрабатываются по энергии, затем — моделью.
        asyncio.create_task(session.prepare())
        await _loop(ws, session)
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


async def _loop(ws: WebSocket, session: VoiceSession) -> None:
    idle = vc.WS_IDLE_MINUTES * 60
    deadline = asyncio.get_running_loop().time() + vc.WS_MAX_MINUTES * 60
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
            if len(data) > vc.WS_MAX_FRAME_BYTES * 4:
                await ws.send_json(protocol.error("ws_failed", "Слишком большой аудиокадр.", retryable=False))
                continue
            await session.feed(data)
            continue
        raw = message.get("text")
        if raw is None:
            continue
        try:
            parsed = protocol.parse(raw, vc.WS_MAX_JSON_BYTES)
        except ValueError as exc:
            await ws.send_json(protocol.error("ws_failed", str(exc), retryable=False))
            continue
        await session.handle(parsed)

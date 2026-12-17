"""Сессия голосового разговора v2 (этап 1–3).

Одна WebSocket-сессия = один непрерывный разговор. Клиент присылает PCM16 16 кГц
кадрами, сервер сам решает, когда человек начал и закончил говорить (VAD). Звук
речи сразу уходит в потоковый Deepgram (`nova-3-medical`, `language=multi`),
подтверждённые сегменты копятся, а `Finalize` добирает хвост. Конец реплики
по-прежнему определяет локальный Silero VAD: паузы 2–3 с в длинном ответе не
обрывают ход. Финальный текст уходит в существующий `/api/call/turn` сайта с
`tts=off`: вся логика диалога, экзамена и оценки остаётся там, дублировать её
нельзя. Ответ приходит NDJSON-потоком; сессия отдаёт субтитры, эмоции и
потоковый звук Flux TTS по смысловым фрагментам.

Всё ограничено: одно соединение на токен, таймаут простоя, максимум 30 минут,
буфер речи ≤ 180 с, ограниченная очередь отправки в Deepgram. Ошибка провайдера
не рвёт разговор — она превращается в понятное сообщение и возврат в
`listening`; автоматической смены провайдера нет.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any

import httpx

from app.voice import emotions, protocol, stt as stt_mod
from app.voice import config as vc
from app.voice.deepgram_stt import DeepgramError
from app.voice.metrics import TurnMetrics, record_probe
from app.voice.store import SessionStore, Snapshot
from app.voice.text import split_tts
from app.voice.tts import TtsResult
from app.voice.usage import USAGE
from app.voice.vad import Endpointer, SileroVad, rms as pcm_rms
from app.observability.context import request_context

logger = logging.getLogger(__name__)

AUDIO_CHUNK = 16 * 1024
JSON_AUDIO = "audio"

# Одно хранилище на процесс: переподключение продолжает разговор, но БД не нужна.
STORES = SessionStore()


@dataclass(frozen=True)
class Persona:
    id: str
    voice: str
    openai_voice: str
    rate: float


PERSONAS: dict[str, Persona] = {
    "mentor": Persona("mentor", "eugene", "onyx", 1.0),
    "kind": Persona("kind", "baya", "nova", 0.95),
    "strict": Persona("strict", "aidar", "echo", 0.92),
    "cheerful": Persona("cheerful", "xenia", "shimmer", 1.12),
    "professor": Persona("professor", "kseniya", "fable", 0.88),
}


def persona_of(value: str | None) -> Persona:
    return PERSONAS.get(value or "", PERSONAS["mentor"])


class VoiceSession:
    def __init__(
        self,
        ws: Any,
        token: str,
        claims: dict[str, object],
        *,
        mode: str = "talk",
        subject: str | None = None,
        persona: str = "mentor",
        sample_rate: int = 16000,
        site_url: str,
        stt: Any,
        tts: Any,
        llm: Any = None,
        glossary: str = "",
    ) -> None:
        self.ws = ws
        self.token = token
        self.claims = claims
        self.mode = mode if mode in protocol.MODES else "talk"
        self.subject = subject or (claims.get("subject") if isinstance(claims.get("subject"), str) else None)
        self.persona = persona_of(persona)
        self.rate = self.persona.rate
        self.sample_rate = sample_rate
        self.site_url = site_url.rstrip("/")
        self.stt = stt
        self.tts = tts
        self.llm = llm
        self.glossary = glossary

        self.id = uuid.uuid4().hex[:16]
        self.store_key = SessionStore.key_for(token)
        self.created = time.monotonic()
        self.turn_id = 0
        self.state = "idle"
        self.history: list[dict[str, str]] = []
        self.exam: str | None = None
        self.question: str | None = None
        self.explain_style = "auto"
        self.exam_session: str | None = None
        self.exam_state: dict[str, object] = {"answers": [], "followups": 0}
        self.first_turn = False
        self.greeted = False
        self._recent_speech = b""
        self._recent_at = 0.0
        # Push-to-talk: пока пробел/кнопка нажаты, реплику завершает отпускание,
        # а не тишина. На ноутбуке и ПК это единственный режим.
        self.ptt = False

        self.vad = SileroVad(vc.VAD_THRESHOLD, sample_rate)
        self.energy = not self.vad.ready
        self.end_silence = vc.ENDPOINT_EXAM_MS if self.mode == "exam" else vc.ENDPOINT_TALK_MS
        self.max_speech_s = vc.MAX_SPEECH_EXAM_SECONDS if self.mode == "exam" else vc.MAX_SPEECH_SECONDS
        self.endpointer = Endpointer(
            end_silence_ms=self.end_silence,
            min_speech_ms=vc.VAD_MIN_SPEECH_MS,
            max_speech_ms=int(self.max_speech_s * 1000),
        )
        self._speech_cap = int(self.max_speech_s * sample_rate * 2 * 1.25)
        self._frame = bytearray()
        self._frame_bytes = int(sample_rate * 32 / 1000) * 2
        self._ring: deque[bytes] = deque()
        self._preroll_bytes = int(sample_rate * vc.VAD_PREROLL_MS / 1000) * 2
        self._speech = bytearray()
        self._capturing = False
        self._generation = 0
        self._turn_task: asyncio.Task | None = None
        self._stt_task: asyncio.Task | None = None
        self._cancelled_turn: int | None = None
        self._partials: dict[int, str] = {}
        self._window_seq = 0
        self._window_tasks: set[asyncio.Task] = set()
        self._last_stt_ms = 0.0
        self._last_speech_rms = 0.0
        self._last_transcript = ""
        self._bytes_in = 0
        self._end_reason = "vad"
        self._emo_total = 0
        self._emo_invalid = 0
        self._ctx: Any = None
        self._window_start = 0
        self._window_step = int((vc.EXAM_WINDOW_SECONDS - vc.EXAM_WINDOW_OVERLAP_SECONDS) * sample_rate) * 2
        self._window_size = int(vc.EXAM_WINDOW_SECONDS * sample_rate) * 2
        # Потоковое распознавание (Deepgram): одно соединение на разговор.
        self._stream: Any = None
        self._stream_failed = False
        # Карантин VAD после конца реплики: хвост/эхо не запускают новую.
        self._ignore_vad_until = 0.0
        # Потоковый синтез: канал на персонажа и скорость.
        self._live: Any = None
        self._live_key: tuple[str, float] | None = None
        self._tts_failed_turn: int | None = None
        self.closed = False

    def _cached_phrase(self, text: str) -> TtsResult | None:
        """Готовая короткая реплика из кэша: текущая скорость, затем родная скорость персонажа.

        Прогрев кладёт реплики под `persona.rate`, а клиент присылает `rate` (по
        умолчанию 1.0). Без второй попытки приветствие и «Понял.» не находились
        в кэше для kind/strict/cheerful/professor и молчали.
        """
        lookup = getattr(self.tts, "cached", None)
        if not callable(lookup):
            return None
        rates = [self.rate]
        if abs(self.rate - self.persona.rate) > 0.001:
            rates.append(self.persona.rate)
        for rate in rates:
            result = lookup(text, self.persona.voice, rate)
            if result is not None and result.audio:
                return result
        return None

    async def _notify_tts_failure(self, turn_id: int) -> None:
        """Сказать клиенту, что озвучки не будет, один раз за ход."""
        if self._tts_failed_turn == turn_id:
            return
        self._tts_failed_turn = turn_id
        await self._send(
            protocol.error(
                "tts_failed",
                "Озвучка недоступна — ответ останется текстом.",
                retryable=True,
                turn_id=turn_id,
            )
        )

    # --- отправка -----------------------------------------------------------
    async def _send(self, payload: dict[str, object]) -> None:
        try:
            await self.ws.send_json(payload)
        except Exception:
            self.closed = True

    async def _send_bytes(self, data: bytes) -> None:
        try:
            await self.ws.send_bytes(data)
        except Exception:
            self.closed = True

    async def hello(self) -> None:
        self._restore()
        status = getattr(self.stt, "status", None)
        info = status() if callable(status) else {"provider": getattr(self.stt, "name", "?"), "enabled": bool(getattr(self.stt, "enabled", True))}
        await self._send(
            {
                "t": "session",
                "id": self.id,
                "expiresAt": int(time.time()) + int(vc.WS_MAX_MINUTES * 60),
                "persona": self.persona.id,
                "mode": self.mode,
                "history": self.history[-vc.HISTORY_TURNS:],
                "sampleRate": self.sample_rate,
                # Клиенту — только имя провайдера и включён ли он: по этому
                # видно, настроено ли распознавание, без доступа к логам.
                # Расход и баланс клиенту не нужны.
                "stt": {key: info.get(key) for key in ("provider", "enabled", "model", "language") if key in info},
            }
        )

    async def prepare(self) -> None:
        """Загрузка Silero VAD в отдельном потоке: скачивание весов не должно вешать event loop."""
        if self.vad.ready:
            return
        loaded = await asyncio.to_thread(self.vad.load)
        self.energy = not loaded

    def _restore(self) -> None:
        """Продолжение разговора после обрыва: последние ходы и экзаменационная сессия."""
        snap = STORES.get(self.store_key)
        if snap is None:
            return
        self.history = list(snap.history)[-vc.HISTORY_TURNS:]
        self.turn_id = max(self.turn_id, snap.turn_id)
        if snap.exam:
            self.exam = snap.exam
        if snap.question:
            self.question = snap.question
        if snap.exam_session:
            self.exam_session = snap.exam_session
        if snap.exam_state:
            self.exam_state = snap.exam_state

    def _save(self) -> None:
        STORES.put(
            self.store_key,
            Snapshot(
                history=self.history[-vc.HISTORY_TURNS:],
                exam=self.exam,
                question=self.question,
                exam_session=self.exam_session,
                exam_state=self.exam_state,
                turn_id=self.turn_id,
            ),
        )

    async def _set_state(self, state: str) -> None:
        if self.state == state:
            return
        self.state = state
        await self._send({"t": "state", "state": state, "turnId": self.turn_id})

    def _set_context(self) -> None:
        """Атрибуция расхода (журнал llm): все вызовы внутри сессии — канал ws этого пользователя."""
        if self._ctx is not None:
            return
        ctx = request_context(user_id=str(self.claims.get("tg") or ""), channel="ws", workflow="VOICE_TURN")
        ctx.__enter__()
        self._ctx = ctx

    async def _greet(self) -> None:
        """Короткое приветствие до первого вопроса: текст, эмоция, жест и звук.

        Это не ход LLM: одна готовая фраза. Приветствие не повторяется при
        переподключении (там `resume`) и при смене персонажа в середине
        разговора (история уже не пустая).
        """
        if self.greeted or self.history:
            return
        self.greeted = True
        text = vc.greeting_for(self.mode)
        turn = self.turn_id
        await self._send(
            {
                "t": "emotion",
                "emotion": "joy",
                "intensity": 0.7,
                "style": "warm",
                "gesture": "wave",
                "atChar": 0,
                "turnId": turn,
            }
        )
        await self._send({"t": "sentence", "text": text, "seq": 1, "turnId": turn, "part": "greeting"})
        self.history.append({"role": "assistant", "text": text})
        self.history = self.history[-vc.HISTORY_TURNS:]
        self._save()
        # Приветствие — готовая фраза из кэша (прогрета при старте под каждый
        # голос/темп): первый звук не ждёт Fal. Если кэш ещё пуст — обычный синтез.
        result = self._cached_phrase(text)
        if result is None:
            try:
                # Холодный кэш: не держим цикл WS дольше короткого предела —
                # иначе нельзя перебить или задать новый вопрос.
                result = await asyncio.wait_for(
                    self.tts.synth(text, self.persona.voice, self.rate),
                    timeout=vc.GREETING_TTS_TIMEOUT,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Без озвучки приветствие всё равно видно и машет — это не сбой звонка,
                # но клиент должен знать, что звука не будет.
                logger.warning("Приветствие без звука: %s", exc)
        if result is not None:
            await self._set_state("speaking")
            duration_ms = int(len(result.audio) / 2 / result.sample_rate * 1000) if result.fmt == "pcm16" else 0
            await self._send(
                {
                    "t": JSON_AUDIO,
                    "seq": 1,
                    "format": result.fmt,
                    "sampleRate": result.sample_rate,
                    "durationMs": duration_ms,
                    "text": text,
                    "turnId": turn,
                    "provider": result.provider,
                    "cached": result.cached,
                }
            )
            for offset in range(0, len(result.audio), AUDIO_CHUNK):
                await self._send_bytes(result.audio[offset:offset + AUDIO_CHUNK])
            await self._send({"t": "audio_end", "seq": 1, "turnId": turn})
        else:
            logger.warning("Приветствие осталось без звука: TTS не ответил")
            await self._notify_tts_failure(turn)
        await self._send({"t": "turn_end", "turnId": turn, "reason": "done"})
        await self._set_state("listening")

    # --- входящие сообщения -------------------------------------------------
    async def handle(self, message: protocol.ClientMessage) -> None:
        if message.t == "ping":
            await self._send({"t": "pong", "at": message.at or time.time()})
            return
        if message.t == "start" or message.t == "resume":
            # resume не несёт параметров: иначе он бы стёр восстановленные из
            # хранилища режим, персонажа и экзамен.
            if message.t == "start":
                self.sample_rate = message.sampleRate if 8000 <= message.sampleRate <= 48000 else self.sample_rate
                if message.mode in protocol.MODES:
                    self.mode = message.mode
                    self.end_silence = vc.ENDPOINT_EXAM_MS if self.mode == "exam" else vc.ENDPOINT_TALK_MS
                    self.endpointer.end_silence_ms = self.end_silence
                    self.max_speech_s = vc.MAX_SPEECH_EXAM_SECONDS if self.mode == "exam" else vc.MAX_SPEECH_SECONDS
                    self.endpointer.max_speech_ms = int(self.max_speech_s * 1000)
                    self._speech_cap = int(self.max_speech_s * self.sample_rate * 2 * 1.25)
                self.persona = persona_of(message.persona)
                self.rate = message.rate if 0.7 <= message.rate <= 1.4 else self.persona.rate
                if message.subject:
                    self.subject = message.subject[:120]
                self.exam = (message.exam or "").strip() or None
                self.question = (message.question or "").strip() or None
                self.explain_style = message.explainStyle if message.explainStyle in protocol.EXPLAIN_STYLES else "auto"
                self.first_turn = bool(self.exam) and not self.history
            elif message.resumeFrom is not None:
                self.turn_id = max(self.turn_id, int(message.resumeFrom))
            self._set_context()
            self._save()
            await self._set_state("listening")
            # Приветствие — только на новом разговоре: `resume` после обрыва
            # не должен здороваться второй раз.
            if message.t == "start":
                await self._greet()
            return
        if message.t == "rate":
            # Скорость диктора меняется на ходу: следующий синтез уже с ней.
            if 0.7 <= message.rate <= 1.4:
                self.rate = message.rate
            return
        if message.t == "ptt_start":
            self.ptt = True
            await self._begin_speech("ptt")
            return
        if message.t == "ptt_end":
            self.ptt = False
            await self._end_speech("ptt", ptt=True)
            return
        if message.t == "speech_start":
            # Клиентский VAD заметил речь раньше серверного: начинаем не ждать.
            if not self.endpointer.active:
                await self._begin_speech("client")
            return
        if message.t == "cancel":
            await self.cancel(message.reason, message.turnId)
            return
        if message.t == "text":
            text = message.text.strip()[:3000]
            if text:
                await self._cancel_turn("user")
                self.turn_id += 1
                self._turn_task = asyncio.create_task(self._run_turn(text, self.turn_id))

    async def cancel(self, reason: str = "user", turn_id: int | None = None) -> None:
        if turn_id is not None and turn_id != self.turn_id:
            return
        self._cancelled_turn = self.turn_id
        await self._cancel_turn(reason)
        await self._set_state("listening")

    async def _cancel_turn(self, reason: str) -> None:
        task = self._turn_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._turn_task = None

    async def close(self) -> None:
        """Обрыв соединения: отменяем текущий ход и ожидающую расшифровку, чтобы не копить задачи."""
        self.closed = True
        self._save()
        await self._cancel_turn("error")
        if self._ctx is not None:
            self._ctx.__exit__(None, None, None)
            self._ctx = None
        task = self._stt_task
        if task and not task.done():
            task.cancel()
        await self._close_stream()
        await self._drop_live()

    # --- приём PCM и VAD ----------------------------------------------------
    async def feed(self, data: bytes) -> None:
        """Бинарный кадр. VAD работает по 32 мс; речь копится вместе с pre/post-roll."""
        if self.closed or not data:
            return
        self._bytes_in += len(data)
        self._frame.extend(data)
        while len(self._frame) >= self._frame_bytes:
            frame = bytes(self._frame[:self._frame_bytes])
            del self._frame[:self._frame_bytes]
            await self._frame_step(frame)

    async def _frame_step(self, frame: bytes) -> None:
        prob = self.vad.prob(frame)
        voiced = prob >= (0.25 if self.energy else vc.VAD_THRESHOLD)
        if self.ptt:
            # Пробел/кнопка: копим всё, что говорят, и не режем по тишине.
            if self._capturing:
                self._speech.extend(frame)
                self._stream_send(frame)
                self._maybe_window()
                if len(self._speech) > self._speech_cap:
                    await self._end_speech("overflow", ptt=self.ptt)
            return
        # Хвост той же фразы/эхо после PTT или конца реплики не должен
        # запускать новую реплику и отменять ответ.
        if time.monotonic() < self._ignore_vad_until:
            return
        event = self.endpointer.feed(voiced, 32)
        # Ответ длиной 20–60 с не должен обрываться на паузе 2–3 с. Как только
        # человек говорит дольше 8 с, ждём тишину 2,5 с; короткие реплики
        # остаются быстрыми (0,8 с в разговоре, 3 с в экзамене).
        if self.endpointer.active and self.endpointer.speech_ms >= vc.ENDPOINT_LONG_AFTER_MS:
            self.endpointer.end_silence_ms = max(self.endpointer.end_silence_ms, vc.ENDPOINT_LONG_PAUSE_MS)
        if not self.endpointer.active:
            self._remember_preroll(frame)
        if event == "start":
            if self.state == "speaking":
                # Свой голос из динамика не должен обрывать ответ. Настоящее
                # перебивание приходит командой `speech_start` от клиента,
                # где есть порог громкости и проверка на эхо.
                self.endpointer.reset()
                self._capturing = False
                self._speech.clear()
                return
            # Сначала готовим канал и отправляем pre-roll, и только потом
            # добавляем текущий кадр. Иначе первый voiced-кадр улетел бы в
            # старое соединение и потребовал лишний Finalize.
            await self._begin_speech()
        if self.endpointer.active:
            self._speech.extend(frame)
            self._stream_send(frame)
            self._maybe_window()
            if len(self._speech) > self._speech_cap:
                # Страховка от утечки: буфер не должен расти бесконечно. В экзамене
                # потолок — 12,5 минут речи, обычный разговор — 30 секунд.
                await self._end_speech("overflow", ptt=self.ptt)
        elif event == "end":
            await self._end_speech("vad")

        elif event == "max":
            await self._end_speech("max")

    def _remember_preroll(self, frame: bytes) -> None:
        self._ring.append(frame)
        while sum(len(f) for f in self._ring) > self._preroll_bytes:
            self._ring.popleft()

    async def _begin_speech(self, source: str = "vad") -> None:
        if self._capturing:
            return
        self._capturing = True
        # Пока открываем канал, новые кадры не должны улетать в старое
        # соединение: они копятся в `_speech` и уйдут пачкой после reset.
        self._stream_failed = True
        self._generation += 1
        self._partials = {}
        self._window_seq = 0
        self._window_start = 0
        if self.mode == "exam":
            self._window_size = int(vc.EXAM_WINDOW_SECONDS * self.sample_rate) * 2
            self._window_step = int((vc.EXAM_WINDOW_SECONDS - vc.EXAM_WINDOW_OVERLAP_SECONDS) * self.sample_rate) * 2
        elif self.ptt:
            # Пока кнопка зажата, распознаём уже накопленную речь кусками:
            # после отпускания останется только последний хвост.
            self._window_size = int(vc.PTT_WINDOW_SECONDS * self.sample_rate) * 2
            self._window_step = int((vc.PTT_WINDOW_SECONDS - vc.PTT_WINDOW_OVERLAP_SECONDS) * self.sample_rate) * 2
        else:
            self._window_size = int(vc.MAX_SPEECH_SECONDS * self.sample_rate) * 2
            self._window_step = self._window_size
        existing = bytes(self._speech)
        streaming = bool(getattr(self.stt, "streaming", False))
        # Продолжение мысли: если человек задумался и заговорил снова в течение
        # нескольких секунд, склеиваем звук с прошлой репликой и распознаём
        # целиком. В потоковом режиме прошлая реплика уже распознана и закрыта —
        # склейка дала бы дубль, поэтому работает только батч-путь.
        continuation = bool(self._recent_speech) and time.monotonic() - self._recent_at <= vc.CONTINUATION_WINDOW_SECONDS and not streaming
        if continuation:
            existing = self._recent_speech + existing
            # Звук уже вошёл в новую реплику: старый STT не должен прислать
            # дубль или устаревший текст, пока распознаётся объединённая фраза.
            task = self._stt_task
            if task is not None and not task.done():
                task.cancel()
        self._recent_speech = b""
        self._recent_at = 0.0
        record_probe("begin", mode=self.mode, source=source, continuation=continuation)
        self._speech = bytearray(b"".join(self._ring) + existing)
        self._ring.clear()
        self.endpointer.active = True
        self.endpointer.end_silence_ms = self.end_silence
        self.endpointer.speech_ms = 0
        self.endpointer.silence_ms = 0
        # ВАЖНО: старт новой реплики не отменяет текущий ответ. Перебивание
        # приходит явной командой cancel/speech_start от клиента или
        # подтверждается финальным текстом новой реплики. Иначе хвост/эхо
        # после PTT убивает ответ до того, как бот успел заговорить.
        if streaming:
            await self._open_stream()
            if self._stream is not None:
                # Преролл (300 мс) уже накоплен локально — отправляем его сразу,
                # иначе Deepgram не услышит начало первой фразы.
                self._stream.send(bytes(self._speech))
                self._stream_failed = False
            else:
                self._stream_failed = True

    async def _end_speech(self, how: str, *, ptt: bool = False) -> None:
        self._end_reason = how
        self._capturing = False
        self.endpointer.active = False
        self.endpointer.reset()
        # Карантин от хвоста/эха после конца реплики.
        self._ignore_vad_until = time.monotonic() + (vc.VAD_TAIL_COOLDOWN_S if ptt else vc.VAD_END_COOLDOWN_S)
        speech = bytes(self._speech)
        self._speech = bytearray()
        if how == "overflow":
            speech = speech[-self._window_size:] if len(speech) > self._window_size else speech
        duration = len(speech) / 2 / self.sample_rate
        self._last_speech_rms = pcm_rms(speech)
        stream = self._stream if not self._stream_failed else None
        streaming = stream is not None
        if streaming:
            # Поток на реплику: забираем его у сессии, чтобы новые кадры не
            # попали в старый ход; _emit_stream сам закроет соединение.
            self._stream = None
            self._stream_failed = True
        if duration * 1000 < vc.VAD_MIN_SPEECH_MS:
            record_probe("too_short", mode=self.mode, ms=round(duration * 1000))
            if streaming:
                self._stt_task = asyncio.create_task(self._drain_stream(stream))
            return
        if not getattr(self.stt, "enabled", True):
            # Ключей распознавания нет: это не «вы тихо говорите», а сбой настройки.
            # Сказать честно один раз на реплику, а не повторять «не расслышал».
            record_probe("disabled", mode=self.mode, ms=round(duration * 1000))
            if streaming:
                self._stt_task = asyncio.create_task(self._drain_stream(stream))
            await self._send(protocol.error("stt_unavailable", "Распознавание речи сейчас недоступно. Попробуйте позже.", retryable=True))
            await self._set_state("listening")
            return
        if stt_mod.silence(speech) and not streaming:
            record_probe("silence", mode=self.mode, ms=round(duration * 1000), rms=round(self._last_speech_rms, 4))
            # Не молчим: VAD сработал, но звука мало. В потоковом режиме этот
            # путь не используется — Deepgram сам решит, есть ли там речь.
            await self._send(protocol.error("stt_empty", "Не расслышал: говорите ближе к микрофону.", retryable=True))
            return
        if self.mode != "exam" and not ptt and not streaming:
            # Экзамен и PTT не склеиваем: каждое нажатие — отдельная реплика.
            # В обычном VAD-разговоре окно 3 с закрывает «я ещё думаю».
            self._recent_speech = speech
            self._recent_at = time.monotonic()
        generation = self._generation
        if streaming:
            # Потоковый путь: Finalize добирает хвост, подтверждённые сегменты
            # уже накоплены. Задача отдельная, чтобы приём аудио не ждал.
            self._stt_task = asyncio.create_task(self._emit_stream(generation, speech, duration, stream))
            return
        # PTT уже распознал накопленные куски во время удержания кнопки —
        # здесь достаточно последнего хвоста. Если какое-то окно не успело
        # или вернуло пусто, распознаём всю реплику целиком: лучше чуть
        # медленнее, чем потерять середину фразы.
        whole = self.mode != "exam" and not ptt
        if ptt and not whole:
            pending = [task for task in self._window_tasks if not task.done()]
            if pending:
                await asyncio.wait(pending, timeout=min(4.0, vc.FAL_STT_TIMEOUT))
            if len(self._partials) < self._window_seq or any(not task.done() for task in self._window_tasks):
                whole = True
        tail_start = 0 if whole else self._window_start
        tail = speech[tail_start:] if tail_start < len(speech) else b""
        await self._emit_tail(generation, tail, whole=whole)

    def _maybe_window(self) -> None:
        # В потоковом режиме окна не нужны: звук уже ушёл в Deepgram.
        if self._stream is not None and not self._stream_failed:
            return
        # В обычном VAD-разговоре реплика короткая и уходит одним куском.
        # В PTT и экзамене копим окна: PTT — чтобы ответить сразу после
        # отпускания, экзамен — чтобы показывать промежуточный текст.
        if self.mode != "exam" and not self.ptt:
            return
        while len(self._speech) - self._window_start >= self._window_size:
            window = bytes(self._speech[self._window_start:self._window_start + self._window_size])
            self._window_start += self._window_step
            generation = self._generation
            index = self._window_seq
            self._window_seq += 1
            task = asyncio.create_task(self._stt_window(generation, window, index))
            self._window_tasks.add(task)
            task.add_done_callback(self._window_tasks.discard)

    def _stream_send(self, frame: bytes) -> None:
        stream = self._stream
        if stream is not None and not self._stream_failed:
            stream.send(frame)

    async def _open_stream(self) -> None:
        """Свежее соединение Deepgram на каждую реплику.

        Раньше соединение жило весь разговор, и если Deepgram закрывал его в
        простое, следующая реплика уходила в мёртвый сокет и ждала запасного
        распознавания. Новое соединение на реплику надёжнее и не добавляет
        задержки: handshake идёт, пока человек ещё говорит.
        """
        if self._stream is not None:
            await self._close_stream()
        try:
            self._stream = await self.stt.open_stream(self._hint(), self.sample_rate, on_interim=self._stream_partial)
            self._stream_failed = False
            record_probe("stream_open", mode=self.mode, sample_rate=self.sample_rate)
        except Exception as exc:
            self._stream = None
            self._stream_failed = True
            record_probe("stream_error", mode=self.mode, error=str(exc)[:200])
            logger.warning("Deepgram STT не подключился: %s", exc)

    async def _close_stream(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                await stream.close()
            except Exception as exc:
                logger.debug("Deepgram STT: закрытие: %s", exc)

    async def _drain_stream(self, stream: Any) -> None:
        """Реплика отброшена (слишком коротко): закрыть соединение без Finalize."""
        if stream is None:
            return
        try:
            await stream.close()
        except Exception as exc:
            logger.debug("Deepgram STT: закрытие отброшенной реплики: %s", exc)

    async def _stream_partial(self, text: str) -> None:
        clean = text.strip()
        if not clean or self.state in {"thinking", "speaking"}:
            return
        await self._send({"t": "partial", "text": clean, "stable": False})

    async def _emit_stream(self, generation: int, speech: bytes, duration: float, stream: Any) -> None:
        """Конец реплики: Finalize → подтверждённые сегменты → (при пустоте) батч."""
        started = time.monotonic()
        text = ""
        used_stream = False
        broken = stream is not None and not stream.alive
        if broken:
            # Соединение умерло посреди реплики: уже подтверждённые сегменты
            # могут быть неполными. Распознаём всю запись заново тем же
            # Deepgram, а не теряем хвост и не склеиваем дубли. Секунды
            # потоковой попытки тоже были списаны — учитываем их.
            USAGE.stt(duration, keyterms=bool(stream and stream.keyterms))
            record_probe("stream_broken", mode=self.mode, bytes=len(speech))
        try:
            if stream is not None and not broken:
                try:
                    text = await stream.finalize()
                    used_stream = bool(text.strip())
                    if used_stream and not stream.alive:
                        # Соединение закрылось прямо во время Finalize: хвост мог
                        # не дойти. Не рискуем — распознаем всю запись батчем.
                        USAGE.stt(duration, keyterms=bool(stream.keyterms))
                        broken = True
                        text = ""
                        used_stream = False
                        record_probe("stream_broken", mode=self.mode, bytes=len(speech))
                except Exception as exc:
                    logger.warning("Deepgram STT: Finalize не удался: %s", exc)
                    record_probe("stream_finalize_error", mode=self.mode, error=str(exc)[:200])
        finally:
            if stream is not None:
                try:
                    await stream.close()
                except Exception as exc:
                    logger.debug("Deepgram STT: закрытие после реплики: %s", exc)
        if broken or not text.strip():
            # Finalize не успел или соединение оборвалось: добираем ту же
            # реплику тем же провайдером. Это не откат на старого провайдера —
            # 20–60-секундный ответ не должен теряться из-за последнего кадра.
            record_probe("stream_empty", mode=self.mode, bytes=len(speech))
            try:
                result = await self.stt.transcribe(speech, self.sample_rate, self._hint(), tail=True)
                text = result.text
            except DeepgramError as exc:
                logger.warning("Deepgram STT (батч): %s", exc)
                USAGE.error(f"stt_batch_{exc.status or 'error'}")
                if generation == self._generation:
                    await self._send(protocol.error("stt_unavailable", exc.friendly, retryable=exc.retryable))
                    await self._set_state("listening")
                return
            except Exception as exc:
                logger.warning("STT хвоста не удался: %s", exc)
                if generation == self._generation:
                    await self._send(protocol.error("stt_unavailable", "Распознавание речи сейчас недоступно. Попробуйте ещё раз через минуту.", retryable=True))
                    await self._set_state("listening")
                return
        else:
            USAGE.stt(duration, keyterms=bool(stream and stream.keyterms))

        elapsed = round((time.monotonic() - started) * 1000)
        if not text.strip():
            record_probe("empty", mode=self.mode, bytes=len(speech), ms=elapsed)
            if generation == self._generation:
                await self._send(protocol.error("stt_empty", "Не расслышал: говорите ближе к микрофону.", retryable=True))
                await self._set_state("listening")
            return
        self._last_stt_ms = elapsed
        record_probe("ok", mode=self.mode, bytes=len(speech), chars=len(text), ms=elapsed, stream=used_stream)
        await self._deliver_final(text, generation != self._generation)

    async def _deliver_final(self, final: str, stale: bool) -> None:
        """Готовый текст реплики → сайт → ответ. Поздний текст не выбрасываем."""
        # Поздний финал прошлой реплики, когда человек уже говорит новую,
        # не должен запускать ответ поверх новой речи.
        if stale and self._capturing:
            record_probe("stale", mode=self.mode, chars=len(final))
            return
        # Два хода одновременно не должны звучать: если предыдущий ответ ещё
        # идёт, новая распознанная реплика его заменяет (это перебивание).
        if self._turn_task is not None and not self._turn_task.done():
            await self._cancel_turn("barge_in")
        if not stale:
            self._generation += 1
            self._partials = {}
        self.turn_id += 1
        self._cancelled_turn = None
        self._last_transcript = final
        await self._send({"t": "transcript", "text": final, "final": True, "turnId": self.turn_id})
        self._turn_task = asyncio.create_task(self._run_turn(final, self.turn_id))

    def _merged_partials(self) -> str:
        merged = ""
        for index in sorted(self._partials):
            merged = stt_mod.merge_texts(merged, self._partials[index])
        return merged

    async def _stt_window(self, generation: int, pcm: bytes, index: int) -> None:
        if not pcm:
            return
        try:
            result = await self.stt.transcribe(pcm, self.sample_rate, self._hint(), tail=False)
        except Exception as exc:
            logger.warning("STT окна не удался: %s", exc)
            return
        if generation != self._generation or not result.text:
            return
        self._partials[index] = result.text
        await self._send({"t": "partial", "text": self._merged_partials().strip(), "stable": True})

    async def _emit_tail(self, generation: int, pcm: bytes, whole: bool = False) -> None:
        async def worker() -> None:
            text = ""
            started = time.monotonic()
            # Дожидаемся окон, которые ещё распознаются: иначе последние слова
            # потеряются между окном и хвостом.
            pending = [task for task in self._window_tasks if not task.done()]
            if pending:
                # Ждём окна не дольше 3 с: раньше здесь стояло 30 с, и при
                # медленном провайдере человек ждал ответа полминуты. Хвост
                # всё равно покрывает последние слова, а опоздавшие окна
                # отбрасываются по generation.
                await asyncio.wait(pending, timeout=min(3.0, vc.STT_TIMEOUT_TAIL))
            partials = [] if whole else [self._partials[i] for i in sorted(self._partials)]
            if pcm:
                try:
                    result = await self.stt.transcribe(pcm, self.sample_rate, self._hint(), tail=True)
                    text = result.text
                except Exception as exc:
                    logger.warning("STT хвоста не удался (%s): %s", getattr(self.stt, "name", "?"), exc)
                    elapsed = round((time.monotonic() - started) * 1000)
                    record_probe("error", mode=self.mode, bytes=len(pcm), partials=len(partials), ms=elapsed, error=str(exc)[:300])
                    if not partials:
                        # Пока распознавание шло, человек мог начать новую
                        # реплику. Её ошибку не приписываем прошлому ходу.
                        if generation == self._generation:
                            # Это сбой распознавания, а не тихая речь:
                            # «говорите ближе» здесь только путает. Для
                            # Deepgram показываем его понятную причину.
                            if isinstance(exc, DeepgramError):
                                message, retryable = exc.friendly, exc.retryable
                            else:
                                message, retryable = "Распознавание речи сейчас недоступно. Попробуйте ещё раз через минуту.", True
                            await self._send(protocol.error("stt_unavailable", message, retryable=retryable))
                            await self._set_state("listening")
                        return
            # Успешный текст не выбрасываем, даже если человек уже начал новую
            # фразу: он это сказал, и при медленном STT именно здесь терялись
            # целые реплики. Для устаревшей реплики берём только её хвост, без
            # частичных окон уже новой фразы.
            stale = generation != self._generation
            if stale:
                partials = []
                parts = [text] if text else []
            else:
                parts = [p for p in partials + ([text] if text else []) if p]
            final = ""
            for part in parts:
                final = stt_mod.merge_texts(final, part)
            elapsed = round((time.monotonic() - started) * 1000)
            if not final:
                record_probe("empty", mode=self.mode, bytes=len(pcm), partials=len(partials), ms=elapsed)
                if generation == self._generation:
                    await self._send(protocol.error("stt_empty", "Не расслышал: говорите ближе к микрофону.", retryable=True))
                    await self._set_state("listening")
                return
            self._last_stt_ms = (time.monotonic() - started) * 1000
            record_probe("late" if stale else "ok", mode=self.mode, bytes=len(pcm), chars=len(final), ms=elapsed)
            # Поздние окна этой же реплики больше не должны присылать partial:
            # финальный текст уже готов и уходит на сайт. Для устаревшей
            # реплики поколение уже новое — его не сдвигаем и частичные окна
            # новой фразы не чистим.
            await self._deliver_final(final, stale)

        self._stt_task = asyncio.create_task(worker())

    def _hint(self) -> str:
        # Deepgram: термины только из предмета/вопроса текущего хода, без
        # предыдущего ответа студента — Keyterm Prompting не должен плавать
        # от реплики к реплике и тратить лимит на случайные слова.
        if getattr(self.stt, "name", "") == "deepgram":
            glossary = (self.glossary or self.subject or "").strip()
            question = (self.question or "").strip()
            return " ".join(part for part in (glossary, question) if part)[:1500]
        # Старый Whisper-путь: термины из прошлой реплики студента помогают
        # продолжить фразу после паузы.
        tail = next((item["text"] for item in reversed(self.history) if item.get("role") == "student"), "")
        # Предмет/тема — тоже подсказка распознаванию: без неё Whisper слышит
        # «анемия» как «аниме». Свой глоссарий важнее, предмет — запасной.
        glossary = self.glossary or (self.subject or "")
        return stt_mod.hint_prompt(glossary, tail)

    # --- ход диалога --------------------------------------------------------
    async def _run_turn(self, text: str, turn_id: int) -> None:
        metrics = TurnMetrics(self.id, turn_id, self.mode)
        metrics.mark("text_ready")
        metrics.set("stt_ms", round(self._last_stt_ms))
        metrics.set("stt_provider", getattr(self.stt, "name", "?"))
        metrics.set("chars", len(text))
        metrics.set("speech_rms", round(self._last_speech_rms, 4))
        metrics.set("vad_end_ms", self.end_silence)
        metrics.set("bytes_in", self._bytes_in)
        metrics.set("explain_style", self.explain_style)
        metrics.set("end_reason", self._end_reason)
        self._emo_total = 0
        self._emo_invalid = 0
        await self._set_state("thinking")
        if self._cancelled_turn == turn_id:
            return
        # Базовая реплика («Понял.» и т.п.) звучит сразу, пока сайт и модель
        # думают. Она уже в кэше с прогрева при старте — ноль ожидания Fal.
        ack_seq = await self._send_ack(turn_id, metrics)
        if self._cancelled_turn == turn_id:
            return
        self.history.append({"role": "student", "text": text})
        self.history = self.history[-vc.HISTORY_TURNS:]
        self._save()

        form: dict[str, str] = {
            "t": self.token,
            "text": text,
            "voice": self.persona.openai_voice,
            "history": json.dumps(self.history[:-1][-12:], ensure_ascii=False),
            "tts": "off",
            "persona": self.persona.id,
            "mode": self.mode,
        }
        if self.subject:
            form["subject"] = self.subject
        if self.mode == "exam" and self.exam:
            form["exam"] = self.exam
            form["examState"] = json.dumps(self.exam_state, ensure_ascii=False)
            if self.exam_session:
                form["voiceSession"] = self.exam_session
            if self.first_turn:
                form["first"] = "1"
                self.first_turn = False
        # Стиль и режим — на сервер сайта: конспект и роль агента A выбираются там (этап 3b).
        form["explainStyle"] = self.explain_style

        said: list[str] = []
        finished = False
        # Чтение ответа сайта и озвучка развязаны: поток читается непрерывно,
        # а TTS-воркер берёт готовые фразы из очереди. Раньше бот ждал полной
        # озвучки куска, останавливая чтение NDJSON и саму модель.
        say_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        async def tts_worker() -> None:
            worker_seq = ack_seq
            while True:
                item = await say_queue.get()
                if item is None:
                    return
                worker_seq = await self._say(item, turn_id, worker_seq, metrics, said)

        worker = asyncio.create_task(tts_worker())
        stream_ok = False
        first_say = False
        timeout = httpx.Timeout(connect=5.0, read=200.0, write=10.0, pool=5.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream("POST", f"{self.site_url}/api/call/turn", data=form) as response:
                    # Заголовки сайта: сюда входит загрузка конспекта. Разница с
                    # first_token_ms — это ответ модели до первого say.
                    metrics.mark("site_headers")
                    if response.status_code != 200:
                        body = (await response.aread()).decode("utf-8", "ignore")[:300]
                        logger.warning("call/turn %s: %s", response.status_code, body)
                        detail = ""
                        try:
                            parsed_body = json.loads(body)
                            detail = str(parsed_body.get("error") or "")
                        except (ValueError, AttributeError):
                            detail = ""
                        code = "budget_exhausted" if response.status_code == 402 else "call_failed"
                        await self._send(
                            protocol.error(
                                code,
                                detail or "Не получилось ответить, попробуйте ещё раз.",
                                retryable=response.status_code in (402, 429) or response.status_code >= 500,
                                turn_id=turn_id,
                            )
                        )
                        await self._send({"t": "turn_end", "turnId": turn_id, "reason": "error"})
                        await self._set_state("listening")
                        return
                    async for line in response.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        kind = event.get("t")
                        if kind == "say":
                            if not first_say:
                                first_say = True
                                metrics.mark("first_token")
                            say_queue.put_nowait(event)
                        elif kind == "stage":
                            # Сайт сообщает, сколько заняла загрузка конспекта.
                            if "contextMs" in event:
                                metrics.set("site_context_ms", event.get("contextMs"))
                        elif kind == "heard":
                            heard = str(event.get("text") or "")
                            # Сайт присылает тот же транскрипт (иногда исправленный).
                            # Одинаковый второй раз не отправляем — в чате была
                            # двойная строка. Исправленный — заменяет первую.
                            if heard and heard != self._last_transcript:
                                self._last_transcript = heard
                                await self._send({"t": "transcript", "text": heard, "final": True, "turnId": turn_id})
                        elif kind == "session":
                            self.exam_session = str(event.get("id") or "") or None
                        elif kind == "exam":
                            self.exam_state = {
                                "answers": event.get("answers") or self.exam_state.get("answers") or [],
                                "followups": event.get("followups", self.exam_state.get("followups", 0)),
                            }
                            await self._send(
                                {
                                    "t": "exam",
                                    "state": event.get("state"),
                                    "answers": self.exam_state["answers"],
                                    "followups": self.exam_state["followups"],
                                    "score": event.get("score"),
                                    "missed": event.get("missed"),
                                    "fix": event.get("fix"),
                                    "turnId": turn_id,
                                }
                            )
                            if event.get("state") == "finished":
                                finished = True
                            self._save()
                        elif kind == "done":
                            metrics.set("cost_usd", event.get("costUsd"))
                            metrics.set("gap", bool(event.get("gap")))
                        elif kind == "error":
                            await self._send(protocol.error("llm_failed", str(event.get("message") or "Сбой разговора"), retryable=True, turn_id=turn_id))
            # Поток текста закончился: дочитываем очередь озвучки и только
            # потом закрываем ход. Чтение при этом уже не тормозило модель.
            say_queue.put_nowait(None)
            await worker
            stream_ok = True
        except asyncio.CancelledError:
            if not worker.done():
                worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            # Перебили: в историю попадает только то, что ассистент успел
            # произнести. Иначе следующий ход выглядит так, будто он не помнит
            # собственную недосказанную реплику.
            partial = " ".join(said).strip()
            last = self.history[-1] if self.history else None
            if partial and not (last and last.get("role") == "assistant" and last.get("text") == partial):
                self.history.append({"role": "assistant", "text": partial})
                self.history = self.history[-vc.HISTORY_TURNS:]
                self._save()
            metrics.set("cancelled", True)
            metrics.set("emotions", self._emo_total)
            metrics.set("emotion_invalid", self._emo_invalid)
            metrics.emit()
            await self._send({"t": "turn_end", "turnId": turn_id, "reason": "cancelled"})
            raise
        except Exception as exc:
            logger.warning("Ход разговора не удался: %s", exc)
            if not worker.done():
                worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            metrics.set("error", str(exc)[:120])
            await self._send(protocol.error("llm_failed", "Связь с ответом прервалась, попробуйте ещё раз.", retryable=True, turn_id=turn_id))
        finally:
            if not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

        if not stream_ok:
            metrics.set("emotions", self._emo_total)
            metrics.set("emotion_invalid", self._emo_invalid)
            metrics.emit()
            return

        answer = " ".join(said).strip()
        if answer:
            self.history.append({"role": "assistant", "text": answer})
            self.history = self.history[-vc.HISTORY_TURNS:]
        self._save()
        metrics.set("emotions", self._emo_total)
        metrics.set("emotion_invalid", self._emo_invalid)
        metrics.emit()
        if self._cancelled_turn == turn_id:
            return
        await self._send({"t": "turn_end", "turnId": turn_id, "reason": "exam_finished" if finished else "done"})
        await self._set_state("listening")

    async def _send_ack(self, turn_id: int, metrics: TurnMetrics) -> int:
        """Сразу после речи — короткое «Понял.» из кэша, пока думает модель.

        Берём только готовое из кэша: если прогрева ещё не было, молчим и не
        задерживаем запрос к сайту. Возвращает занятый seq (0 — не отправляли).
        """
        if self.mode == "exam":
            return 0
        phrases = vc.INWORLD_TTS_ACK_PHRASES
        if not phrases:
            return 0
        # Реплики чередуются по кругу, чтобы одно и то же слово не бесило.
        phrase = phrases[(max(1, turn_id) - 1) % len(phrases)]
        result = self._cached_phrase(phrase)
        if result is None or not result.audio:
            return 0
        self._mark_first_audio(metrics, 1, ack=True)
        await self._set_state("speaking")
        duration_ms = int(len(result.audio) / 2 / result.sample_rate * 1000) if result.fmt == "pcm16" else 0
        await self._send(
            {
                "t": JSON_AUDIO,
                "seq": 1,
                "format": result.fmt,
                "sampleRate": result.sample_rate,
                "durationMs": duration_ms,
                "text": phrase,
                "turnId": turn_id,
                "provider": result.provider,
                "cached": True,
            }
        )
        for offset in range(0, len(result.audio), AUDIO_CHUNK):
            if self._cancelled_turn == turn_id:
                return 1
            await self._send_bytes(result.audio[offset:offset + AUDIO_CHUNK])
        await self._send({"t": "audio_end", "seq": 1, "turnId": turn_id})
        await self._set_state("thinking")
        return 1

    async def _say(self, event: dict[str, Any], turn_id: int, seq: int, metrics: TurnMetrics, said: list[str]) -> int:
        raw = str(event.get("text") or "").strip()
        if not raw:
            return seq
        parsed = emotions.parse(raw)
        clean = parsed.text.strip()
        if not clean:
            return seq
        self._emo_total += len(parsed.cues)
        self._emo_invalid += parsed.invalid
        for cue in parsed.cues:
            await self._send(emotions.to_wire(cue, turn_id))

        # Первый звук должен появиться как можно раньше. Режем по предложениям
        # (а не по 5 слов), чтобы не сбрасывать интонацию; куски одного ответа
        # синтезируются параллельно (Inworld через Fal), звук уходит по порядку
        # с первого готового. Потоковый канал провайдера (если появится) идёт
        # без параллельного батча — двойной оплаты нет.
        chunks = [chunk for chunk in (split_tts(clean, limit=vc.TTS_CHUNK_CHARS) or [clean]) if chunk]
        live = await self._live_tts()
        retry_live = True
        sem = asyncio.Semaphore(vc.INWORLD_TTS_CONCURRENCY)

        async def synth(chunk: str):
            async with sem:
                return await self.tts.synth(chunk, self.persona.voice, self.rate)

        # Никаких параллельных запросов к Deepgram: при живом канале батч-задачи
        # не создаются вовсе, иначе каждый фрагмент синтезировался бы дважды.
        tasks = [] if live is not None else [asyncio.create_task(synth(chunk)) for chunk in chunks]
        try:
            for index, chunk in enumerate(chunks):
                seq += 1
                await self._send({"t": "sentence", "text": chunk, "seq": seq, "turnId": turn_id, "part": event.get("part")})
                said.append(chunk)
                if self._cancelled_turn == turn_id:
                    return seq
                if live is not None:
                    try:
                        sent = await self._stream_chunk(live, chunk, seq, turn_id, metrics)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning("Потоковый TTS не удался: %s", exc)
                        sent = 0
                    if not sent and retry_live:
                        # Канал мог умереть в простое. Один раз открываем свежий
                        # и повторяем этот же фрагмент (он ещё ничего не отправил).
                        retry_live = False
                        await self._drop_live()
                        live = await self._live_tts()
                        if live is not None:
                            try:
                                sent = await self._stream_chunk(live, chunk, seq, turn_id, metrics)
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                logger.warning("Потоковый TTS (новый канал) не удался: %s", exc)
                                sent = 0
                    if sent:
                        await self._send(
                            {
                                "t": "audio_end",
                                "seq": seq,
                                "turnId": turn_id,
                                "durationMs": int(sent / 2 / vc.DEEPGRAM_TTS_SAMPLE_RATE * 1000),
                            }
                        )
                        continue
                    # Канал не дал звука: закрываем его и озвучиваем этот
                    # фрагмент обычным путём, без второго параллельного канала.
                    await self._drop_live()
                    live = None
                try:
                    result = (await tasks[index]) if tasks else (await synth(chunk))
                except Exception as exc:
                    logger.warning("TTS куска не удался: %s", exc)
                    result = None
                if result is None:
                    # Текст уже ушёл в чат; молчать о сбое озвучки нельзя.
                    if self._cancelled_turn != turn_id:
                        await self._notify_tts_failure(turn_id)
                    continue
                self._mark_first_audio(metrics, seq)
                await self._set_state("speaking")
                duration_ms = int(len(result.audio) / 2 / result.sample_rate * 1000) if result.fmt == "pcm16" else 0
                await self._send(
                    {
                        "t": JSON_AUDIO,
                        "seq": seq,
                        "format": result.fmt,
                        "sampleRate": result.sample_rate,
                        "durationMs": duration_ms,
                        "text": chunk,
                        "turnId": turn_id,
                        "provider": result.provider,
                        "cached": result.cached,
                    }
                )
                for offset in range(0, len(result.audio), AUDIO_CHUNK):
                    if self._cancelled_turn == turn_id:
                        return seq
                    await self._send_bytes(result.audio[offset:offset + AUDIO_CHUNK])
                await self._send({"t": "audio_end", "seq": seq, "turnId": turn_id})
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
        return seq

    def _mark_first_audio(self, metrics: TurnMetrics, seq: int, ack: bool = False) -> None:
        if ack:
            metrics.mark("ack_audio")
            return
        name = "first_audio" if "first_audio" not in metrics.marks else f"audio_{seq}"
        metrics.mark(name)
        if "agent_a_first_ms" not in metrics.data:
            # Первый звук агента A: конспект уже загружен, поиск не ждём.
            first = round(metrics.marks.get("first_audio", metrics.marks.get(name, 0)))
            metrics.set("agent_a_first_ms", first)
            metrics.set("tts_first_ms", first)
            # От конца речи до первого звука: главная цифра задержки голоса.
            metrics.set("voice_start_ms", round(self._last_stt_ms + first))

    async def _stream_chunk(self, live: Any, chunk: str, seq: int, turn_id: int, metrics: TurnMetrics) -> int:
        """Озвучить фрагмент через потоковый канал. Возвращает число байт PCM."""
        sent = 0
        header = False
        try:
            async for piece in live.speak(chunk):
                if self._cancelled_turn == turn_id:
                    raise asyncio.CancelledError()
                if not piece:
                    continue
                if not header:
                    header = True
                    self._mark_first_audio(metrics, seq)
                    await self._set_state("speaking")
                    await self._send(
                        {
                            "t": JSON_AUDIO,
                            "seq": seq,
                            "format": "pcm16",
                            "sampleRate": vc.DEEPGRAM_TTS_SAMPLE_RATE,
                            # Оценка по знакам: точную длительность сервер
                            # пришлёт в audio_end. Нужна для визем до конца.
                            "durationMs": int(len(chunk) / 15 * 1000),
                            "text": chunk,
                            "turnId": turn_id,
                            "provider": "deepgram",
                            "cached": False,
                            "stream": True,
                        }
                    )
                for offset in range(0, len(piece), AUDIO_CHUNK):
                    block = piece[offset:offset + AUDIO_CHUNK]
                    await self._send_bytes(block)
                    sent += len(block)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Уже сыгранную часть не синтезируем заново: дубль хуже обрыва.
            if sent:
                logger.warning("Deepgram TTS: фрагмент оборвался после %d байт: %s", sent, exc)
                return sent
            raise
        return sent

    async def _live_tts(self) -> Any:
        factory = getattr(self.tts, "live", None)
        if not callable(factory):
            return None
        key = (self.persona.id, round(self.rate, 3))
        if self._live is not None and self._live_key == key:
            return self._live
        # Смена персонажа/скорости: старый канал закрываем, иначе он останется
        # висеть до конца разговора и продолжит держать соединение.
        if self._live is not None:
            await self._drop_live()
        live = factory(self.persona.voice, self.rate)
        if live is None:
            return None
        self._live = live
        self._live_key = key
        return live

    async def _drop_live(self) -> None:
        live, self._live = self._live, None
        self._live_key = None
        if live is not None:
            try:
                await live.close()
            except Exception as exc:
                logger.debug("TTS: закрытие канала: %s", exc)


def make_stt():
    """Распознавание: провайдер выбирается в `stt_factory` (Deepgram по умолчанию)."""
    from app.voice.stt_factory import make_stt as build_stt

    return build_stt()

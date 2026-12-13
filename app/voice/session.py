"""Сессия голосового разговора v2 (этап 1–3).

Одна WebSocket-сессия = один непрерывный разговор. Клиент присылает PCM16 16 кГц
кадрами, сервер сам решает, когда человек начал и закончил говорить (VAD). В
обычном разговоре реплика уходит в Fal целиком, а в экзамене — окнами, потому что
ответ длится минутами; промежуточный текст склеивается. Финальный текст уходит в
существующий `/api/call/turn` сайта с `tts=off`: вся логика диалога, экзамена и
оценки остаётся там, дублировать её нельзя. Ответ приходит NDJSON-потоком; сессия
отдаёт субтитры, эмоции и синтезированный звук (Silero) по фрагментам.

Всё ограничено: одно соединение на токен, таймаут простоя, максимум 30 минут,
буфер речи ≤ 30 с, очередь синтеза с отбрасыванием. Ошибка провайдера не рвёт
разговор — она превращается в понятное сообщение и возврат в `listening`.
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
from app.voice.metrics import TurnMetrics, record_probe
from app.voice.store import SessionStore, Snapshot
from app.voice.text import split_tts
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
        self.closed = False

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
                "stt": status() if callable(status) else {"provider": getattr(self.stt, "name", "?"), "enabled": bool(getattr(self.stt, "enabled", True))},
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
        result = None
        try:
            result = await self.tts.synth(text, self.persona.voice, self.rate)
        except Exception as exc:
            # Без озвучки приветствие всё равно видно и машет — это не сбой звонка.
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
                self._maybe_window()
                if len(self._speech) > self._speech_cap:
                    await self._end_speech("overflow", ptt=self.ptt)
            return
        event = self.endpointer.feed(voiced, 32)
        if not self.endpointer.active:
            self._remember_preroll(frame)
        if self.endpointer.active:
            self._speech.extend(frame)
            self._maybe_window()
            if len(self._speech) > self._speech_cap:
                # Страховка от утечки: буфер не должен расти бесконечно. В экзамене
                # потолок — 12,5 минут речи, обычный разговор — 30 секунд.
                await self._end_speech("overflow", ptt=self.ptt)
        if event == "start":
            if self.state == "speaking":
                # Свой голос из динамика не должен обрывать ответ. Настоящее
                # перебивание приходит командой `speech_start` от клиента,
                # где есть порог громкости и проверка на эхо.
                self.endpointer.reset()
                self._capturing = False
                self._speech.clear()
                return
            await self._begin_speech()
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
        # Продолжение мысли: если человек задумался и заговорил снова в течение
        # нескольких секунд, склеиваем звук с прошлой репликой и распознаём
        # целиком. Поздний старт (после окна) — уже новый вопрос.
        continuation = bool(self._recent_speech) and time.monotonic() - self._recent_at <= vc.CONTINUATION_WINDOW_SECONDS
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
        self.endpointer.speech_ms = 0
        self.endpointer.silence_ms = 0
        self._cancelled_turn = None
        await self._cancel_turn("barge_in")
        await self._set_state("listening")

    async def _end_speech(self, how: str, *, ptt: bool = False) -> None:
        self._end_reason = how
        self._capturing = False
        self.endpointer.active = False
        self.endpointer.reset()
        speech = bytes(self._speech)
        self._speech = bytearray()
        if how == "overflow":
            speech = speech[-self._window_size:] if len(speech) > self._window_size else speech
        duration = len(speech) / 2 / self.sample_rate
        self._last_speech_rms = pcm_rms(speech)
        if duration * 1000 < vc.VAD_MIN_SPEECH_MS:
            record_probe("too_short", mode=self.mode, ms=round(duration * 1000))
            return
        if not getattr(self.stt, "enabled", True):
            # Ключей распознавания нет: это не «вы тихо говорите», а сбой настройки.
            # Сказать честно один раз на реплику, а не повторять «не расслышал».
            record_probe("disabled", mode=self.mode, ms=round(duration * 1000))
            await self._send(protocol.error("stt_unavailable", "Распознавание речи сейчас недоступно. Попробуйте позже.", retryable=True))
            await self._set_state("listening")
            return
        if stt_mod.silence(speech):
            record_probe("silence", mode=self.mode, ms=round(duration * 1000), rms=round(self._last_speech_rms, 4))
            return
        if self.mode != "exam" and not ptt:
            # Экзамен и PTT не склеиваем: каждое нажатие — отдельная реплика.
            # В обычном VAD-разговоре окно 3 с закрывает «я ещё думаю».
            self._recent_speech = speech
            self._recent_at = time.monotonic()
        generation = self._generation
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
                            # «говорите ближе» здесь только путает.
                            await self._send(protocol.error("stt_unavailable", "Распознавание речи сейчас недоступно. Попробуйте ещё раз через минуту.", retryable=True))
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
            if not stale:
                self._generation += 1
                self._partials = {}
            self.turn_id += 1
            self._cancelled_turn = None
            self._last_transcript = final
            await self._send({"t": "transcript", "text": final, "final": True, "turnId": self.turn_id})
            self._turn_task = asyncio.create_task(self._run_turn(final, self.turn_id))

        self._stt_task = asyncio.create_task(worker())

    def _hint(self) -> str:
        # Термины из прошлой реплики студента: продолжение фразы после паузы
        # распознаётся точнее, а приветствие ассистента в подсказку не попадает.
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
        seq = 0
        finished = False
        timeout = httpx.Timeout(connect=5.0, read=200.0, write=10.0, pool=5.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream("POST", f"{self.site_url}/api/call/turn", data=form) as response:
                    if response.status_code != 200:
                        body = (await response.aread()).decode("utf-8", "ignore")[:300]
                        logger.warning("call/turn %s: %s", response.status_code, body)
                        # Показываем то, что ответил сайт: раньше любой 403
                        # превращался в «лимит голоса исчерпан», даже когда
                        # причина была совсем другой.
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
                            seq = await self._say(event, turn_id, seq, metrics, said)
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
        except asyncio.CancelledError:
            # Перебили: в историю попадает только то, что ассистент успел
            # произнести. Иначе следующий ход выглядит так, будто он не помнит
            # собственную недосказанную реплику.
            partial = " ".join(said).strip()
            last = self.history[-1] if self.history else None
            if partial and not (last and last.get("role") == "assistant" and last.get("text") == partial):
                self.history.append({"role": "assistant", "text": partial})
                self.history = self.history[-vc.HISTORY_TURNS:]
                self._save()
            await self._send({"t": "turn_end", "turnId": turn_id, "reason": "cancelled"})
            raise
        except Exception as exc:
            logger.warning("Ход разговора не удался: %s", exc)
            await self._send(protocol.error("llm_failed", "Связь с ответом прервалась, попробуйте ещё раз.", retryable=True, turn_id=turn_id))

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

        # Первый звук должен появиться как можно раньше: длинное предложение
        # режем на короткие куски и синтезируем их параллельно. Первый кусок
        # обычно в 2–3 раза короче целого предложения, поэтому речь стартует
        # раньше, а не после синтеза всей фразы.
        chunks = split_tts(clean, limit=vc.TTS_CHUNK_CHARS) or [clean]
        sem = asyncio.Semaphore(3)

        async def synth(chunk: str):
            async with sem:
                return await self.tts.synth(chunk, self.persona.voice, self.rate)

        tasks = [asyncio.create_task(synth(chunk)) for chunk in chunks]
        try:
            for chunk, task in zip(chunks, tasks):
                seq += 1
                await self._send({"t": "sentence", "text": chunk, "seq": seq, "turnId": turn_id, "part": event.get("part")})
                said.append(chunk)
                if self._cancelled_turn == turn_id:
                    return seq
                try:
                    result = await task
                except Exception as exc:
                    logger.warning("TTS куска не удался: %s", exc)
                    result = None
                if result is None:
                    continue
                metrics.mark("first_audio" if "first_audio" not in metrics.marks else f"audio_{seq}")
                if "agent_a_first_ms" not in metrics.data:
                    # Первый звук агента A: конспект уже загружен, поиск не ждём.
                    first = round(metrics.marks.get("first_audio", 0))
                    metrics.set("agent_a_first_ms", first)
                    metrics.set("tts_first_ms", first)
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


def make_stt():
    """Распознавание: Fal на уже подключённом ключе картинок."""
    from app.voice.fal_stt import make_stt as build_stt

    return build_stt()

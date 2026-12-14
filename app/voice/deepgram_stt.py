"""Распознавание речи Deepgram: единственный STT-провайдер голоса.

Два режима:
1. Потоковый (`open_stream`) — основной для звонка: PCM16 16 кГц уходит в
   `/v1/listen` по WebSocket во время речи, промежуточный текст показывается
   как `partial`, подтверждённые сегменты (`is_final`) копятся и склеиваются.
   Конец реплики по-прежнему определяет локальный Silero VAD, а `Finalize`
   добирает последние слова. `UtteranceEnd` намеренно не используется: пауза
   2–3 с в ответе студента не должна обрывать ход.
2. Батч (`transcribe`) — для Telegram-голоса, микрофона ментора, устного
   экзамена и Sim: готовый файл → один POST.

Модель — `nova-3-medical` с `language=multi`: медицинская специализация и
русский язык в одном потоке (Deepgram подтверждает `multi` для этой модели).
Медицинские термины подсказываются через Keyterm Prompting (до 100 терминов,
500 токенов на запрос), а не «весь словарь»: берём предмет и вопрос текущего
хода.

Ключ только на сервере. Ни ключ, ни аудио, ни текст реплик не пишутся в логи.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, AsyncIterator
from urllib.parse import urlencode

from app.voice import config as vc
from app.voice.stt import SttError, SttResult, clean_text, wav_bytes
from app.voice.usage import USAGE

logger = logging.getLogger(__name__)

try:  # websockets ≥ 13
    from websockets.asyncio.client import connect as _ws_connect

    _HEADER_KW = "additional_headers"
except ImportError:  # старый websockets
    from websockets.client import connect as _ws_connect  # type: ignore[no-redef]

    _HEADER_KW = "extra_headers"


class DeepgramError(SttError):
    """Провайдер отказал. `friendly` — что показать студенту."""

    def __init__(self, message: str, *, status: int = 0, retryable: bool = True, friendly: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.friendly = friendly or "Распознавание речи сейчас недоступно. Попробуйте ещё раз через минуту."


# Термины, которые ничего не уточняют: служебные слова и общие фразы подсказки.
_STOP = {
    "и", "в", "на", "с", "по", "для", "что", "как", "это", "при", "или", "не", "из", "от", "до",
    "а", "но", "же", "ли", "то", "все", "его", "ее", "их", "она", "они", "был", "была", "быть",
    "может", "можно", "нужно", "если", "чтобы", "когда", "также", "более", "менее", "очень",
    "там", "тут", "этот", "эта", "эти", "который", "которые", "какая", "какие", "чем", "без",
    "под", "над", "около", "через", "после", "перед", "между", "является", "относятся",
    "называется", "понятие", "тема", "лекция", "вопрос", "ответ", "студент", "медицина",
    "медицинский", "медицинская", "терминология", "препарат", "препараты", "дозировка",
    "дозировки", "латынь", "названия", "симптом", "симптомы", "лечение", "болезнь", "болезни",
}
_GENERIC = {
    "медицинская терминология",
    "лекция по медицине",
    "лекция по медицине патологическая физиология",
    "названия препаратов и дозировки",
    "латынь названия препаратов и дозировки",
}

_SPLIT = re.compile(r"[\n.;•·!?]+")
_LEAD = re.compile(r"^\s*\d+[.)]?\s*")
_PUNCT = re.compile(r"^[\s\-–—:()\[\]«»\"']+|[\s\-–—:()\[\]«»\"']+$")


def keyterms_from_hint(hint: str = "", extra: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Строка-подсказка → список терминов для `keyterm`. Без весов и запятых внутри термина."""
    terms: list[str] = []
    seen: set[str] = set()
    words_total = 0
    for source in [hint or "", *[str(x or "") for x in extra]]:
        for sentence in _SPLIT.split(source):
            for raw in sentence.split(","):
                term = _PUNCT.sub("", _LEAD.sub("", raw)).strip()
                term = re.sub(r"\s+", " ", term)
                if not (2 <= len(term) <= 60):
                    continue
                words = term.split()
                if not (1 <= len(words) <= 6):
                    continue
                low = term.lower()
                if low in _GENERIC or low in seen:
                    continue
                if all(_PUNCT.sub("", w.lower()) in _STOP for w in words):
                    continue
                if words_total + len(words) > vc.DEEPGRAM_KEYTERM_WORDS_MAX:
                    return terms
                seen.add(low)
                terms.append(term)
                words_total += len(words)
                if len(terms) >= vc.DEEPGRAM_KEYTERMS_MAX:
                    return terms
    return terms


def _query_pairs(terms: list[str], sample_rate: int, *, streaming: bool) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = [
        ("model", vc.DEEPGRAM_STT_MODEL),
        ("language", vc.DEEPGRAM_STT_LANGUAGE),
        ("smart_format", "true"),
        ("punctuate", "true"),
        ("redact_usage", "true"),
    ]
    if streaming:
        # Поток — сырой PCM16: формат задаём параметрами.
        pairs += [
            ("encoding", "linear16"),
            ("sample_rate", str(int(sample_rate))),
            ("channels", "1"),
        ]
        pairs += [
            ("interim_results", "true"),
            ("vad_events", "true"),
            # Короткий endpointing только подсказывает модели, где пауза. Конец
            # реплики решает локальный VAD, поэтому UtteranceEnd не запрашиваем.
            ("endpointing", str(vc.DEEPGRAM_STT_ENDPOINTING_MS)),
        ]
    pairs += [("keyterm", term) for term in terms]
    return pairs


class DeepgramStream:
    """Одно потоковое соединение на разговор. Речь шлётся только во время реплики."""

    def __init__(self, conn: Any, *, sample_rate: int, keyterms: list[str], on_interim: Any = None) -> None:
        self._conn = conn
        self._rate = sample_rate
        self._keyterms = keyterms
        self._on_interim = on_interim
        self._finals: list[str] = []
        self._interim = ""
        self._last_final_at = 0.0
        self._from_finalize = False
        self._final_event = asyncio.Event()
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=240)
        self._sender: asyncio.Task | None = None
        self._reader: asyncio.Task | None = None
        self._error: str = ""
        self._closed = False
        self._dirty = False

    # --- жизненный цикл -----------------------------------------------------
    def start(self) -> None:
        self._sender = asyncio.create_task(self._pump())
        self._reader = asyncio.create_task(self._read())

    @property
    def alive(self) -> bool:
        return bool(self._conn) and not self._closed and not self._error

    @property
    def dirty(self) -> bool:
        """В сервер уже ушёл звук, который ещё не закрыт Finalize."""
        return self._dirty

    def send(self, pcm: bytes) -> None:
        """Не блокирует приём аудио: кадр встаёт в ограниченную очередь."""
        if not self.alive or not pcm:
            return
        try:
            self._queue.put_nowait(bytes(pcm))
            self._dirty = True
        except asyncio.QueueFull:
            # Сеть отстала: лучше потерять крайние 30 мс, чем тормозить VAD.
            logger.warning("Deepgram STT: очередь отправки переполнена")

    async def finalize(self, timeout: float = vc.DEEPGRAM_STT_FINALIZE_MS / 1000) -> str:
        """Просит добить буфер и возвращает все подтверждённые сегменты реплики."""
        if not self.alive:
            return self.text()
        # Сначала отдаём всё, что уже накопилось в очереди: Finalize не должен
        # обогнать последние 200–300 мс речи, иначе последняя фраза потеряется.
        try:
            await asyncio.wait_for(self._queue.join(), timeout=0.7)
        except asyncio.TimeoutError as exc:
            # Часть речи ещё не ушла: Finalize обогнал бы её и потерял хвост.
            self._error = "send queue timeout"
            logger.warning("Deepgram STT: очередь не успела опустеть перед Finalize")
            raise DeepgramError("Deepgram STT: очередь отправки переполнена", retryable=True) from exc
        self._from_finalize = False
        try:
            await self._conn.send(json.dumps({"type": "Finalize"}))
        except Exception as exc:
            self._error = str(exc)[:200]
            raise DeepgramError(f"Deepgram STT Finalize: {exc}", retryable=True) from exc
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.2, timeout)
        quiet = vc.DEEPGRAM_STT_FINAL_QUIET_MS / 1000
        while loop.time() < deadline:
            # from_finalize — сервер обработал весь звук: ждать больше нечего.
            if self._from_finalize:
                break
            if self._last_final_at and loop.time() - self._last_final_at >= quiet:
                break
            if self._error:
                break
            try:
                await asyncio.wait_for(self._final_event.wait(), min(0.1, max(0.01, deadline - loop.time())))
            except asyncio.TimeoutError:
                continue
            self._final_event.clear()
        self._dirty = False
        return self.text()

    def text(self) -> str:
        return clean_text(" ".join(part for part in self._finals if part))

    def reset(self) -> None:
        self._finals.clear()
        self._interim = ""
        self._last_final_at = 0.0
        self._from_finalize = False
        self._final_event.clear()
        self._dirty = False
        # Ошибку не стираем: если соединение умерло, следующий ход должен
        # открыть новое, а не писать в мёртвый сокет.

    @property
    def keyterms(self) -> list[str]:
        return list(self._keyterms)

    async def configure(self, keyterms: list[str]) -> None:
        """Обновить термины на ходу (Nova-3 поддерживает Configure)."""
        if not self.alive or not keyterms or keyterms == self._keyterms:
            return
        try:
            await self._conn.send(json.dumps({"type": "Configure", "keyterms": keyterms}))
            self._keyterms = list(keyterms)
        except Exception as exc:
            logger.warning("Deepgram STT: термины не обновились: %s", exc)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        for task in (self._sender, self._reader):
            if task is not None and not task.done():
                task.cancel()
        try:
            await self._conn.send(json.dumps({"type": "CloseStream"}))
        except Exception:
            pass
        try:
            await self._conn.close()
        except Exception:
            pass

    # --- внутреннее ---------------------------------------------------------
    async def _pump(self) -> None:
        last_audio = time.monotonic()
        try:
            while True:
                try:
                    item = await asyncio.wait_for(self._queue.get(), timeout=vc.DEEPGRAM_STT_KEEPALIVE_S)
                except asyncio.TimeoutError:
                    # Deepgram рвёт простой; KeepAlive дешевле переподключения.
                    if time.monotonic() - last_audio >= vc.DEEPGRAM_STT_KEEPALIVE_S:
                        await self._conn.send(json.dumps({"type": "KeepAlive"}))
                        last_audio = time.monotonic()
                    continue
                try:
                    if item is None:
                        return
                    await self._conn.send(item)
                    last_audio = time.monotonic()
                finally:
                    self._queue.task_done()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._error = str(exc)[:200]
            logger.warning("Deepgram STT: отправка прервалась: %s", exc)
            self._final_event.set()

    async def _read(self) -> None:
        try:
            async for raw in self._conn:
                if isinstance(raw, bytes):
                    continue
                try:
                    event = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                kind = event.get("type")
                if kind == "Results":
                    await self._on_results(event)
                elif kind == "Error":
                    self._error = str(event.get("description") or "Deepgram error")[:200]
                    USAGE.error("stt_stream_error")
                    logger.warning("Deepgram STT: %s", self._error)
                    self._final_event.set()
                elif kind == "ConfigureFailure":
                    logger.warning("Deepgram STT: Configure отклонён: %s", event.get("code"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._error = str(exc)[:200]
            logger.warning("Deepgram STT: чтение прервалось: %s", exc)
        finally:
            # Если сервер закрыл соединение сам (а не мы через close()), это
            # сбой: stream.alive должен стать false, иначе следующая реплика
            # уйдёт в мёртвый сокет.
            if not self._closed and not self._error:
                self._error = "Deepgram STT: соединение закрыто"
                logger.warning("Deepgram STT: соединение закрыто сервером")
            self._final_event.set()

    async def _on_results(self, event: dict[str, Any]) -> None:
        try:
            alternative = event["channel"]["alternatives"][0]
            transcript = str(alternative.get("transcript") or "").strip()
        except (KeyError, IndexError, TypeError):
            return
        if event.get("is_final"):
            if transcript:
                self._finals.append(transcript)
                self._last_final_at = time.monotonic()
            self._interim = ""
            if event.get("from_finalize"):
                self._from_finalize = True
                self._final_event.set()
            elif event.get("speech_final"):
                self._final_event.set()
        else:
            self._interim = transcript
            if transcript and self._on_interim is not None:
                try:
                    await self._on_interim(transcript)
                except Exception:
                    pass


class DeepgramStt:
    name = "deepgram"
    streaming = True

    def __init__(
        self,
        api_key: str,
        *,
        rest_url: str = "",
        ws_url: str = "",
        model: str = vc.DEEPGRAM_STT_MODEL,
        language: str = vc.DEEPGRAM_STT_LANGUAGE,
        timeout: float = vc.DEEPGRAM_STT_TIMEOUT,
        batch_timeout: float = vc.DEEPGRAM_STT_BATCH_TIMEOUT,
    ) -> None:
        self.api_key = api_key
        self.rest_url = (rest_url or vc.DEEPGRAM_REST_URL).rstrip("/")
        self.ws_url = (ws_url or vc.DEEPGRAM_WS_URL).rstrip("/")
        self.model = model
        self.language = language
        self.timeout = timeout
        self.batch_timeout = batch_timeout
        self.last_error = ""
        self.last_ms = 0

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def status(self) -> dict[str, object]:
        result: dict[str, object] = {
            "provider": "deepgram" if self.enabled else "off",
            "enabled": self.enabled,
            "model": self.model,
            "language": self.language,
            "streaming": True,
            "endpoint": self.ws_url,
            "usage": USAGE.snapshot(),
        }
        if self.last_error:
            result["error"] = self.last_error[:400]
        return result

    # --- поток --------------------------------------------------------------
    def keyterms(self, hint: str = "", extra: list[str] | tuple[str, ...] = ()) -> list[str]:
        return keyterms_from_hint(hint, extra)

    async def open_stream(self, hint: str = "", sample_rate: int = 16000, on_interim=None) -> DeepgramStream:
        if not self.enabled:
            raise DeepgramError("DEEPGRAM_API_KEY не задан", retryable=False, friendly="Распознавание речи не настроено на сервере.")
        terms = self.keyterms(hint)
        url = f"{self.ws_url}/v1/listen?{urlencode(_query_pairs(terms, sample_rate, streaming=True))}"
        headers = {"Authorization": f"Token {self.api_key}"}
        try:
            conn = await asyncio.wait_for(
                _ws_connect(
                    url,
                    **{_HEADER_KW: headers},
                    max_size=8 * 1024 * 1024,
                    open_timeout=8.0,
                    ping_interval=20,
                    ping_timeout=20,
                ),
                timeout=10.0,
            )
        except Exception as exc:
            self.last_error = str(exc)[:300]
            USAGE.error("stt_connect")
            raise DeepgramError(f"Deepgram WS: {exc}", retryable=True) from exc
        stream = DeepgramStream(conn, sample_rate=sample_rate, keyterms=terms, on_interim=on_interim)
        stream.start()
        self.last_error = ""
        return stream

    # --- батч ---------------------------------------------------------------
    async def transcribe(
        self,
        pcm: bytes,
        sample_rate: int = 16000,
        hint: str = "",
        *,
        tail: bool = False,
        language: str = "ru",
    ) -> SttResult:
        """PCM16 → текст одним REST-запросом (Telegram, ментор, экзамен, Sim)."""
        if not self.enabled:
            raise DeepgramError("DEEPGRAM_API_KEY не задан", retryable=False, friendly="Распознавание речи не настроено на сервере.")
        if not pcm:
            return SttResult("", "deepgram", 0.0, 0.0, 0.0)
        seconds = len(pcm) / 2 / sample_rate if sample_rate else 0.0
        if seconds <= 0:
            return SttResult("", "deepgram", 0.0, 0.0, 0.0)

        import httpx

        terms = self.keyterms(hint)
        url = f"{self.rest_url}/v1/listen?{urlencode(_query_pairs(terms, sample_rate, streaming=False))}"
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=self.batch_timeout) as client:
                response = await client.post(
                    url,
                    headers={"Authorization": f"Token {self.api_key}", "Content-Type": "audio/wav"},
                    content=wav_bytes(pcm, sample_rate),
                )
        except Exception as exc:
            self.last_error = str(exc)[:300]
            USAGE.error("stt_network")
            raise DeepgramError(f"Deepgram REST: {exc}", retryable=True) from exc

        if response.status_code >= 400:
            self.last_error = f"Deepgram {response.status_code}: {response.text[:200]}"
            USAGE.error(f"stt_{response.status_code}")
            raise _http_error(response.status_code, response.text)

        try:
            body = response.json()
            text = str(body["results"]["channels"][0]["alternatives"][0].get("transcript") or "")
        except (ValueError, KeyError, IndexError, TypeError):
            self.last_error = "Deepgram вернул неожиданный ответ"
            USAGE.error("stt_bad_response")
            raise DeepgramError(self.last_error, retryable=True) from None

        self.last_error = ""
        self.last_ms = round((time.monotonic() - started) * 1000)
        USAGE.stt(seconds, keyterms=bool(terms))
        cost = seconds / 60 * (vc.DEEPGRAM_STT_USD_PER_MINUTE + (vc.DEEPGRAM_KEYTERM_USD_PER_MINUTE if terms else 0.0))
        logger.info("Deepgram STT: %.1f с, %d символов, %d мс", seconds, len(text), self.last_ms)
        return SttResult(clean_text(text), "deepgram", seconds, seconds, round(cost, 6))

    async def warmup(self) -> None:
        """Deepgram — облако: греть нечего. Соединение откроется с первой репликой."""
        self.last_error = ""


def _http_error(status: int, body: str) -> DeepgramError:
    detail = body[:200]
    if status in (401, 403):
        return DeepgramError(
            f"Deepgram {status}: ключ не принят",
            status=status,
            retryable=False,
            friendly="Распознавание речи не настроено: ключ Deepgram не принят. Сообщите администратору.",
        )
    if status == 402:
        return DeepgramError(
            f"Deepgram 402: баланс исчерпан",
            status=status,
            retryable=False,
            friendly="На счёте распознавания закончились средства — голос временно недоступен. Ответ можно написать текстом.",
        )
    if status == 429:
        return DeepgramError(
            f"Deepgram 429: лимит запросов",
            status=status,
            retryable=True,
            friendly="Слишком много запросов распознавания — подождите несколько секунд.",
        )
    return DeepgramError(f"Deepgram {status}: {detail}", status=status, retryable=status >= 500 or status in (408, 409))


async def iter_audio(stream: DeepgramStream) -> AsyncIterator[str]:
    """Совместимость: отдаёт накопленный текст (используется только тестами)."""
    yield stream.text()

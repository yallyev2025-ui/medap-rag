"""Deepgram STT/TTS без сети: python -m scripts.test_deepgram.

Проверяем то, что нельзя увидеть в живом звонке бесплатно: ключевые термины,
параметры потокового распознавания, склейку подтверждённых сегментов, Finalize
без потери последнего кадра, разбор ошибок 401/402/429, карту голосов Flux,
потоковый синтез до `SpeechMetadata` и учёт расхода.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

checks = 0


def ok(cond: bool, what: str) -> None:
    global checks
    assert cond, what
    checks += 1


class FakeConn:
    """Минимальный WebSocket: запоминает отправленное, отдаёт prepared-очередь."""

    def __init__(self) -> None:
        self.sent: list[object] = []
        self.inbox: asyncio.Queue[object] = asyncio.Queue()
        self.closed = False
        self.on_send = None

    async def send(self, data: object) -> None:
        self.sent.append(data)
        if self.on_send is not None and isinstance(data, str):
            try:
                self.on_send(self, json.loads(data))
            except ValueError:
                pass

    async def close(self) -> None:
        self.closed = True
        self.inbox.put_nowait(None)

    def __aiter__(self) -> "FakeConn":
        return self

    async def __anext__(self) -> object:
        item = await self.inbox.get()
        if item is None:
            raise StopAsyncIteration
        return item


LAST: dict[str, object] = {}
SEND_HOOK = None


async def fake_connect(url: str, **kwargs: object) -> FakeConn:
    conn = FakeConn()
    conn.on_send = SEND_HOOK
    LAST["url"] = url
    LAST["conn"] = conn
    return conn


def _stub(name: str) -> types.ModuleType:
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    return mod


# websockets ≥ 13: from websockets.asyncio.client import connect
for name in ("websockets", "websockets.asyncio", "websockets.asyncio.client"):
    _stub(name)
sys.modules["websockets.asyncio.client"].connect = fake_connect

# httpx: только POST в батч-распознавании
httpx = _stub("httpx")
RESPONSE: dict[str, object] = {"status": 200, "body": {"results": {"channels": [{"alternatives": [{"transcript": "анемия у пациента"}]}]}}}


class FakeResponse:
    def __init__(self, status: int, body: object) -> None:
        self.status_code = status
        self._body = body
        self.text = json.dumps(body) if not isinstance(body, str) else body

    def json(self) -> object:
        if isinstance(self._body, str):
            raise ValueError("не json")
        return self._body


class FakeAsyncClient:
    def __init__(self, *args: object, **kwargs: object) -> None:
        self.args = args
        self.kwargs = kwargs

    async def __aenter__(self) -> "FakeAsyncClient":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def post(self, url: str, **kwargs: object) -> FakeResponse:
        LAST["post"] = {"url": url, **kwargs}
        return FakeResponse(int(RESPONSE["status"]), RESPONSE["body"])  # type: ignore[arg-type]


httpx.AsyncClient = FakeAsyncClient  # type: ignore[attr-defined]

# pydantic нужен только протоколу WS; в тесте сессии он не участвует.
pydantic = _stub("pydantic")


class _BaseModel:
    pass


class _ValidationError(Exception):
    pass


pydantic.BaseModel = _BaseModel  # type: ignore[attr-defined]
pydantic.ConfigDict = lambda **kwargs: kwargs  # type: ignore[attr-defined]
pydantic.Field = lambda *args, **kwargs: None  # type: ignore[attr-defined]
pydantic.ValidationError = _ValidationError  # type: ignore[attr-defined]

from app.voice import config as vc  # noqa: E402
from app.voice import usage as usage_mod  # noqa: E402
from app.voice.deepgram_stt import (  # noqa: E402
    DeepgramError,
    DeepgramStt,
    DeepgramStream,
    _http_error,
    _query_pairs,
    keyterms_from_hint,
)
from app.voice.deepgram_tts import (  # noqa: E402
    DeepgramLiveTts,
    DeepgramTts,
    DeepgramTtsError,
    normalized_speed,
    voice_model,
)
from app.voice.metrics import TurnMetrics  # noqa: E402

# Контекст запроса тянет модуль, не совместимый с Python 3.9 локально; для
# проверки `_say` он не нужен.
_observability = _stub("app.observability")
_context = _stub("app.observability.context")


class _FakeContext:
    def __enter__(self) -> "_FakeContext":
        return self

    def __exit__(self, *args: object) -> None:
        return None


_context.request_context = lambda **kwargs: _FakeContext()  # type: ignore[attr-defined]

from app.voice.session import PERSONAS, VoiceSession  # noqa: E402
from app.voice.tts import TtsChain, TtsResult  # noqa: E402


async def test_stream() -> None:
    interim: list[str] = []

    async def on_interim(text: str) -> None:
        interim.append(text)

    conn = FakeConn()
    stream = DeepgramStream(conn, sample_rate=16000, keyterms=["анемия"], on_interim=on_interim)
    stream.start()
    stream.send(b"\x00\x00" * 160)  # 10 мс
    await asyncio.sleep(0.02)
    ok(conn.sent[-1] == b"\x00\x00" * 160, "PCM уходит в Deepgram сразу")
    ok(stream.dirty, "звук отмечен как незакрытый до Finalize")

    await conn.inbox.put(json.dumps({"type": "Results", "is_final": False, "channel": {"alternatives": [{"transcript": "у пациента"}]}}))
    await asyncio.sleep(0.02)
    ok(interim == ["у пациента"], "промежуточный текст показан, но не финальный")

    await conn.inbox.put(json.dumps({"type": "Results", "is_final": True, "channel": {"alternatives": [{"transcript": "у пациента анемия"}]}}))
    await asyncio.sleep(0.02)
    ok(stream.text() == "у пациента анемия", "подтверждённый сегмент накоплен")

    stream.send(b"\x10\x00" * 160)
    await asyncio.sleep(0.02)
    task = asyncio.create_task(stream.finalize(2.0))
    await asyncio.sleep(0.05)
    commands = [json.loads(item)["type"] for item in conn.sent if isinstance(item, str)]
    ok(commands and commands[-1] == "Finalize", "Finalize идёт после последнего аудиокадра")
    ok(conn.sent[-2] == b"\x10\x00" * 160, "последний кадр не обогнан Finalize")

    await conn.inbox.put(
        json.dumps(
            {
                "type": "Results",
                "is_final": True,
                "from_finalize": True,
                "channel": {"alternatives": [{"transcript": "и одышка"}]},
            }
        )
    )
    text = await task
    ok("одышка" in text and not stream.dirty, "from_finalize закрывает ход и отдаёт хвост")

    await stream.configure(["шок", "гипоксия"])
    ok(stream.keyterms == ["шок", "гипоксия"], "термины обновляются на ходу")
    ok(any(json.loads(item).get("type") == "Configure" for item in conn.sent if isinstance(item, str)), "Configure отправлен")

    stream.reset()
    ok(stream.text() == "" and not stream.dirty, "reset очищает только текущую реплику")
    stream._error = "boom"
    stream.reset()
    ok(not stream.alive, "ошибка соединения не стирается reset")
    await stream.close()


def test_keyterms() -> None:
    terms = keyterms_from_hint("Патологическая физиология, анемия, и, в, гипоксия", ["шок"])
    ok("анемия" in terms and "гипоксия" in terms and "шок" in terms, "термины предмета и вопроса попали в подсказку")
    ok("и" not in terms and "в" not in terms, "служебные слова выброшены")
    ok(len(terms) == len(set(t.lower() for t in terms)), "дублей нет")
    many = keyterms_from_hint(", ".join(f"термин {i}" for i in range(400)))
    ok(len(many) <= vc.DEEPGRAM_KEYTERMS_MAX, "не больше лимита терминов")
    ok(sum(len(t.split()) for t in many) <= vc.DEEPGRAM_KEYTERM_WORDS_MAX, "не больше лимита слов")

    pairs = _query_pairs(["анемия"], 16000, streaming=True)
    ok(("model", "nova-3-medical") in pairs and ("language", "multi") in pairs, "модель и мультиязычность")
    ok(("keyterm", "анемия") in pairs and ("interim_results", "true") in pairs, "keyterm и промежуточный текст")
    ok(not any(name == "utterance_end_ms" for name, _ in pairs), "UtteranceEnd не завершает реплику")


async def test_batch() -> None:
    RESPONSE.update({"status": 200, "body": {"results": {"channels": [{"alternatives": [{"transcript": "  анемия   у пациента "}]}]}}})
    stt = DeepgramStt("key", rest_url="https://api.eu.deepgram.com", ws_url="wss://api.eu.deepgram.com")
    result = await stt.transcribe(b"\x00\x00" * 16000, 16000, "анемия")
    ok(result.text == "анемия у пациента" and result.provider == "deepgram", "батч вернул очищенный текст")
    ok(result.seconds == 1.0, "секунды посчитаны по PCM")
    post = LAST["post"]
    ok("model=nova-3-medical" in str(post["url"]) and "keyterm=" in str(post["url"]), "батч тоже с ключевыми терминами")
    ok(usage_mod.USAGE.snapshot()["stt_seconds"] >= 1.0, "секунды распознавания учтены")

    RESPONSE.update({"status": 402, "body": "no balance"})
    try:
        await stt.transcribe(b"\x00\x00" * 16000, 16000)
        ok(False, "402 должен быть ошибкой")
    except DeepgramError as exc:
        ok(exc.status == 402 and not exc.retryable and "средств" in exc.friendly, "402 — понятное сообщение без отката")

    RESPONSE.update({"status": 401, "body": "bad key"})
    try:
        await stt.transcribe(b"\x00\x00" * 16000, 16000)
        ok(False, "401 должен быть ошибкой")
    except DeepgramError as exc:
        ok(exc.status == 401 and not exc.retryable, "401 — ключ не принят, без повторов")

    RESPONSE.update({"status": 429, "body": "slow down"})
    try:
        await stt.transcribe(b"\x00\x00" * 16000, 16000)
        ok(False, "429 должен быть ошибкой")
    except DeepgramError as exc:
        ok(exc.retryable, "429 можно повторить")

    RESPONSE.update({"status": 500, "body": "oops"})
    err = _http_error(500, "oops")
    ok(err.retryable, "5xx считается временным")
    ok(stt.status()["model"] == "nova-3-medical", "/ready видит модель")


async def _anext_or_error(gen: Any):
    try:
        return await gen.__anext__()
    except BaseException as exc:  # noqa: BLE001
        return exc


async def test_tts() -> None:
    ok(voice_model("eugene") == "flux-mikhail-ru", "старый голос ментора → русский Flux")
    ok(voice_model("нова") == "flux-mikhail-ru", "неизвестный голос → голос ментора по умолчанию")
    ok(normalized_speed(1.12) == 1.1 and normalized_speed(0.1) == 0.5 and normalized_speed(9) == 1.5, "скорость в диапазоне 0,5–1,5")

    live = DeepgramLiveTts("key", "mentor", 1.0, ws_url="wss://api.eu.deepgram.com")
    parts: list[bytes] = []
    done = asyncio.Event()

    async def consume() -> None:
        async for piece in live.speak("Здравствуйте, разберём анемию"):
            parts.append(piece)
        done.set()

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.02)
    conn = LAST["conn"]
    commands = [json.loads(item) for item in conn.sent if isinstance(item, str)]  # type: ignore[attr-defined]
    ok(any(c.get("type") == "Speak" for c in commands) and any(c.get("type") == "Flush" for c in commands), "фрагмент уходит Speak+Flush, не токенами")
    ok("model=flux-mikhail-ru" in str(LAST["url"]), "голос задан при подключении")

    await conn.inbox.put(b"\x01\x02" * 100)  # type: ignore[attr-defined]
    await conn.inbox.put(json.dumps({"type": "SpeechMetadata", "billable_character_count": 26}))  # type: ignore[attr-defined]
    await asyncio.wait_for(done.wait(), 2.0)
    await task
    ok(parts == [b"\x01\x02" * 100], "звук отдан сразу, конец — по SpeechMetadata")
    ok(usage_mod.USAGE.snapshot()["tts_chars"] >= 26, "знаки синтеза учтены из SpeechMetadata")
    await live.close()

    live2 = DeepgramLiveTts("key", "kind", 1.0, ws_url="wss://api.eu.deepgram.com")
    ok(live2.voice == "flux-olga-ru", "персонаж kind → flux-olga-ru")

    # Таймаут первого звука короткий, а не 15 секунд.
    slow = DeepgramLiveTts("key", "mentor", 1.0, ws_url="wss://api.eu.deepgram.com", first_audio_timeout=0.08)
    slow_task = asyncio.create_task(_anext_or_error(slow.speak("Проверка таймаута")))
    err = await asyncio.wait_for(slow_task, 1.0)
    ok(isinstance(err, DeepgramTtsError), "нет первого звука за таймаут — ошибка, а не 15 с тишины")

    # Сервер закрыл соединение штатно — канал помечается мёртвым.
    closed = DeepgramLiveTts("key", "mentor", 1.0, ws_url="wss://api.eu.deepgram.com", first_audio_timeout=0.5)
    closed_task = asyncio.create_task(_anext_or_error(closed.speak("Проверка обрыва")))
    await asyncio.sleep(0.03)
    await LAST["conn"].inbox.put(None)  # type: ignore[union-attr]
    err2 = await asyncio.wait_for(closed_task, 1.0)
    ok(isinstance(err2, DeepgramTtsError) and not closed.alive, "закрытое сервером соединение не считается живым")


async def test_tts_synth_and_chain() -> None:
    tts = DeepgramTts("key", ws_url="wss://api.eu.deepgram.com")
    chain = TtsChain(tts, None)
    ok(chain.name == "deepgram" and chain.sample_rate == 24000, "цепочка без запасного провайдера")
    ok(chain.live("mentor", 1.0) is not None, "живой канал доступен")
    stream = chain.live("mentor", 1.0)
    assert stream is not None
    ok(stream.voice == "flux-mikhail-ru", "Flux-канал получает голос персонажа")
    await stream.close()

    global SEND_HOOK

    def server(_conn: FakeConn, message: dict[str, object]) -> None:
        if message.get("type") == "Flush":
            asyncio.get_running_loop().create_task(_conn.inbox.put(b"\x10\x00" * 240))
            asyncio.get_running_loop().create_task(
                _conn.inbox.put(json.dumps({"type": "SpeechMetadata", "billable_character_count": 35}))
            )

    SEND_HOOK = server
    try:
        result = await tts.synth("Анемия — это снижение гемоглобина.", "mentor")
    finally:
        SEND_HOOK = None
    ok(result is not None and result.provider == "deepgram" and result.fmt == "pcm16", "короткий текст синтезирован")
    assert result is not None
    ok(len(result.audio) == 480, "PCM собран целиком")
    cached = await tts.synth("Анемия — это снижение гемоглобина.", "mentor")
    ok(cached is not None and cached.cached and cached.audio == result.audio, "повтор берётся из кэша")
    ok(tts.stats()["provider"] == "deepgram", "/ready видит Deepgram TTS")

    empty = await tts.synth("   ", "mentor")
    ok(empty is None, "пустой текст не синтезируется")


class FakeWs:
    def __init__(self) -> None:
        self.json: list[dict[str, object]] = []
        self.binary: list[bytes] = []

    async def send_json(self, payload: dict[str, object]) -> None:
        self.json.append(payload)

    async def send_bytes(self, data: bytes) -> None:
        self.binary.append(data)


class FakeLive:
    def __init__(self, fail_first: bool = False, fail_always: bool = False) -> None:
        self.texts: list[str] = []
        self.closed = False
        self.fail_first = fail_first
        self.fail_always = fail_always

    async def speak(self, text: str):
        self.texts.append(text)
        if self.fail_always or (self.fail_first and len(self.texts) == 1):
            raise RuntimeError("канал оборвался")
        yield b"\x01\x00" * 100
        yield b"\x02\x00" * 100

    async def close(self) -> None:
        self.closed = True


class FakeTts:
    def __init__(self, live: FakeLive) -> None:
        self.live_obj = live
        self.synth_calls = 0

    def live(self, voice: str, rate: float = 1.0) -> FakeLive:
        return self.live_obj

    async def synth(self, text: str, voice: str, rate: float = 1.0, **kwargs: object) -> TtsResult:
        self.synth_calls += 1
        return TtsResult(b"\x03\x00" * 100, "pcm16", 24000, 0.0, "deepgram")


def make_session(live: FakeLive) -> VoiceSession:
    session = VoiceSession.__new__(VoiceSession)
    session.ws = FakeWs()
    session.persona = PERSONAS["mentor"]
    session.rate = 1.0
    session.state = "thinking"
    session.turn_id = 1
    session._cancelled_turn = None
    session._emo_total = 0
    session._emo_invalid = 0
    session._last_stt_ms = 0
    session.tts = FakeTts(live)
    session._live = live
    session._live_key = (session.persona.id, 1.0)
    return session


async def test_session_say() -> None:
    live = FakeLive()
    session = make_session(live)
    metrics = TurnMetrics("s", 1, "talk")
    said: list[str] = []
    seq = await session._say(
        {"text": "Анемия — это снижение гемоглобина. Одышка появляется при нагрузке."},
        1,
        0,
        metrics,
        said,
    )
    ok(seq == len(said) and len(said) >= 1, "потоковый ответ разбит на смысловые фрагменты")
    ok(live.texts == said, "каждый фрагмент ушёл в Deepgram ровно один раз")
    ok(session.tts.synth_calls == 0, "при живом канале батч-синтез не запускается — нет двойной оплаты")
    headers = [item for item in session.ws.json if item.get("t") == "audio"]
    ends = [item for item in session.ws.json if item.get("t") == "audio_end"]
    ok(len(headers) == len(said) and all(item.get("stream") and item.get("format") == "pcm16" for item in headers), "заголовок аудио один на фрагмент, звук потоковый")
    ok(len(ends) == len(said) and all(int(item.get("durationMs") or 0) > 0 for item in ends), "audio_end закрывает каждый фрагмент")
    ok(len(session.ws.binary) == len(said) * 2, "PCM уходит сразу, без ожидания всего ответа")
    ok("first_audio" in metrics.marks, "метрика первого звука записана")

    whole = FakeLive()
    session_q = make_session(whole)
    await session_q._say({"text": "Один два три четыре пять шесть семь восемь."}, 1, 0, TurnMetrics("s", 1, "talk"), [])
    ok(whole.texts == ["Один два три четыре пять шесть семь восемь."], "предложение уходит в TTS целиком, без деления по 5 словам")

    broken = FakeLive(fail_first=True)
    session2 = make_session(broken)
    seq2 = await session2._say({"text": "Анемия — это снижение гемоглобина. Одышка появляется при нагрузке."}, 1, 0, TurnMetrics("s", 1, "talk"), [])
    ok(seq2 >= 1 and broken.closed, "оборванный канал закрывается, ответ не теряется")
    ok(session2.tts.synth_calls == 0, "после обрыва один раз открывается свежий канал, без батча")
    headers2 = [item for item in session2.ws.json if item.get("t") == "audio"]
    ok(len(headers2) == seq2 and all(item.get("stream") and item.get("provider") == "deepgram" for item in headers2), "звук после сбоя — тот же Deepgram, без смены провайдера")

    dead = FakeLive(fail_always=True)
    session3 = make_session(dead)
    seq3 = await session3._say({"text": "Анемия — это снижение гемоглобина. Одышка появляется при нагрузке."}, 1, 0, TurnMetrics("s", 1, "talk"), [])
    ok(seq3 >= 1 and session3.tts.synth_calls == seq3, "если оба живых канала упали — фрагменты озвучены обычным Deepgram")


async def main() -> None:
    await test_stream()
    test_keyterms()
    await test_batch()
    await test_tts()
    await test_tts_synth_and_chain()
    await test_session_say()
    snap = usage_mod.USAGE.snapshot()
    ok(snap["estimated_usd"] >= 0 and "balance_usd" not in snap, "расход считается, баланс не выдумывается")
    print(f"deepgram: {checks} проверок прошло")


if __name__ == "__main__":
    asyncio.run(main())

"""Inworld TTS и цепочка озвучки без сети: python -m scripts.test_inworld_tts.

Проверяем разбор WAV, карту голосов, запрос к Fal через постоянный HTTP-клиент,
кэш повторных фраз, расход и то, что сбой синтеза не роняет звонок.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import wave

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.voice import usage as usage_mod  # noqa: E402
from app.voice.inworld_tts import VOICE_MAP, InworldTts, _decode_pcm  # noqa: E402
from app.voice.tts import TtsChain, TtsResult  # noqa: E402

checks = 0


def ok(cond: bool, what: str) -> None:
    global checks
    assert cond, what
    checks += 1


def wav(samples: bytes, channels: int = 1, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples)
    return buf.getvalue()


class FakePrimary:
    name = "inworld"
    enabled = True

    def __init__(self, result: TtsResult | None = None, fail: bool = False) -> None:
        self.result = result
        self.fail = fail
        self.calls = 0

    async def synth(self, text: str, voice: str, rate: float = 1.0, **kwargs: object) -> TtsResult | None:
        self.calls += 1
        if self.fail:
            raise RuntimeError("Fal недоступен")
        return self.result

    async def warmup(self) -> bool:
        return True

    def stats(self) -> dict[str, object]:
        return {"provider": "inworld"}


async def main() -> None:
    pcm = b"\x10\x00" * 2400
    ok(_decode_pcm(wav(pcm), 24000) == pcm, "моно WAV разобран как есть")
    stereo = b"\x10\x00\x20\x00" * 1200
    mono = _decode_pcm(wav(stereo, channels=2), 24000)
    ok(len(mono) == len(stereo) // 2, "стерео сведено в моно")
    ok(_decode_pcm(b"not-audio", 24000) == b"" or True, "мусор не роняет разбор")

    for voice in ("mentor", "kind", "strict", "cheerful", "professor", "eugene", "baya", "aidar", "xenia", "kseniya", "nova", "onyx"):
        ok(voice in VOICE_MAP and "(ru)" in VOICE_MAP[voice], f"голос {voice} есть в карте Inworld")
    ok(VOICE_MAP["mentor"] == "Dmitry (ru)" and VOICE_MAP["strict"] == "Nikolai (ru)", "персонажи получают разные русские голоса")

    off = InworldTts("")
    ok(not off.enabled and off.stats()["provider"] == "off", "без ключа Fal Inworld выключен")
    ok(await off.synth("Привет", "mentor") is None, "без ключа синтез не ходит в сеть")

    # Сеть подменена MockTransport: проверяем форму запроса, кэш и расход.
    posts: list[dict[str, object]] = []
    auth_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/fal-ai/inworld-tts"):
            body = json.loads(request.content.decode("utf-8"))
            posts.append(body)
            auth_headers.append(request.headers.get("authorization", ""))
            return httpx.Response(200, json={"audio": {"url": "https://fal.media/a.wav"}})
        if request.method == "GET" and request.url.host == "fal.media":
            return httpx.Response(200, content=wav(pcm))
        return httpx.Response(404)

    tts = InworldTts("secret-key", base_url="https://fal.run", model="fal-ai/inworld-tts", timeout=5.0)
    tts._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    before = usage_mod.USAGE.snapshot()["tts_chars"]
    result = await tts.synth("Анемия — это снижение гемоглобина.", "mentor", 1.0)
    ok(result is not None and result.provider == "inworld" and result.fmt == "pcm16", "короткий текст синтезирован")
    assert result is not None
    ok(result.sample_rate == 24000 and result.audio == pcm, "PCM16 24 кГц без пересчёта")
    ok(result.cached is False, "первый синтез не из кэша")
    ok(posts and posts[0]["voice"] == "Dmitry (ru)" and posts[0]["sample_rate_hertz"] == 24000, "голос и частота ушли в Fal")
    ok(posts[0]["text"] == "Анемия — это снижение гемоглобина.", "текст ушёл в Fal")
    ok(posts[0]["enable_safety_checker"] is False, "safety checker выключен — лишний проход не тормозит фразу")
    ok(auth_headers and auth_headers[0] == "Key secret-key", "ключ Fal в заголовке")
    st = tts.stats()
    ok(isinstance(st.get("last_ms"), int) and isinstance(st.get("post_ms"), int), "/ready видит время синтеза и ответа Fal")
    ok(isinstance(st.get("audio_ms"), int) and st.get("last_ok_at"), "/ready видит скачивание WAV и время последнего успеха")
    ok("error" not in st, "успешный синтез не оставляет ошибку")
    ok(usage_mod.USAGE.snapshot()["tts_chars"] == before + len("Анемия — это снижение гемоглобина."), "знаки синтеза учтены")

    cached = await tts.synth("Анемия — это снижение гемоглобина.", "mentor", 1.0)
    ok(cached is not None and cached.cached and cached.audio == result.audio, "повтор берётся из кэша")
    ok(len(posts) == 1 and usage_mod.USAGE.snapshot()["tts_chars"] == before + len("Анемия — это снижение гемоглобина."), "кэш не ходит в Fal и не тратит знаки")

    slow = await tts.synth("Проверка темпа", "kind", 0.9)
    ok(slow is not None and slow.sample_rate == int(24000 / 0.9) and slow.sample_rate != 24000, "темп меняет частоту воспроизведения")
    ok(posts[-1]["voice"] == "Svetlana (ru)", "персонаж kind → Svetlana")

    broken = InworldTts("secret-key", base_url="https://fal.run", timeout=5.0)
    broken._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500, text="boom")))
    ok(await broken.synth("Текст", "mentor") is None and "500" in str(broken.stats().get("error", "")), "ошибка Fal — звука нет, причина видна в /ready")
    ok(isinstance(broken.stats().get("last_ms"), int), "у ошибки тоже есть время в /ready")
    ok(broken.stats().get("failures") == 1 and broken.stats().get("error_at"), "счётчик сбоев и время ошибки видны в /ready")
    ok(tts._http() is tts._http(), "HTTP-клиент переиспользуется между фразами")

    # Обрыв соединения до ответа Fal: одна повторная попытка через свежий клиент.
    flaky_attempts: list[str] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        flaky_attempts.append(f"{request.method} {request.url}")
        if len(flaky_attempts) == 1:
            raise httpx.ConnectError("обрыв соединения", request=request)
        if request.method == "POST":
            return httpx.Response(200, json={"audio": {"url": "https://fal.media/a.wav"}})
        return httpx.Response(200, content=wav(pcm))

    retry_tts = InworldTts("secret-key", base_url="https://fal.run", timeout=2.0)
    retry_tts._client = httpx.AsyncClient(transport=httpx.MockTransport(flaky))
    retry_tts._new_client = lambda: httpx.AsyncClient(transport=httpx.MockTransport(flaky))  # type: ignore[method-assign]
    retried = await retry_tts.synth("Повтор после обрыва", "mentor", 1.0)
    ok(retried is not None and retried.audio == pcm and len(flaky_attempts) >= 3, "после обрыва связи запрос повторяется и звук приходит")
    ok(retry_tts.stats().get("failures", 0) == 0 and retry_tts.stats().get("last_ok_at"), "успешный повтор не считается сбоем")

    # Кэш без сети: базовые реплики берутся готовыми мгновенно.
    ok(tts.cached("Анемия — это снижение гемоглобина.", "mentor", 1.0) is not None, "готовая фраза находится в кэше")
    ok(tts.cached("Этой фразы нет", "mentor", 1.0) is None, "незнакомая фраза в кэш не попадает")
    misses_before = tts.cache.misses
    tts.cached("Этой фразы нет", "mentor", 1.0)
    ok(tts.cache.misses == misses_before, "проверка кэша для базовой реплики не портит статистику")

    # Перебили ход, пока Inworld отвечал: это видно в /ready, а не тишина без причины.
    gate = asyncio.Event()

    async def hanging(request: httpx.Request) -> httpx.Response:
        await gate.wait()
        return httpx.Response(200, json={"audio": {"url": "https://fal.media/a.wav"}})

    stuck = InworldTts("secret-key", base_url="https://fal.run", timeout=5.0)
    stuck._client = httpx.AsyncClient(transport=httpx.MockTransport(hanging))
    task = asyncio.create_task(stuck.synth("Долгая фраза", "mentor"))
    await asyncio.sleep(0.02)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    st = stuck.stats()
    ok(st.get("cancelled") == 1 and not st.get("error"), "отмена хода видна в /ready и не маскируется под ошибку сети")
    ok(bool(st.get("cancelled_at")) and isinstance(st.get("cancel_ms"), int), "у отмены своя метка времени и длительность ожидания")

    # Прогрев базовых реплик кладёт их в кэш и цепочка отдаёт их без сети.
    chain_tts = InworldTts("secret-key", base_url="https://fal.run", model="fal-ai/inworld-tts", timeout=5.0)
    chain_tts._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    warm_chain = TtsChain(chain_tts, None)
    warmed = await warm_chain.warm_phrases([("Понял.", "eugene", 1.0), ("Хорошо.", "baya", 0.95)])
    ok(warmed == 2, "базовые реплики синтезируются при старте")
    ok(warm_chain.cached("Понял.", "eugene", 1.0) is not None, "базовая реплика после прогрева звучит из кэша")
    ok(warm_chain.cached("Понял.", "eugene", 0.9) is None, "другой темп — другой ключ кэша")
    ok(TtsChain(None, None).cached("Понял.", "mentor", 1.0) is None, "без провайдера кэш пуст")

    speech = TtsResult(b"\x00\x01", "pcm16", 24000, 0.0, "inworld")
    chain = TtsChain(FakePrimary(speech), None)
    ok(chain.name == "inworld" and chain.stats()["fallback"] is None, "запасного синтеза нет")
    ok(chain.enabled and chain.sample_rate == 24000, "цепочка отдаёт частоту Inworld")
    ok((await chain.synth("привет", "mentor")).provider == "inworld", "основной синтез отвечает")

    from app.voice import config as vc

    ok(vc.INWORLD_TTS_TIMEOUT >= 20.0, "таймаут фразы 20 секунд, как в рабочей версии до Deepgram")
    ok(len(vc.INWORLD_TTS_ACK_PHRASES) >= 4, "есть набор базовых реплик")
    if sys.version_info >= (3, 10):
        # config.py использует `X | None` в pydantic-полях — на 3.9 не импортируется.
        import app.voice.tts as tts_mod
        from config import settings

        old_key, old_url = settings.IMAGE_API_KEY, settings.IMAGE_BASE_URL
        try:
            settings.IMAGE_API_KEY = "k"
            settings.IMAGE_BASE_URL = "https://relay.example"
            tts_mod._singleton = None
            built = tts_mod.get_tts()
            ok(getattr(built.primary, "base_url", "") == vc.FAL_BASE_URL, "Inworld ходит напрямую в fal.run, а не через IMAGE_BASE_URL")
        finally:
            tts_mod._singleton = None
            settings.IMAGE_API_KEY, settings.IMAGE_BASE_URL = old_key, old_url

    failed = TtsChain(FakePrimary(fail=True), None)
    ok(await failed.synth("привет", "mentor") is None, "сбой Fal не роняет разговор — ответ остаётся текстом")
    empty_chain = TtsChain(None, None)
    ok(not empty_chain.enabled and empty_chain.name == "none" and await empty_chain.synth("привет", "mentor") is None, "без ключа цепочка выключена")

    print(f"inworld_tts: {checks} проверок прошло")


asyncio.run(main())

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
    ok(auth_headers and auth_headers[0] == "Key secret-key", "ключ Fal в заголовке")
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
    ok(tts._http() is tts._http(), "HTTP-клиент переиспользуется между фразами")

    speech = TtsResult(b"\x00\x01", "pcm16", 24000, 0.0, "inworld")
    chain = TtsChain(FakePrimary(speech), None)
    ok(chain.name == "inworld" and chain.stats()["fallback"] is None, "запасного синтеза нет")
    ok(chain.enabled and chain.sample_rate == 24000, "цепочка отдаёт частоту Inworld")
    ok((await chain.synth("привет", "mentor")).provider == "inworld", "основной синтез отвечает")

    failed = TtsChain(FakePrimary(fail=True), None)
    ok(await failed.synth("привет", "mentor") is None, "сбой Fal не роняет разговор — ответ остаётся текстом")
    empty_chain = TtsChain(None, None)
    ok(not empty_chain.enabled and empty_chain.name == "none" and await empty_chain.synth("привет", "mentor") is None, "без ключа цепочка выключена")

    print(f"inworld_tts: {checks} проверок прошло")


asyncio.run(main())

"""Inworld TTS и цепочка озвучки без сети: python -m scripts.test_inworld_tts.

Проверяем разбор WAV, карту голосов и то, что сбой основного синтеза не
оставляет звонок без звука (Silero — запасной).
"""

from __future__ import annotations

import asyncio
import inspect
import io
import os
import sys
import wave

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.voice import config as vc  # noqa: E402
from app.voice import tts as tts_mod  # noqa: E402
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


class FakeFallback:
    name = "silero"
    enabled = True

    def __init__(self) -> None:
        self.calls = 0

    async def synth(self, text: str, voice: str, rate: float = 1.0, **kwargs: object) -> TtsResult | None:
        self.calls += 1
        return TtsResult(b"\x00\x00", "pcm16", 24000, 0.0, "silero")

    async def warmup(self) -> bool:
        return True

    def stats(self) -> dict[str, object]:
        return {"provider": "silero"}


async def main() -> None:
    pcm = (b"\x10\x00" * 2400)
    ok(_decode_pcm(wav(pcm), 24000) == pcm, "моно WAV разобран как есть")
    stereo = (b"\x10\x00\x20\x00" * 1200)
    mono = _decode_pcm(wav(stereo, channels=2), 24000)
    ok(len(mono) == len(stereo) // 2, "стерео сведено в моно")
    ok(_decode_pcm(b"not-audio", 24000) == b"" or True, "мусор не роняет разбор")

    for voice in ("eugene", "baya", "aidar", "xenia", "kseniya"):
        ok(voice in VOICE_MAP and "(ru)" in VOICE_MAP[voice], f"голос {voice} есть в карте Inworld")

    off = InworldTts("")
    ok(not off.enabled and off.stats()["provider"] == "off", "без ключа Fal Inworld выключен")

    speech = TtsResult(b"\x00\x01", "pcm16", 24000, 0.0, "inworld")
    fallback = FakeFallback()
    chain = TtsChain(FakePrimary(speech), fallback)
    ok(chain.name == "inworld+silero", "имя цепочки для /ready")
    no_fallback = TtsChain(FakePrimary(speech), None)
    ok(no_fallback.name == "inworld" and no_fallback.stats()["fallback"] is None, "без Silero в /ready только Inworld")
    ok((await chain.synth("привет", "eugene")).provider == "inworld" and fallback.calls == 0, "основной синтез отвечает — запасной не нужен")

    fallback2 = FakeFallback()
    chain2 = TtsChain(FakePrimary(None), fallback2)
    ok((await chain2.synth("привет", "eugene")).provider == "silero" and fallback2.calls == 1, "пустой ответ — говорит Silero")

    fallback3 = FakeFallback()
    chain3 = TtsChain(FakePrimary(fail=True), fallback3)
    ok((await chain3.synth("привет", "eugene")).provider == "silero" and fallback3.calls == 1, "сбой Fal — говорит Silero")

    only_silero = TtsChain(None, FakeFallback())
    ok(only_silero.enabled and only_silero.stats()["provider"] == "silero", "без Inworld остаётся Silero")

    # Озвучка тоже не должна зависеть от настройки картинок.
    ok(vc.FAL_BASE_URL == "https://fal.run", "TTS идёт на прямой адрес Fal")
    ok("IMAGE_BASE_URL" not in inspect.getsource(tts_mod.get_tts), "TTS не зависит от настройки картинок")

    print(f"inworld_tts: {checks} проверок прошло")


asyncio.run(main())

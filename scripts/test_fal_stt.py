"""Fal Whisper и откат на Groq без сети: python -m scripts.test_fal_stt.

Проверяем то, что ломалось в живом звонке: запрос с data-URL, запасной путь
через загрузку файла, откат на второго провайдера и честный статус в /ready.
"""

from __future__ import annotations

import asyncio
import base64
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.voice import config as vc  # noqa: E402
from app.voice.fal_stt import FalAccessError, FalStt, FallbackStt  # noqa: E402
from app.voice.stt import SttError, SttResult  # noqa: E402

checks = 0


def ok(cond: bool, what: str) -> None:
    global checks
    assert cond, what
    checks += 1


class FakeFal(FalStt):
    def __init__(self, text: str = "  Какие стадии воспаления?  ", fail_data: bool = False) -> None:
        super().__init__("test-key")
        self.text = text
        self.fail_data = fail_data
        self.payloads: list[dict] = []
        self.uploaded = b""

    async def _request(self, payload: dict) -> str:
        self.payloads.append(payload)
        if self.fail_data and str(payload.get("audio_url", "")).startswith("data:"):
            raise SttError("Fal 422: не принимает data-URL")
        return self.text

    async def _upload(self, wav: bytes) -> str:
        self.uploaded = wav
        return "https://cdn.fal.test/call.wav"


async def main() -> None:
    pcm = b"\x00\x00" * 16000  # 1 секунда PCM16 16 кГц

    stt = FakeFal()
    result = await stt.transcribe(pcm, 16000, hint="медицинские термины")
    ok(result.text == "Какие стадии воспаления?", "текст очищен от пробелов")
    ok(result.provider == "fal", "провайдер fal")
    first = stt.payloads[0]
    ok(first["task"] == "transcribe" and first["language"] == "ru", "задача и язык")
    audio = str(first["audio_url"])
    ok(audio.startswith("data:audio/wav;base64,"), "WAV уходит data-URL")
    ok(len(base64.b64decode(audio.split(",", 1)[1])) > 44, "в data-URL настоящий WAV")
    ok(first["prompt"] == "медицинские термины", "подсказка терминов передана")
    ok(first["chunk_level"] == "none", "один кусок без тайм-кодов — точнее текст")

    # Самый вероятный сбой живого Fal: data-URL не принят. Должен сработать файл.
    fallback = FakeFal(fail_data=True)
    got = await fallback.transcribe(pcm, 16000)
    ok(got.text == "Какие стадии воспаления?", "после отказа data-URL распознано файлом")
    ok(len(fallback.uploaded) > 44, "файл действительно загружен")
    ok(str(fallback.payloads[-1]["audio_url"]) == "https://cdn.fal.test/call.wav", "в запрос ушла ссылка")

    class Boom:
        name = "boom"
        enabled = True
        calls = 0

        async def transcribe(self, *args, **kwargs):
            Boom.calls += 1
            raise SttError("нет связи")

    class Good:
        name = "good"
        enabled = True

        async def transcribe(self, *args, **kwargs):
            return SttResult("ответ", "groq", 1.0, 1.0, 0.0)

    chain = FallbackStt(Boom(), Good())
    ok(chain.name == "boom>good" and chain.enabled, "цепочка провайдеров видна в статусе")
    ok((await chain.transcribe(pcm)).text == "ответ", "при сбое первого сработал второй")
    ok(chain.status()["provider"] == "boom>good", "status для /ready")
    ok("boom" in (chain.status()["down"] or []), "упавший провайдер помечен как отдыхающий")
    ok((await chain.transcribe(pcm)).text == "ответ" and Boom.calls == 1, "следующая реплика не ждёт сломанный сервис снова")

    class Quiet:
        name = "quiet"
        enabled = True

        async def transcribe(self, *args, **kwargs):
            return SttResult("", "fal", 0.5, 0.5, 0.0)

    class Never:
        name = "never"
        enabled = True

        async def transcribe(self, *args, **kwargs):
            raise AssertionError("второй провайдер не должен вызываться на пустом тексте")

    quiet = FallbackStt(Quiet(), Never())
    ok((await quiet.transcribe(pcm)).text == "", "пустой текст — не сбой, второго не зовём")

    empty = FallbackStt()
    ok(not empty.enabled and empty.name == "none", "без ключей распознавание выключено")

    try:
        await FalStt("").transcribe(pcm)
    except SttError:
        ok(True, "без ключа понятная ошибка, без сети")
    else:
        ok(False, "без ключа должна быть ошибка")

    ok(FalAccessError("401") is not None, "отказ ключа — отдельный класс ошибки")
    ok(vc.greeting_for("talk").startswith("Привет! Я Импульс"), "приветствие называет ассистента")
    ok("экзамен" in vc.greeting_for("exam"), "в экзамене своя фраза")
    ok(vc.greeting_for("неизвестный").startswith("Привет!"), "неизвестный режим — обычное приветствие")

    print(f"fal_stt: {checks} проверок прошло")


asyncio.run(main())

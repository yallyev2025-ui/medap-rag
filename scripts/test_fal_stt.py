"""Fal Whisper (этап 8): проверка без сети — тот же путь, что у звонка.

python -m scripts.test_fal_stt
"""

from __future__ import annotations

import asyncio
import base64
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.voice.fal_stt import FalStt  # noqa: E402

checks = 0


def ok(cond: bool, what: str) -> None:
    global checks
    assert cond, what
    checks += 1


async def main() -> None:
    seen: list[dict] = []

    class Client(FalStt):
        async def _post(self, payload: dict) -> str:  # noqa: D401
            seen.append(payload)
            return "  Какие стадии воспаления?  "

    stt = Client("test-key")
    ok(stt.enabled, "ключ есть — провайдер включён")
    pcm = b"\x00\x00" * 16000  # 1 секунда PCM16 16 кГц
    result = await stt.transcribe(pcm, 16000, hint="медицинские термины")
    ok(result.text == "Какие стадии воспаления?", "текст очищен от пробелов")
    ok(result.provider == "fal", "провайдер fal")
    ok(seen[0]["task"] == "transcribe" and seen[0]["language"] == "ru", "задача и язык")
    audio = str(seen[0]["audio_url"])
    ok(audio.startswith("data:audio/wav;base64,"), "WAV уходит data-URL")
    ok(len(base64.b64decode(audio.split(",", 1)[1])) > 44, "в data-URL настоящий WAV")
    ok(seen[0]["prompt"] == "медицинские термины", "подсказка терминов передана")

    empty = FalStt("")
    ok(not empty.enabled, "без ключа выключен")
    try:
        await empty.transcribe(b"\x00\x00")
    except Exception:
        ok(True, "без ключа понятная ошибка, без сети")
    else:
        ok(False, "без ключа должна быть ошибка")

    print(f"fal_stt: {checks} проверок прошло")


asyncio.run(main())

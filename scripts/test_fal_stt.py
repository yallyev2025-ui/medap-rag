"""Fal Whisper без сети: python -m scripts.test_fal_stt.

Проверяем то, что ломалось в живом звонке: Fal получает файл, а не data-URL;
пустой ответ не принимается с первого раза; ключ не принят — понятная ошибка.
Groq в распознавании больше нет (решение владельца 09.12.2026).
"""

from __future__ import annotations

import asyncio
import base64
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.voice import audio_store, config as vc  # noqa: E402
from app.voice import fal_stt as fal_mod  # noqa: E402
from app.voice.fal_stt import FalAccessError, FalStt, FallbackStt  # noqa: E402
from app.voice.stt import SttError, SttResult  # noqa: E402

checks = 0


def ok(cond: bool, what: str) -> None:
    global checks
    assert cond, what
    checks += 1


class FakeFal(FalStt):
    def __init__(self, answers: list[str] | None = None, upload_error: Exception | None = None) -> None:
        super().__init__("test-key")
        self.answers = answers if answers is not None else ["  Какие стадии воспаления?  "]
        self.upload_error = upload_error
        self.payloads: list[dict] = []
        self.uploaded = b""
        self.uploads = 0

    async def _upload_storage(self, wav: bytes) -> str:
        self.uploads += 1
        if self.upload_error is not None:
            raise self.upload_error
        self.uploaded = wav
        return "https://cdn.fal.test/call.wav"

    async def _request(self, payload: dict, *, timeout: float | None = None) -> str:
        self.payloads.append(payload)
        return self.answers[min(len(self.payloads) - 1, len(self.answers) - 1)]


async def main() -> None:
    pcm = b"\x00\x10" * 16000  # 1 секунда PCM16 16 кГц с сигналом

    stt = FakeFal()
    result = await stt.transcribe(pcm, 16000, hint="медицинские термины")
    ok(result.text == "Какие стадии воспаления?", "текст очищен от пробелов")
    ok(result.provider == "fal", "провайдер fal")
    ok(stt.uploads == 1 and len(stt.uploaded) > 44, "WAV загружен файлом, а не data-URL")
    first = stt.payloads[0]
    ok(str(first["audio_url"]) == "https://cdn.fal.test/call.wav", "в запрос ушла ссылка на файл")
    ok(first["task"] == "transcribe" and first["language"] == "ru", "задача и язык")
    ok(first["chunk_level"] == "none", "первый набор — без тайм-кодов")
    ok(first["prompt"] == "медицинские термины", "подсказка терминов передана")

    # Пустой ответ файлового маршрута — пробуем data-URL, а не отдаём пусто.
    retry = FakeFal(["", "  Воспаление  "])
    got = await retry.transcribe(pcm, 16000)
    ok(got.text == "Воспаление", "пустой ответ не принят: пробуем следующий маршрут")
    ok(str(retry.payloads[-1]["audio_url"]).startswith("data:audio/wav;base64,"), "второй маршрут — data-URL")

    # Хранилище не удалось — остаётся data-URL.
    fallback = FakeFal(upload_error=SttError("storage недоступен"))
    got = await fallback.transcribe(pcm, 16000)
    ok(got.text == "Какие стадии воспаления?", "после сбоя загрузки распознано через data-URL")
    audio = str(fallback.payloads[-1]["audio_url"])
    ok(audio.startswith("data:audio/wav;base64,"), "data-URL действительно отправлен")
    ok(len(base64.b64decode(audio.split(",", 1)[1])) > 44, "в data-URL настоящий WAV")

    # Все попытки пусты — возвращаем пусто (это уже настоящая тишина).
    empty = FakeFal(["", ""])
    ok((await empty.transcribe(pcm, 16000)).text == "", "пусто только после всех попыток")
    ok("пустой текст" in str(empty.status().get("error", "")), "причина видна в /ready")

    good = FakeFal()
    await good.transcribe(pcm, 16000)
    ok(not good.status().get("error"), "успех очищает прошлую ошибку")

    class Denied(FakeFal):
        async def _request(self, payload: dict, *, timeout: float | None = None) -> str:
            raise FalAccessError("Fal 401: ключ не принят")

    try:
        await Denied().transcribe(pcm, 16000)
    except FalAccessError:
        ok(True, "отказ ключа не маскируется пустым ответом")
    else:
        ok(False, "401 должен быть ошибкой доступа")

    wrapper = FallbackStt(FalStt("test-key"))
    ok(wrapper.name == "fal" and wrapper.enabled, "цепочка из одного Fal")
    ok(wrapper.status()["chain"] == ["fal"], "status для /ready")
    ok(not FallbackStt(FalStt("")).enabled, "без ключа распознавание выключено")

    try:
        await FalStt("").transcribe(pcm)
    except SttError:
        ok(True, "без ключа понятная ошибка, без сети")
    else:
        ok(False, "без ключа должна быть ошибка")

    # Свой публичный адрес: файл живёт в памяти и отдаётся по случайной ссылке.
    fal_mod.set_public_base("https://bot.test")
    own = FakeFal()
    await own.transcribe(pcm, 16000)
    first_url = str(own.payloads[0]["audio_url"])
    ok(first_url.startswith("https://bot.test/voice/audio/") and first_url.endswith(".wav"), "свой адрес — первый маршрут")
    key = first_url.rsplit("/", 1)[-1].removesuffix(".wav")
    saved = audio_store.get(key)
    ok(saved is not None and saved[:4] == b"RIFF", "файл реально сохранён")
    ok(audio_store.get(key, now=10**9) is None, "ссылка истекает")
    fal_mod.set_public_base("")

    ok(vc.greeting_for("talk").startswith("Привет! Я Импульс"), "приветствие называет ассистента")
    ok("экзамен" in vc.greeting_for("exam"), "в экзамене своя фраза")
    ok(vc.greeting_for("неизвестный").startswith("Привет!"), "неизвестный режим — обычное приветствие")

    print(f"fal_stt: {checks} проверок прошло")


asyncio.run(main())

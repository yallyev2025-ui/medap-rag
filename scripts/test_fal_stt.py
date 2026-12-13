"""Fal Whisper без сети: python -m scripts.test_fal_stt.

Проверяем то, что ломалось в живом звонке: Fal получает файл, а не data-URL;
пустой ответ не принимается с первого раза; ключ не принят — понятная ошибка.
Распознавание — только Fal (решение владельца 09.12.2026).
"""

from __future__ import annotations

import asyncio
import base64
import inspect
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
    def __init__(self, answers: list[str] | None = None, upload_error: Exception | None = None, model: str | None = None) -> None:
        if model:
            super().__init__("test-key", model=model)
        else:
            super().__init__("test-key")
        self.answers = answers if answers is not None else ["  Какие стадии воспаления?  "]
        self.upload_error = upload_error
        self.payloads: list[dict] = []
        self.uploaded = b""
        self.uploads = 0

    async def _upload(self, wav: bytes) -> str:
        # Как настоящий клиент: свой публичный адрес первым, хранилище — если
        # его нет. Так проверяем и быстрый путь, и запасной.
        if fal_mod._public_base:
            key = audio_store.put(wav)
            return f"{fal_mod._public_base}/voice/audio/{key}.wav"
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

    stt = FakeFal(model="fal-ai/whisper")
    result = await stt.transcribe(pcm, 16000, hint="медицинские термины")
    ok(result.text == "Какие стадии воспаления?", "текст очищен от пробелов")
    ok(result.provider == "fal", "провайдер fal")
    ok(stt.uploads == 1 and len(stt.uploaded) > 44, "WAV загружен файлом, а не data-URL")
    first = stt.payloads[0]
    ok(str(first["audio_url"]) == "https://cdn.fal.test/call.wav", "в запрос ушла ссылка на файл")
    ok(first["task"] == "transcribe" and first["language"] == "ru", "задача и язык")
    ok(first["chunk_level"] == "none", "у whisper без тайм-кодов")
    ok(first["prompt"] == "медицинские термины", "подсказка терминов передана")


    # Пустой none — пробуем segment на том же URL, как в рабочей версии.
    retry = FakeFal(["", "  Воспаление  "])
    got = await retry.transcribe(pcm, 16000)
    ok(got.text == "Воспаление", "пустой none не принят: пробуем segment")
    ok(retry.payloads[-1]["chunk_level"] == "segment", "второй вариант — segment")

    # Оба варианта пусты — тогда data-URL.
    data = FakeFal(["", "", "  Воспаление  "])
    got = await data.transcribe(pcm, 16000)
    ok(got.text == "Воспаление", "после пустых вариантов распознано через data-URL")
    ok(str(data.payloads[-1]["audio_url"]).startswith("data:audio/wav;base64,"), "третий маршрут — data-URL")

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

    # Настоящий класс обязан иметь _request. Раньше тесты подменяли метод
    # наследником и не замечали, что в FalStt его вообще нет.
    ok(callable(getattr(FalStt, "_request", None)), "у настоящего FalStt есть _request")

    # Настоящий _request: адрес, ключ, таймаут и текст ответа.
    import types

    seen: dict[str, object] = {}

    class FakeResponse:
        status_code = 200
        text = '{"text": "  боль в груди  "}'

        def json(self) -> dict[str, object]:
            return {"text": "  боль в груди  "}

    class FakeClient:
        def __init__(self, timeout: float | None = None, **_kwargs: object) -> None:
            seen["timeout"] = timeout

        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        async def post(self, url: str, **kwargs: object) -> FakeResponse:
            seen["url"] = url
            seen.update(kwargs)
            return FakeResponse()

    # httpx в среде проверки может не стоять: подменяем сам модуль, который
    # `_request` импортирует внутри себя.
    fake_httpx = types.ModuleType("httpx")
    fake_httpx.AsyncClient = FakeClient  # type: ignore[attr-defined]
    had_httpx = sys.modules.get("httpx")
    sys.modules["httpx"] = fake_httpx
    real = FalStt("key", "https://fal.run", "fal-ai/whisper", 12.0)
    try:
        got = await real._request({"audio_url": "x"})
    finally:
        if had_httpx is None:
            sys.modules.pop("httpx", None)
        else:
            sys.modules["httpx"] = had_httpx
    ok(got == "  боль в груди  ", "настоящий _request вернул text")
    ok(seen["url"] == "https://fal.run/fal-ai/whisper", "адрес Fal")
    ok(seen["timeout"] == 12.0, "таймаут клиента")
    headers = seen["headers"]
    ok(isinstance(headers, dict) and headers.get("Authorization") == "Key key", "ключ в заголовке")

    # 401 — это отказ ключа, а не пустая речь.
    class DeniedResponse:
        status_code = 401
        text = ""

        def json(self) -> dict[str, object]:
            return {}

    class DeniedClient(FakeClient):
        async def post(self, url: str, **kwargs: object) -> DeniedResponse:
            return DeniedResponse()

    fake_httpx.AsyncClient = DeniedClient  # type: ignore[attr-defined]
    sys.modules["httpx"] = fake_httpx
    try:
        await real._request({"audio_url": "x"})
    except FalAccessError:
        ok(True, "настоящий _request: 401 — понятная ошибка ключа")
    else:
        ok(False, "401 должен быть FalAccessError")
    finally:
        if had_httpx is None:
            sys.modules.pop("httpx", None)
        else:
            sys.modules["httpx"] = had_httpx

    # Короткая реплика — по-прежнему один запрос.
    short = FakeFal()
    await short.transcribe(pcm, 16000)
    ok(len(short.payloads) == 1, "короткая реплика — один запрос")

    # Длинная реплика — параллельные окна, а не один 25-секундный запрос:
    # именно он не успевал за таймаут и давал «не расслышал».
    long_pcm = b"\x00\x10" * 16000 * 25
    whole = FakeFal()
    ok((await whole.transcribe(long_pcm, 16000)).text != "", "25 секунд распознаны")
    ok(len(whole.payloads) > 1, "25 секунд — несколько окон")

    class Broken(FakeFal):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def _request(self, payload: dict, *, timeout: float | None = None) -> str:
            self.calls += 1
            raise RuntimeError("сеть недоступна")

    broken = Broken()
    try:
        await broken.transcribe(pcm, 16000)
    except SttError:
        ok(True, "сбой всех маршрутов — ошибка, а не «не расслышал»")
    else:
        ok(False, "сбой всех маршрутов должен быть SttError")
    ok(broken.calls == 2, "после таймаута не повторяем тот же URL с segment")

    class Denied(FakeFal):
        async def _request(self, payload: dict, *, timeout: float | None = None) -> str:
            raise FalAccessError("Fal 401: ключ не принят")

    try:
        await Denied().transcribe(pcm, 16000)
    except FalAccessError:
        ok(True, "отказ ключа не маскируется пустым ответом")
    else:
        ok(False, "401 должен быть ошибкой доступа")

    # Адрес голоса не зависит от настройки картинок: если IMAGE_BASE_URL
    # переключат на релей/другого провайдера, распознавание не должно уехать
    # туда вместе с ним.
    ok(vc.FAL_BASE_URL == "https://fal.run", "голос идёт на прямой адрес Fal")
    ok("IMAGE_BASE_URL" not in inspect.getsource(fal_mod.make_stt), "STT не зависит от настройки картинок")

    wrapper = FallbackStt(FalStt("test-key"))
    ok(wrapper.name == "fal" and wrapper.enabled, "цепочка из одного Fal")
    ok(wrapper.status()["chain"] == ["fal-ai/whisper"], "status для /ready: Whisper Large V3")
    ok(not FallbackStt(FalStt("")).enabled, "без ключа распознавание выключено")

    try:
        await FalStt("").transcribe(pcm)
    except SttError:
        ok(True, "без ключа понятная ошибка, без сети")
    else:
        ok(False, "без ключа должна быть ошибка")

    # Свой публичный адрес — быстрый первый маршрут: Fal забирает файл сам,
    # без загрузки в хранилище. Именно он давал 1–2 секунды в рабочей версии.
    fal_mod.set_public_base("https://bot.test")
    own = FakeFal()
    await own.transcribe(pcm, 16000)
    first_url = str(own.payloads[0]["audio_url"])
    ok(first_url.startswith("https://bot.test/voice/audio/") and first_url.endswith(".wav"), "свой адрес — первый маршрут")
    ok(own.uploads == 0, "при быстром маршруте хранилище Fal не нужно")
    ok(own.last_route == "file/none" and "route" in own.status(), "успешный маршрут виден в /ready")
    key = first_url.rsplit("/", 1)[-1].removesuffix(".wav")
    saved = audio_store.get(key)
    ok(saved is not None and saved[:4] == b"RIFF", "файл реально сохранён")
    ok(audio_store.get(key, now=10**9) is None, "ссылка истекает")

    # Свой адрес ответил пусто — идём в хранилище Fal, а не сдаёмся.
    slow = FakeFal(["", "Какие стадии воспаления?"])
    got = await slow.transcribe(pcm, 16000)
    ok(got.text == "Какие стадии воспаления?", "пустой свой адрес — хранилище Fal")
    ok(slow.uploads == 0 and slow.last_route == "file/segment", "после пустого none сработал segment на том же URL")
    fal_mod.set_public_base("")

    ok(vc.greeting_for("talk").startswith("Привет! Я Импульс"), "приветствие называет ассистента")
    ok("экзамен" in vc.greeting_for("exam"), "в экзамене своя фраза")
    ok(vc.greeting_for("неизвестный").startswith("Привет!"), "неизвестный режим — обычное приветствие")

    print(f"fal_stt: {checks} проверок прошло")


asyncio.run(main())

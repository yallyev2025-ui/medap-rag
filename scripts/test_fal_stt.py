"""Fal STT без сети: python -m scripts.test_fal_stt.

Проверяем прямой путь: аудио уходит в JSON как data URL, первый запрос — wizper
с chunk_level=none, без Fal Storage и публичных ссылок. При пустом ответе —
запасной whisper, при отказе ключа — понятная ошибка.
"""

from __future__ import annotations

import asyncio
import base64
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.voice import audio_codec, config as vc  # noqa: E402
from app.voice import fal_stt as fal_mod  # noqa: E402
from app.voice.fal_stt import FalAccessError, FalStt, FallbackStt  # noqa: E402
from app.voice.stt import SttError  # noqa: E402

checks = 0


def ok(cond: bool, what: str) -> None:
    global checks
    assert cond, what
    checks += 1


async def fake_encode(pcm: bytes, sample_rate: int = 16000) -> tuple[str, str]:
    return "data:audio/webm;base64," + base64.b64encode(pcm[:32]).decode("ascii"), "audio/webm"


fal_mod.encode_for_stt = fake_encode  # тесты без ffmpeg: формат уже проверен ниже


class FakeFal(FalStt):
    def __init__(self, answers: list[str] | None = None) -> None:
        super().__init__("test-key")
        self.answers = answers if answers is not None else ["  Какие стадии воспаления?  "]
        self.payloads: list[tuple[str, dict]] = []

    async def _request(self, model: str, payload: dict, *, timeout: float | None = None) -> str:
        self.payloads.append((model, payload))
        return self.answers[min(len(self.payloads) - 1, len(self.answers) - 1)]


async def main() -> None:
    pcm = b"\x00\x10" * 16000  # 1 секунда PCM16 16 кГц

    stt = FakeFal()
    result = await stt.transcribe(pcm, 16000, hint="медицинские термины")
    ok(result.text == "Какие стадии воспаления?", "текст очищен от пробелов")
    ok(result.provider == "fal", "провайдер fal")
    model, payload = stt.payloads[0]
    ok(model == "fal-ai/wizper", "первый запрос — wizper")
    ok(payload["language"] == "ru" and payload["chunk_level"] == "none", "язык и chunk_level=none")
    ok(str(payload["audio_url"]).startswith("data:audio/webm;base64,"), "аудио ушло прямо в JSON как data URL")
    ok("prompt" not in payload, "у wizper нет prompt")
    ok(stt.last_route == "data" and stt.status()["route"] == "data", "маршрут data виден в /ready")
    ok(not hasattr(FalStt, "_upload_storage"), "загрузки в Fal Storage больше нет")

    # Пустой wizper — пробуем запасной whisper с тем же data URL.
    retry = FakeFal(["", "  Воспаление  "])
    got = await retry.transcribe(pcm, 16000, hint="термины")
    ok(got.text == "Воспаление", "пустой wizper не принят: пробуем whisper")
    ok(retry.payloads[-1][0] == "fal-ai/whisper", "второй запрос — whisper")
    ok(retry.payloads[-1][1]["chunk_level"] == "none", "у whisper тоже chunk_level=none")
    ok(retry.payloads[-1][1]["prompt"] == "термины", "подсказка уходит только whisper")

    # Обе модели пусты — это уже настоящая тишина.
    empty = FakeFal(["", ""])
    ok((await empty.transcribe(pcm, 16000)).text == "", "пусто только после обеих моделей")
    ok("пустой текст" in str(empty.status().get("error", "")), "причина видна в /ready")

    # Сеть недоступна на обеих моделях — честная ошибка, а не «не расслышал».
    class Broken(FakeFal):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def _request(self, model: str, payload: dict, *, timeout: float | None = None) -> str:
            self.calls += 1
            raise RuntimeError("сеть недоступна")

    broken = Broken()
    try:
        await broken.transcribe(pcm, 16000)
    except SttError:
        ok(True, "сбой сети — SttError")
    else:
        ok(False, "сбой сети должен быть SttError")
    ok(broken.calls == 2, "сеть проверяется на обеих моделях")

    class Denied(FakeFal):
        async def _request(self, model: str, payload: dict, *, timeout: float | None = None) -> str:
            raise FalAccessError("Fal 401: ключ не принят")

    try:
        await Denied().transcribe(pcm, 16000)
    except FalAccessError:
        ok(True, "401 не маскируется пустым ответом")
    else:
        ok(False, "401 должен быть FalAccessError")

    # Настоящий _request: адрес, ключ, таймаут и текст ответа.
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

    fake_httpx = types.ModuleType("httpx")
    fake_httpx.AsyncClient = FakeClient  # type: ignore[attr-defined]
    fake_httpx.Limits = lambda **_kwargs: None  # type: ignore[attr-defined]
    had_httpx = sys.modules.get("httpx")
    sys.modules["httpx"] = fake_httpx
    real = FalStt("key", "https://fal.run", "fal-ai/wizper", "fal-ai/whisper", 12.0)
    try:
        got = await real._request("fal-ai/wizper", {"audio_url": "data:audio/webm;base64,AA=="}, timeout=5.0)
    finally:
        if had_httpx is None:
            sys.modules.pop("httpx", None)
        else:
            sys.modules["httpx"] = had_httpx
    ok(got == "  боль в груди  ", "настоящий _request вернул text")
    ok(seen["url"] == "https://fal.run/fal-ai/wizper", "прямой адрес Fal")
    ok(seen["timeout"] == 5.0, "таймаут запроса")

    # 401 — отказ ключа, а не пустая речь.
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
    real._client = None  # новый клиент после подмены httpx
    try:
        await real._request("fal-ai/wizper", {"audio_url": "x"})
    except FalAccessError:
        ok(True, "настоящий _request: 401 — FalAccessError")
    else:
        ok(False, "401 должен быть FalAccessError")
    finally:
        if had_httpx is None:
            sys.modules.pop("httpx", None)
        else:
            sys.modules["httpx"] = had_httpx

    wrapper = FallbackStt(FalStt("test-key"))
    ok(wrapper.name == "fal" and wrapper.enabled, "цепочка из одного Fal")
    ok(wrapper.status()["chain"] == ["fal-ai/wizper", "fal-ai/whisper"], "status: wizper + whisper")
    ok(not FallbackStt(FalStt("")).enabled, "без ключа распознавание выключено")

    # Прогрев 0.3 с: отправляет короткий data URL и не роняет процесс.
    warm = FakeFal(["", ""])
    await warm.warmup()
    ok(len(warm.payloads) >= 1 and warm.payloads[0][0] == "fal-ai/wizper", "прогрев идёт в wizper")

    # Сжатие: с ffmpeg — webm, без него — WAV; data URL собирается всегда.
    data_url, mime = await audio_codec.encode_for_stt(pcm, 16000)
    ok(data_url.startswith("data:audio/") and mime in {"audio/webm", "audio/wav"}, "data URL для сжатого аудио")
    ok(len(base64.b64decode(data_url.split(",", 1)[1])) > 44, "в data URL настоящий файл")

    ok(vc.FAL_STT_MODEL == "fal-ai/wizper" and vc.FAL_STT_FALLBACK_MODEL == "fal-ai/whisper", "модели: wizper + whisper")
    ok(vc.greeting_for("talk").startswith("Привет! Я Импульс"), "приветствие называет ассистента")

    print(f"fal_stt: {checks} проверок прошло")


asyncio.run(main())

"""Распознавание речи через Fal (`fal-ai/whisper`).

Ключ — тот же, что у картинок (`IMAGE_API_KEY`), только на бэкенде:
отдельного ключа распознавания нет.

ПОЧЕМУ ФАЙЛ, А НЕ DATA-URL. Fal принимает `audio_url`; официальный клиент
сначала загружает файл в хранилище Fal и передаёт обычную ссылку. На data-URL
(`data:audio/wav;base64,…`) модель может ответить `200 OK` и пустым текстом:
запрос принят, а звук не разобран. Поэтому основной путь — загрузка файла;
data-URL остаётся запасным.

Пустой текст при непустой речи — не «человек молчал», а повод попробовать
другой маршрут доставки. Поэтому `transcribe` пробует свой адрес, хранилище
Fal и data-URL и возвращает пусто только если Fal реально не расслышал.
Если же все маршруты упали с ошибкой, это не тишина: вызывающий получает
`SttError`, и человек видит «распознавание недоступно».
"""

from __future__ import annotations

import asyncio
import base64
import logging
import threading
import time

from app.voice import audio_store
from app.voice import config as vc
from app.voice.stt import SttError, SttResult, clean_text, wav_bytes

logger = logging.getLogger(__name__)

DEFAULT_STT_MODEL = vc.FAL_STT_MODEL
# Загрузка файлов — как в официальном fal_client: сначала v3 CDN (основной
# путь), затем gcs-хранилище. Оба адреса на rest.fal.ai отвечают, проверено.
FAL_REST = "https://rest.fal.ai"
FAL_CDN = "https://v3.fal.media"

# Публичный адрес бота (ставится на входе WS): по нему Fal может забрать файл
# с нашего домена, если его собственное хранилище недоступно.
_public_base = ""


def set_public_base(value: str) -> None:
    global _public_base
    _public_base = value.rstrip("/")


class FalAccessError(SttError):
    """Ключ не принят: повторять бессмысленно, второй способ не поможет."""


class FalStt:
    """Клиент Fal Whisper: принимает PCM16 и возвращает текст."""

    name = "fal"

    def __init__(self, api_key: str, base_url: str = "https://fal.run", model: str = DEFAULT_STT_MODEL, timeout: float = 20.0) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.fallback_model = vc.FAL_STT_FALLBACK_MODEL
        self.timeout = timeout
        self.last_error = ""
        self.last_model = ""
        self.last_route = ""
        self.last_route_ms = 0
        # Последние попытки по маршрутам и моделям: /ready показывает, где
        # именно ушло время. Без аудио и текста — только маршрут, мс и ошибка.
        self.route_trace: list[dict[str, object]] = []

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def status(self) -> dict[str, object]:
        result: dict[str, object] = {
            "provider": "fal" if self.enabled else "off",
            "enabled": self.enabled,
            "chain": [self.model] + ([self.fallback_model] if self.fallback_model else []),
            "model": self.last_model or self.model,
        }
        if self.last_route:
            # Какой маршрут сработал и сколько занял: видно в /ready.
            result["route"] = self.last_route
            result["route_ms"] = self.last_route_ms
        if self.route_trace:
            result["route_trace"] = self.route_trace[-8:]
        if self.last_error:
            # Причина видна в /ready без доступа к логам (без ключей).
            result["error"] = self.last_error[:400]
        return result

    async def transcribe(self, pcm: bytes, sample_rate: int = 16000, hint: str = "", *, tail: bool = False, language: str = "ru") -> SttResult:
        """PCM16 → текст. Реплика уходит в Fal целиком, без нарезки на окна.

        В обычном разговоре одна реплика — один запрос: так модель слышит
        контекст фразы и не теряет слова на стыках. Окна для промежуточного
        текста делает только сессия в экзамене (там ответ длится минуты).
        """
        if not self.enabled:
            raise SttError("IMAGE_API_KEY не задан: распознавание Fal выключено")
        if not pcm:
            return SttResult("", "fal", 0.0, 0.0, 0.0)
        seconds = len(pcm) / 2 / sample_rate if sample_rate else 0.0
        if seconds <= 0:
            return SttResult("", "fal", 0.0, 0.0, 0.0)
        models = [self.model]
        if self.fallback_model and self.fallback_model != self.model:
            models.append(self.fallback_model)
        hard: SttError | None = None
        deadline = time.monotonic() + vc.FAL_STT_BUDGET
        for model in models:
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                hard = hard or SttError("Fal не ответил за отведённое время")
                break
            attempt_started = time.monotonic()
            try:
                text = await asyncio.wait_for(self._transcribe_audio(model, pcm, sample_rate, hint, language), timeout=remaining)
            except asyncio.TimeoutError:
                hard = SttError("Fal не ответил за отведённое время")
                self.last_error = str(hard)
                self._trace(model, "budget", attempt_started, False, str(hard))
                break
            except FalAccessError:
                raise
            except SttError as exc:
                # «Fal недоступен» — сеть/адрес, а не «не расслышал». Запасная
                # модель может помочь только если проблема в самой модели.
                if str(exc).startswith("Fal недоступен"):
                    hard = exc
                logger.warning("Fal STT %s не удался: %s", model, exc)
                continue
            except Exception as exc:
                logger.warning("Fal STT %s не удался: %s", model, exc)
                continue
            if text:
                self.last_model = model
                self.last_error = ""
                logger.info("Fal STT %s: %.1f с речи, символов %d", model, seconds, len(text))
                return self._result(text, seconds)
        if hard is not None:
            raise hard
        self.last_error = self.last_error or "пустой текст после всех попыток"
        logger.warning("Fal STT: все модели вернули пустой текст (речь %.1f с)", seconds)
        return SttResult("", "fal", seconds, max(0.0, seconds), 0.0)

    @staticmethod
    def _payload(model: str, language: str, hint: str) -> dict[str, object]:
        """Поля запроса под модель: у wizper нет prompt и свой chunk_level."""
        if model.startswith("fal-ai/wizper"):
            return {
                "task": "transcribe",
                "language": language,
                "chunk_level": "segment",
                "max_segment_len": 29,
                "merge_chunks": True,
            }
        base: dict[str, object] = {"task": "transcribe", "language": language, "batch_size": 64, "chunk_level": "none"}
        if hint:
            base["prompt"] = hint[:400]
        return base

    def _trace(self, model: str, route: str, started: float, ok: bool, error: str = "") -> None:
        self.route_trace.append(
            {
                "model": model,
                "route": route,
                "ok": ok,
                "ms": round((time.monotonic() - started) * 1000),
                "error": error[:200] if error else None,
            }
        )
        if len(self.route_trace) > 12:
            del self.route_trace[:-12]

    async def _transcribe_audio(self, model: str, pcm: bytes, sample_rate: int, hint: str, language: str) -> str:
        """Одна реплика целиком: перебираем маршруты, пока Fal не вернёт текст.

        Быстрый путь — свой публичный адрес: Fal забирает файл сам, без
        загрузки в хранилище. Если он не успел за короткий таймаут, идём в
        хранилище Fal и только потом data-URL. Так разговор не ждёт 10 секунд
        на загрузку, когда быстрый маршрут работает.
        """
        wav = wav_bytes(pcm, sample_rate)
        base = self._payload(model, language, hint)
        errors: list[str] = []
        # Отличаем «Fal ответил, но текста нет» от «ни один маршрут не дошёл
        # до Fal». Второе — сбой связи или кода, и человек должен увидеть
        # честное «распознавание недоступно», а не «говорите ближе».
        answered = False

        if _public_base:
            started = time.monotonic()
            try:
                key = audio_store.put(wav)
                text = await self._request(
                    model,
                    {**base, "audio_url": f"{_public_base}/voice/audio/{key}.wav"},
                    timeout=min(vc.FAL_STT_FAST_TIMEOUT, self.timeout),
                )
                answered = True
                self._trace(model, "public", started, bool(text.strip()))
                if text.strip():
                    self.last_route = "public"
                    self.last_route_ms = round((time.monotonic() - started) * 1000)
                    return text
                errors.append("свой адрес: пустой ответ")
            except FalAccessError:
                raise
            except Exception as exc:
                self._trace(model, "public", started, False, str(exc))
                errors.append(f"свой адрес: {exc}")
                logger.warning("Fal STT: свой адрес не сработал: %s", exc)

        started = time.monotonic()
        try:
            url = await self._upload_storage(wav)
            text = await self._request(model, {**base, "audio_url": url})
            answered = True
            self._trace(model, "storage", started, bool(text.strip()))
            if text.strip():
                self.last_route = "storage"
                self.last_route_ms = round((time.monotonic() - started) * 1000)
                return text
            errors.append("хранилище Fal: пустой ответ")
        except FalAccessError:
            raise
        except Exception as exc:
            self._trace(model, "storage", started, False, str(exc))
            errors.append(f"хранилище Fal: {exc}")
            logger.warning("Fal STT: хранилище Fal не сработало: %s", exc)

        # Запасной путь: data-URL. Для длинного куска он тяжёлый, поэтому
        # пробуем только когда остальные маршруты уже отказали.
        started = time.monotonic()
        try:
            data_url = "data:audio/wav;base64," + base64.b64encode(wav).decode("ascii")
            text = await self._request(model, {**base, "audio_url": data_url})
            answered = True
            self._trace(model, "data", started, bool(text.strip()))
            if text.strip():
                self.last_route = "data"
                self.last_route_ms = round((time.monotonic() - started) * 1000)
                return text
            errors.append("data-url: пустой ответ")
        except FalAccessError:
            raise
        except Exception as exc:
            self._trace(model, "data", started, False, str(exc))
            errors.append(f"data-url: {exc}")

        detail = "; ".join(errors)
        if not answered:
            self.last_error = (f"Fal недоступен: {detail}" if detail else "Fal недоступен")[-400:]
            raise SttError(self.last_error)
        self.last_error = (f"пустой текст после всех попыток: {detail}" if detail else "пустой текст после всех попыток")[-400:]
        return ""

    async def _request(self, model: str, payload: dict[str, object], *, timeout: float | None = None) -> str:
        """Один вызов модели Fal: ключ, таймаут и честная причина отказа."""
        import httpx

        headers = {"Authorization": f"Key {self.api_key}", "Content-Type": "application/json"}
        started = time.monotonic()
        async with httpx.AsyncClient(timeout=timeout or self.timeout) as client:
            response = await client.post(f"{self.base_url}/{model}", headers=headers, json=payload)
        if response.status_code in (401, 403):
            self.last_error = f"Fal {response.status_code}: ключ не принят"
            raise FalAccessError(self.last_error)
        if response.status_code >= 400:
            self.last_error = f"Fal {response.status_code}: {response.text[:200]}"
            raise SttError(self.last_error)
        text = str(response.json().get("text") or "")
        took = time.monotonic() - started
        if text.strip():
            logger.info("Fal STT: %.1f с, символов %d", took, len(text))
        else:
            # Тело пустого ответа безопасно (это не текст человека): по нему
            # видно, вернул ли Fal пустой `text` или ошибку в другом поле.
            logger.warning("Fal STT: пустой ответ за %.1f с: %s", took, response.text[:300])
        return text

    def _result(self, text: str, seconds: float) -> SttResult:
        return SttResult(clean_text(text), "fal", seconds, max(0.0, seconds), 0.0)

    async def _upload_storage(self, wav: bytes) -> str:
        """Файл → ссылка в хранилище Fal (v3 CDN, затем gcs)."""
        errors: list[str] = []
        import httpx

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            try:
                return await self._upload_v3(client, wav)
            except FalAccessError:
                raise
            except Exception as exc:
                errors.append(f"v3: {exc}")
                logger.warning("Fal STT: v3 CDN не принял файл: %s", exc)
            try:
                return await self._upload_gcs(client, wav)
            except FalAccessError:
                raise
            except Exception as exc:
                errors.append(f"gcs: {exc}")
                logger.warning("Fal STT: gcs-хранилище не приняло файл: %s", exc)
        raise SttError("; ".join(errors)[:400] or "Fal storage недоступен")

    async def _token(self, client) -> tuple[str, str]:
        """Короткий токен CDN: без него v3.fal.media не примет файл."""
        response = await client.post(
            f"{FAL_REST}/storage/auth/token",
            params={"storage_type": "fal-cdn-v3"},
            headers={"Authorization": f"Key {self.api_key}", "Accept": "application/json", "Content-Type": "application/json"},
            json={},
        )
        if response.status_code in (401, 403):
            raise FalAccessError(f"Fal token {response.status_code}: ключ не принят")
        if response.status_code >= 400:
            raise SttError(f"Fal token {response.status_code}: {response.text[:200]}")
        data = response.json()
        token = str(data.get("token") or "")
        token_type = str(data.get("token_type") or "Bearer")
        if not token:
            raise SttError("Fal token не вернул токен")
        return token, token_type

    async def _upload_v3(self, client, wav: bytes) -> str:
        token, token_type = await self._token(client)
        response = await client.post(
            f"{FAL_CDN}/files/upload",
            content=wav,
            headers={
                "Authorization": f"{token_type} {token}",
                "Content-Type": "audio/wav",
                "X-Fal-File-Name": "call.wav",
            },
        )
        if response.status_code >= 400:
            raise SttError(f"Fal v3 upload {response.status_code}: {response.text[:200]}")
        access = str(response.json().get("access_url") or "")
        if not access:
            raise SttError("Fal v3 не вернул ссылку")
        return access

    async def _upload_gcs(self, client, wav: bytes) -> str:
        init = await client.post(
            f"{FAL_REST}/storage/upload/initiate",
            params={"storage_type": "gcs"},
            headers={"Authorization": f"Key {self.api_key}", "Accept": "application/json", "Content-Type": "application/json"},
            json={"file_name": "call.wav", "content_type": "audio/wav"},
        )
        if init.status_code in (401, 403):
            raise FalAccessError(f"Fal storage {init.status_code}: ключ не принят")
        if init.status_code >= 400:
            raise SttError(f"Fal storage {init.status_code}: {init.text[:200]}")
        data = init.json()
        upload_url = str(data.get("upload_url") or "")
        file_url = str(data.get("file_url") or "")
        if not upload_url or not file_url:
            raise SttError("Fal storage не вернул адреса загрузки")
        put = await client.put(upload_url, content=wav, headers={"Content-Type": "audio/wav"})
        if put.status_code >= 400:
            raise SttError(f"Fal upload {put.status_code}: {put.text[:200]}")
        return file_url


class FallbackStt:
    """Обёртка с именем и статусом для `/ready` (провайдер теперь один — Fal).

    Класс оставлен, чтобы сессия, бот и проверки не зависели от конкретного
    класса провайдера: `enabled`, `name`, `status`, `transcribe`.
    """

    def __init__(self, *providers: object) -> None:
        self.providers = [p for p in providers if p is not None and getattr(p, "enabled", False)]

    @property
    def names(self) -> list[str]:
        return [str(getattr(p, "name", "?")) for p in self.providers]

    @property
    def name(self) -> str:
        return ">".join(self.names) or "none"

    @property
    def enabled(self) -> bool:
        return bool(self.providers)

    def status(self) -> dict[str, object]:
        result: dict[str, object] = {"provider": self.name, "enabled": self.enabled, "chain": self.names}
        if self.providers:
            sub = getattr(self.providers[0], "status", None)
            if callable(sub):
                info = sub()
                # Не теряем диагностику провайдера: модель, маршрут, время,
                # последние попытки и причину отказа.
                for key, value in info.items():
                    if key not in {"provider", "enabled"}:
                        result[key] = value
        return result

    async def transcribe(self, pcm: bytes, sample_rate: int = 16000, hint: str = "", *, tail: bool = False, language: str = "ru") -> SttResult:
        last: Exception | None = None
        for provider in self.providers:
            try:
                return await provider.transcribe(pcm, sample_rate, hint, tail=tail, language=language)  # type: ignore[attr-defined]
            except Exception as exc:
                last = exc
                logger.warning("STT %s не удался: %s", getattr(provider, "name", "?"), exc)
        raise SttError(str(last or "Распознавание речи не настроено"))


_stt_singleton: FallbackStt | None = None
_stt_lock = threading.Lock()


def make_stt() -> FallbackStt:
    """Распознавание — только Fal на ключе картинок (решение владельца 09.12.2026).

    Экземпляр один на процесс, чтобы состояние (например, отметка «ключ не
    принят» и трассировка маршрутов) переживало новые звонки. Замок нужен:
    самопроверка при старте и первый звонок могут создать клиент одновременно.
    """
    global _stt_singleton
    if _stt_singleton is not None:
        return _stt_singleton
    with _stt_lock:
        if _stt_singleton is not None:
            return _stt_singleton
        from config import settings

        fal = FalStt(settings.IMAGE_API_KEY, vc.FAL_BASE_URL, vc.FAL_STT_MODEL, vc.FAL_STT_TIMEOUT) if settings.IMAGE_API_KEY else FalStt("")
        _stt_singleton = FallbackStt(fal)
        return _stt_singleton

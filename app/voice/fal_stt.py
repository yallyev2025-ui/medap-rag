"""Распознавание речи через Fal (`fal-ai/whisper`).

Ключ — тот же, что у картинок (`IMAGE_API_KEY`), только на бэкенде. Groq
убран по решению владельца (09.12.2026): распознаём только Fal.

ПОЧЕМУ ФАЙЛ, А НЕ DATA-URL. Fal принимает `audio_url`; официальный клиент
сначала загружает файл в хранилище Fal и передаёт обычную ссылку. На data-URL
(`data:audio/wav;base64,…`) модель может ответить `200 OK` и пустым текстом:
запрос принят, а звук не разобран. Поэтому основной путь — загрузка файла;
data-URL остаётся запасным.

Пустой текст при непустой речи — не «человек молчал», а повод попробовать
другой набор параметров. Поэтому `transcribe` делает до трёх попыток и
возвращает пусто только если все они пусты.

Длинная реплика (больше 12 с) режется на перекрывающиеся окна и распознаётся
параллельно: один 20-секундный кусок не успевал за таймаут и давал «не
расслышал». Короткая реплика по-прежнему уходит одним запросом.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import threading
import time

from app.voice import audio_store
from app.voice import config as vc
from app.voice.stt import SttError, SttResult, clean_text, merge_texts, wav_bytes

logger = logging.getLogger(__name__)

FAL_WHISPER = "fal-ai/whisper"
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
    """Клиент Fal Whisper с той же подписью, что была у GroqStt."""

    name = "fal"

    def __init__(self, api_key: str, base_url: str = "https://fal.run", model: str = FAL_WHISPER, timeout: float = 20.0) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.last_error = ""
        self.last_route = ""
        self.last_route_ms = 0
        # Был ли хоть один ответ от Fal (пусть даже пустой): отличаем «тишину»
        # от «Fal недоступен».
        self._answered = False
        # Последние попытки: видно, какой вариант сработал и сколько занял.
        self.route_trace: list[dict[str, object]] = []

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def status(self) -> dict[str, object]:
        result: dict[str, object] = {
            "provider": "fal" if self.enabled else "off",
            "enabled": self.enabled,
            "chain": [self.model] if self.enabled else [],
            "model": self.model,
        }
        if self.last_route:
            result["route"] = self.last_route
            result["route_ms"] = self.last_route_ms
        if self.route_trace:
            result["route_trace"] = self.route_trace[-8:]
        if self.last_error:
            # Причина видна в /ready без доступа к логам (без ключей).
            result["error"] = self.last_error[:400]
        return result

    async def transcribe(self, pcm: bytes, sample_rate: int = 16000, hint: str = "", *, tail: bool = False, language: str = "ru") -> SttResult:
        if not self.enabled:
            raise SttError("IMAGE_API_KEY не задан: распознавание Fal выключено")
        if not pcm:
            return SttResult("", "fal", 0.0, 0.0, 0.0)
        seconds = len(pcm) / 2 / sample_rate if sample_rate else 0.0
        self._answered = False
        plan = self._chunk_plan(len(pcm), sample_rate)
        if len(plan) <= 1:
            text, answered = await self._transcribe_once(pcm, sample_rate, hint, language)
            return self._finish(text, seconds, answered)

        # Длинную реплику распознаём окнами параллельно: пока один кусок
        # обрабатывается, остальные уже в работе. Это быстрее одного
        # 20-секундного запроса и не упирается в общий таймаут.
        sem = asyncio.Semaphore(max(1, int(vc.FAL_STT_MAX_PARALLEL)))

        async def one(start: int, end: int) -> tuple[str, bool]:
            async with sem:
                return await self._transcribe_once(pcm[start:end], sample_rate, hint, language)

        pieces = await asyncio.gather(*(one(start, end) for start, end in plan), return_exceptions=True)
        text = ""
        answered = False
        last_error: Exception | None = None
        for piece in pieces:
            if isinstance(piece, FalAccessError):
                raise piece
            if isinstance(piece, Exception):
                last_error = piece
                logger.warning("Fal STT: окно длинной реплики не удалось: %s", piece)
                continue
            part_text, part_answered = piece
            answered = answered or part_answered
            if part_text:
                text = merge_texts(text, part_text)
        if text:
            logger.info("Fal STT: %.1f с речи, окон %d, символов %d", seconds, len(plan), len(text))
        if last_error is not None and not text:
            self.last_error = str(last_error)[-400:]
        return self._finish(text, seconds, answered)

    @staticmethod
    def _chunk_plan(total_bytes: int, sample_rate: int) -> list[tuple[int, int]]:
        """Короткая реплика целиком, длинная — окнами с перекрытием.

        Хвост короче 2 с не отправляем отдельным окном: Whisper на нём чаще
        возвращает пусто или выдумывает фразу. Приклеиваем его к предыдущему.
        """
        if total_bytes <= 0 or sample_rate <= 0:
            return []
        split_after = max(1, int(vc.FAL_STT_SPLIT_AFTER_SECONDS * sample_rate) * 2)
        if total_bytes <= split_after:
            return [(0, total_bytes)]
        chunk = max(2, int(vc.FAL_STT_WINDOW_SECONDS * sample_rate) * 2)
        step = max(2, int((vc.FAL_STT_WINDOW_SECONDS - vc.FAL_STT_WINDOW_OVERLAP_SECONDS) * sample_rate) * 2)
        tiny = max(1, int(2 * sample_rate) * 2)
        plan: list[tuple[int, int]] = []
        start = 0
        while start < total_bytes:
            end = min(start + chunk, total_bytes)
            if total_bytes - end < tiny and end < total_bytes:
                end = total_bytes
            plan.append((start, end))
            if end >= total_bytes:
                break
            start += step
        return plan

    async def _transcribe_once(self, pcm: bytes, sample_rate: int, hint: str, language: str) -> tuple[str, bool]:
        """Один кусок: перебираем маршруты, пока Fal не вернёт текст."""
        wav = wav_bytes(pcm, sample_rate)
        base: dict[str, object] = {"task": "transcribe", "language": language, "batch_size": 64}
        # Первый набор — рекомендованный для качества; второй — другой режим
        # разбивки, если первый вернул пустой текст.
        variants: list[dict[str, object]] = [
            {**base, "chunk_level": "none", **({"prompt": hint[:400]} if hint else {})},
            {**base, "chunk_level": "segment"},
        ]

        answered = False
        file_url = ""
        try:
            file_url = await self._upload(wav)
        except FalAccessError:
            raise
        except Exception as exc:
            self.last_error = f"upload: {exc}"
            logger.warning("Fal STT: загрузка файла не удалась: %s", exc)

        for label, variant in (("file/none", variants[0]), ("file/segment", variants[1])):
            if not file_url:
                break
            text, reached = await self._try({**variant, "audio_url": file_url}, label)
            answered = answered or reached
            if text:
                return text, answered
            if not reached:
                # Таймаут/сеть: повторять тот же адрес с другим chunk_level
                # бессмысленно, это только добавляет 8 секунд ожидания.
                break

        # Запасной путь: data-URL (быстрый, но не всякий разбор его принимает).
        data_url = "data:audio/wav;base64," + base64.b64encode(wav).decode("ascii")
        text, reached = await self._try({**variants[0], "audio_url": data_url}, "data")
        return text, answered or reached

    def _finish(self, text: str, seconds: float, answered: bool) -> SttResult:
        self._answered = answered
        if text:
            self.last_error = ""
            return self._result(text, seconds)
        if not answered:
            # Ни один запрос не дошёл до Fal: это сбой связи/ключа, а не тишина.
            self.last_error = (self.last_error or "Fal недоступен")[-400:]
            raise SttError(self.last_error)
        self.last_error = self.last_error or "пустой текст после всех попыток"
        logger.warning("Fal STT: все попытки вернули пустой текст (речь %.1f с)", seconds)
        return SttResult("", "fal", seconds, max(0.0, seconds), 0.0)

    def _trace(self, route: str, started: float, ok: bool, error: str = "") -> None:
        self.route_trace.append(
            {
                "model": self.model,
                "route": route,
                "ok": ok,
                "ms": round((time.monotonic() - started) * 1000),
                "error": error[:200] if error else None,
            }
        )
        if len(self.route_trace) > 12:
            del self.route_trace[:-12]

    async def _try(self, payload: dict[str, object], route: str) -> tuple[str, bool]:
        started = time.monotonic()
        try:
            text = await self._request(payload)
            self._answered = True
        except FalAccessError:
            raise
        except Exception as exc:
            self._trace(route, started, False, str(exc))
            logger.warning("Fal STT (%s): попытка не удалась: %s", route, exc)
            return "", False
        ok = bool(text.strip())
        self._trace(route, started, ok)
        if ok:
            self.last_route = route
            self.last_route_ms = round((time.monotonic() - started) * 1000)
        return text, True

    def _result(self, text: str, seconds: float) -> SttResult:
        return SttResult(clean_text(text), "fal", seconds, max(0.0, seconds), 0.0)

    async def _request(self, payload: dict[str, object]) -> str:
        import httpx

        headers = {"Authorization": f"Key {self.api_key}", "Content-Type": "application/json"}
        started = time.monotonic()
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(f"{self.base_url}/{self.model}", headers=headers, json=payload)
        if response.status_code in (401, 403):
            raise FalAccessError(f"Fal {response.status_code}: ключ не принят")
        if response.status_code >= 400:
            raise SttError(f"Fal {response.status_code}: {response.text[:200]}")
        body = response.json()
        text = str(body.get("text") or "")
        took = time.monotonic() - started
        if text.strip():
            logger.info("Fal STT: %.1f с, символов %d", took, len(text))
        else:
            # Тело пустого ответа безопасно (это не текст человека): по нему видно,
            # вернул ли Fal пустой `text` или ошибку в другом поле.
            logger.warning("Fal STT: пустой ответ за %.1f с: %s", took, response.text[:300])
        return text

    async def _upload(self, wav: bytes) -> str:
        """Файл → ссылка.

        Порядок: свой публичный адрес (быстро и не зависит от хранилища Fal),
        затем v3 CDN (как официальный fal_client), затем gcs-хранилище.
        """
        errors: list[str] = []
        if _public_base:
            try:
                key = audio_store.put(wav)
                return f"{_public_base}/voice/audio/{key}.wav"
            except Exception as exc:
                errors.append(f"self: {exc}")
                logger.warning("Fal STT: свой адрес не сработал: %s", exc)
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

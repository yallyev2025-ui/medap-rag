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
"""

from __future__ import annotations

import asyncio
import base64
import logging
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

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def status(self) -> dict[str, object]:
        result: dict[str, object] = {"provider": "fal" if self.enabled else "off", "enabled": self.enabled, "chain": ["fal"] if self.enabled else []}
        if self.last_error:
            # Причина видна в /ready без доступа к логам (без ключей).
            result["error"] = self.last_error[:400]
        return result

    async def transcribe(self, pcm: bytes, sample_rate: int = 16000, hint: str = "", *, tail: bool = False, language: str = "ru") -> SttResult:
        """PCM16 → текст. Длинную реплику режем на окна и распознаём параллельно.

        Почему окна: Fal Whisper уверенно отвечает на 10-секундный кусок, а
        тридцатисекундный целиком упирался в таймаут и возвращал пустой текст.
        Окна перекрываются на 0,4 с, поэтому стык фраз не теряется.
        """
        if not self.enabled:
            raise SttError("IMAGE_API_KEY не задан: распознавание Fal выключено")
        if not pcm:
            return SttResult("", "fal", 0.0, 0.0, 0.0)
        seconds = len(pcm) / 2 / sample_rate if sample_rate else 0.0
        if seconds <= 0:
            return SttResult("", "fal", 0.0, 0.0, 0.0)
        plan = self._chunk_plan(len(pcm), sample_rate)
        if len(plan) <= 1:
            text = await self._transcribe_audio(pcm, sample_rate, hint, language)
        else:
            sem = asyncio.Semaphore(max(1, int(vc.FAL_STT_MAX_PARALLEL)))
            async def one(part: bytes) -> str:
                async with sem:
                    return await self._transcribe_audio(part, sample_rate, hint, language)
            pieces = await asyncio.gather(*(one(pcm[a:b]) for a, b in plan))
            text = ""
            for piece in pieces:
                text = merge_texts(text, piece)
        if text:
            self.last_error = ""
            logger.info("Fal STT: %.1f с речи, окон %d, символов %d", seconds, len(plan), len(text))
            return self._result(text, seconds)
        self.last_error = self.last_error or "пустой текст после всех попыток"
        logger.warning("Fal STT: все маршруты вернули пустой текст (речь %.1f с, окон %d)", seconds, len(plan))
        return SttResult("", "fal", seconds, max(0.0, seconds), 0.0)

    @staticmethod
    def _chunk_plan(total_bytes: int, sample_rate: int) -> list[tuple[int, int]]:
        chunk = max(1, int(vc.FAL_STT_CHUNK_SECONDS * sample_rate) * 2)
        step = max(1, int((vc.FAL_STT_CHUNK_SECONDS - vc.FAL_STT_CHUNK_OVERLAP_SECONDS) * sample_rate) * 2)
        if total_bytes <= chunk:
            return [(0, total_bytes)]
        plan: list[tuple[int, int]] = []
        start = 0
        tiny = max(1, int(2 * sample_rate) * 2)
        while start < total_bytes:
            end = min(start + chunk, total_bytes)
            # Хвост короче 2 с не отправляем отдельным окном: Whisper на нём
            # чаще возвращает пусто или выдумывает фразу. Приклеиваем к
            # предыдущему окну.
            if total_bytes - end < tiny and end < total_bytes:
                end = total_bytes
            plan.append((start, end))
            if end >= total_bytes:
                break
            start += step
        return plan

    async def _transcribe_audio(self, pcm: bytes, sample_rate: int, hint: str, language: str) -> str:
        """Один кусок: перебираем маршруты, пока Fal не вернёт текст.

        Свой адрес больше не считается рабочим «по умолчанию»: если Fal по нему
        ничего не забрал, пробуем его хранилище и только потом data-URL. Иначе
        одна неверная ссылка навсегда закрывала остальные способы.
        """
        wav = wav_bytes(pcm, sample_rate)
        base: dict[str, object] = {"task": "transcribe", "language": language, "batch_size": 64, "chunk_level": "none"}
        if hint:
            base["prompt"] = hint[:400]
        errors: list[str] = []

        if _public_base:
            try:
                key = audio_store.put(wav)
                # Свой адрес проверяем коротким таймаутом: если прокси не
                # отдаёт файл Fal, не держим человекa лишние полминуты.
                text = await self._request({**base, "audio_url": f"{_public_base}/voice/audio/{key}.wav"}, timeout=min(15.0, self.timeout))
                if text.strip():
                    return text
                errors.append("свой адрес: пустой ответ")
            except FalAccessError:
                raise
            except Exception as exc:
                errors.append(f"свой адрес: {exc}")
                logger.warning("Fal STT: свой адрес не сработал: %s", exc)

        try:
            url = await self._upload_storage(wav)
            text = await self._request({**base, "audio_url": url})
            if text.strip():
                return text
            errors.append("хранилище Fal: пустой ответ")
        except FalAccessError:
            raise
        except Exception as exc:
            errors.append(f"хранилище Fal: {exc}")
            logger.warning("Fal STT: хранилище Fal не сработало: %s", exc)

        # Запасной путь: data-URL. Для длинного куска он тяжёлый, поэтому
        # пробуем только когда остальные маршруты уже отказали.
        try:
            data_url = "data:audio/wav;base64," + base64.b64encode(wav).decode("ascii")
            text = await self._request({**base, "audio_url": data_url})
            if text.strip():
                return text
            errors.append("data-url: пустой ответ")
        except FalAccessError:
            raise
        except Exception as exc:
            errors.append(f"data-url: {exc}")

        detail = "; ".join(errors)
        self.last_error = (f"пустой текст после всех попыток: {detail}" if detail else "пустой текст после всех попыток")[-400:]
        return ""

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
                if info.get("error"):
                    result["error"] = info["error"]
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


def make_stt() -> FallbackStt:
    """Распознавание — только Fal на ключе картинок (решение владельца 09.12.2026).

    Экземпляр один на процесс, чтобы состояние (например, отметка «ключ не
    принят») переживало новые звонки.
    """
    global _stt_singleton
    if _stt_singleton is not None:
        return _stt_singleton
    from config import settings

    fal = FalStt(settings.IMAGE_API_KEY, settings.IMAGE_BASE_URL, vc.FAL_STT_MODEL, vc.FAL_STT_TIMEOUT) if settings.IMAGE_API_KEY else FalStt("")
    _stt_singleton = FallbackStt(fal)
    return _stt_singleton

"""Озвучка Inworld TTS 1.5 через Fal (`fal-ai/inworld-tts`).

Почему: у Silero слабая интонация. Inworld на том же ключе Fal даёт живые
русские голоса (Svetlana, Elena, Dmitry, Nikolai). Silero остаётся запасным:
если Fal не ответил, звонок не остаётся без звука.

Клонирование голоса через этот endpoint недоступно — в нём только готовые
голоса. Клон делается на стороне Inworld (свой voice id) и подключается
отдельно, если понадобится.
"""

from __future__ import annotations

import asyncio
import io
import logging
import subprocess
import time
import wave

from app.voice import config as vc
from app.voice.tts import TtsResult, resample_pcm16

logger = logging.getLogger(__name__)

# Голоса персонажей: ключ — голос Silero, значение — голос Inworld.
VOICE_MAP = {
    "eugene": "Dmitry (ru)",
    "baya": "Svetlana (ru)",
    "aidar": "Nikolai (ru)",
    "xenia": "Elena (ru)",
    "kseniya": "Svetlana (ru)",
}


class InworldTts:
    """Клиент Inworld TTS на Fal. Без ключа Fal `enabled` = False."""

    name = "inworld"

    def __init__(self, api_key: str, base_url: str = "https://fal.run", model: str = "fal-ai/inworld-tts", timeout: float = 20.0) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.sample_rate = 24000
        self.last_error = ""

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def stats(self) -> dict[str, object]:
        result: dict[str, object] = {"provider": "inworld" if self.enabled else "off", "enabled": self.enabled, "model": self.model}
        if self.last_error:
            result["error"] = self.last_error[:300]
        return result

    async def warmup(self) -> bool:
        # Модель живёт на стороне Fal: короткий запрос прогревает её до первой
        # настоящей фразы. Ошибку не считаем фатальной.
        if not self.enabled:
            return False
        try:
            result = await self.synth("Привет", "baya", 1.0)
            return result is not None
        except Exception as exc:
            logger.warning("Inworld TTS: прогрев не удался: %s", exc)
            return False

    async def synth(self, text: str, voice: str, rate: float = 1.0, **_unused: object) -> TtsResult | None:
        import httpx

        clean = " ".join(text.replace("**", "").split())
        if not clean:
            return None
        speaker = VOICE_MAP.get(voice, "Svetlana (ru)")
        payload = {
            "text": clean[:2000],
            "voice": speaker,
            "sample_rate_hertz": self.sample_rate,
            "enable_safety_checker": True,
        }
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    f"{self.base_url}/{self.model}",
                    headers={"Authorization": f"Key {self.api_key}", "Content-Type": "application/json"},
                    json=payload,
                )
                if response.status_code in (401, 403):
                    self.last_error = f"Inworld {response.status_code}: ключ не принят"
                    return None
                if response.status_code >= 400:
                    self.last_error = f"Inworld {response.status_code}: {response.text[:200]}"
                    logger.warning("Inworld TTS: %s", self.last_error)
                    return None
                url = str((response.json().get("audio") or {}).get("url") or "")
                if not url:
                    self.last_error = "Inworld не вернул ссылку на звук"
                    return None
                audio = await client.get(url)
                if audio.status_code != 200 or not audio.content:
                    self.last_error = f"Inworld audio {audio.status_code}"
                    return None
        except Exception as exc:
            self.last_error = str(exc)[:300]
            logger.warning("Inworld TTS не ответил за %.1f с: %s", time.monotonic() - started, exc)
            return None

        pcm = await asyncio.to_thread(_decode_pcm, audio.content, self.sample_rate)
        if not pcm:
            self.last_error = "Inworld: не удалось разобрать звук"
            return None
        if abs(rate - 1.0) > 0.01:
            pcm = resample_pcm16(pcm, self.sample_rate, int(self.sample_rate / max(0.5, min(1.5, rate))))
        out_rate = int(self.sample_rate / max(0.5, min(1.5, rate))) if abs(rate - 1.0) > 0.01 else self.sample_rate
        self.last_error = ""
        logger.info("Inworld TTS: %.1f с, %d байт, %s", time.monotonic() - started, len(pcm), speaker)
        return TtsResult(pcm, "pcm16", out_rate, 0.0, "inworld")


def _decode_pcm(data: bytes, sample_rate: int) -> bytes:
    """WAV → PCM16 mono. Если пришёл не WAV — ffmpeg (он есть в образе)."""
    try:
        with wave.open(io.BytesIO(data)) as wav:
            channels = wav.getnchannels()
            width = wav.getsampwidth()
            rate = wav.getframerate()
            frames = wav.readframes(wav.getnframes())
        if width == 2 and channels == 1 and rate == sample_rate:
            return frames
        if width == 2 and channels == 2:
            out = bytearray(len(frames) // 2)
            for i in range(0, len(frames) - 3, 4):
                left = int.from_bytes(frames[i:i + 2], "little", signed=True)
                right = int.from_bytes(frames[i + 2:i + 4], "little", signed=True)
                out[i // 2:i // 2 + 2] = ((left + right) // 2).to_bytes(2, "little", signed=True)
            return resample_pcm16(bytes(out), rate, sample_rate) if rate != sample_rate else bytes(out)
    except Exception:
        pass
    try:
        done = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", str(sample_rate), "pipe:1"],
            input=data,
            capture_output=True,
            timeout=20,
        )
        return done.stdout if done.returncode == 0 else b""
    except Exception as exc:
        logger.warning("Inworld: ffmpeg не разобрал звук: %s", exc)
        return b""

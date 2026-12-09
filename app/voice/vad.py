"""VAD и endpointing голосового режима v2 (этап 1).

Две вещи:
1. `Endpointer` — чистая машина состояний: когда считать, что человек начал и закончил
   говорить. В обычном разговоре хватает 1 с тишины, в экзамене — 2,5 с: студент думает.
2. `SileroVad` — вероятность речи по кадру 32 мс (512 сэмплов при 16 кГц). Модель
   грузится лениво и один раз; без неё остаётся энергия (RMS), чтобы звонок не падал.

Ничего не отправляем в STT, пока VAD не подтвердил речь: тишина и шум стоят денег.
"""

from __future__ import annotations

import logging
from array import array
from dataclasses import dataclass

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
FRAME_SAMPLES = 512  # требование Silero VAD для 16 кГц
FRAME_MS = 32

# Загрузилась ли модель хотя бы раз: по этому /ready показывает, работает
# распознавание речи по Silero или по запасной энергии.
_loaded = False

def status() -> str:
    return "silero" if _loaded else "not_loaded"


@dataclass
class Endpointer:
    end_silence_ms: int = 1000
    min_speech_ms: int = 250
    max_speech_ms: int = 30_000

    def __post_init__(self) -> None:
        self.active = False
        self.speech_ms = 0
        self.silence_ms = 0
        self._voiced_ms = 0

    def feed(self, voiced: bool, frame_ms: int = FRAME_MS) -> str | None:
        """Возвращает `start`, `end` или `max` — по одному событию за кадр."""
        if voiced:
            self.speech_ms += frame_ms
            self.silence_ms = 0
            self._voiced_ms += frame_ms
        else:
            self.silence_ms += frame_ms
            self._voiced_ms = 0

        if not self.active:
            if voiced and self._voiced_ms >= self.min_speech_ms:
                self.active = True
                return "start"
            return None

        if voiced and self.speech_ms >= self.max_speech_ms:
            self.active = False
            return "max"
        if not voiced and self.silence_ms >= self.end_silence_ms:
            self.active = False
            return "end"
        return None

    def flush(self) -> str | None:
        """Push-to-talk: человек отпустил кнопку — реплика закончена, если речь была."""
        if self.active:
            self.active = False
            return "end"
        return None

    def reset(self) -> None:
        self.active = False
        self.speech_ms = 0
        self.silence_ms = 0
        self._voiced_ms = 0


def rms(pcm: bytes) -> float:
    count = len(pcm) // 2
    if count == 0:
        return 0.0
    samples = array("h")
    samples.frombytes(pcm[:count * 2])
    return (sum(s * s for s in samples) / count) ** 0.5 / 32768.0


def energy_prob(pcm: bytes, noise_floor: float = 0.004) -> float:
    """Запасной VAD: тихая речь ≈ 0,02 RMS, громкая ≈ 0,15. Кривая мягкая, чтобы не резать тихие слоги."""
    level = rms(pcm)
    if level <= noise_floor:
        return 0.0
    return min(1.0, (level - noise_floor) / 0.08)


class SileroVad:
    """Silero VAD на torch. Ленивая загрузка: без весов остаётся `energy_prob`."""

    def __init__(self, threshold: float = 0.5, sample_rate: int = SAMPLE_RATE) -> None:
        self.threshold = threshold
        self.sample_rate = sample_rate
        self._model = None
        self._torch = None
        self._failed = False

    @property
    def ready(self) -> bool:
        return self._model is not None

    def load(self) -> bool:
        if self._model is not None:
            return True
        if self._failed:
            return False
        try:
            import torch

            model, _utils = torch.hub.load("snakers4/silero-vad", "silero_vad", trust_repo=True)
            model.eval()
            self._model = model
            self._torch = torch
            global _loaded
            _loaded = True
            logger.info("Silero VAD загружен")
            return True
        except Exception as exc:  # нет весов, нет сети, нет torch
            self._failed = True
            logger.warning("Silero VAD недоступен, работаю по энергии: %s", exc)
            return False

    def prob(self, pcm: bytes) -> float:
        """Вероятность речи для кадра 512 сэмплов; модель грузится отдельно (`load` в потоке)."""
        if self._model is None or self._torch is None:
            return energy_prob(pcm)
        count = len(pcm) // 2
        if count < FRAME_SAMPLES:
            return energy_prob(pcm)
        torch = self._torch
        chunk = bytearray(pcm[: FRAME_SAMPLES * 2])
        samples = torch.frombuffer(chunk, dtype=torch.int16).float() / 32768.0
        with torch.no_grad():
            value = self._model(samples, self.sample_rate)
        return float(value.item())

    def reset(self) -> None:
        model = self._model
        if model is not None and hasattr(model, "reset_states"):
            try:
                model.reset_states()
            except Exception:
                pass


def frame_size_bytes(sample_rate: int = SAMPLE_RATE, ms: int = FRAME_MS) -> int:
    return int(sample_rate * ms / 1000) * 2

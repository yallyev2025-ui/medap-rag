"""Учёт расхода речи: секунды распознавания (Deepgram), знаки синтеза (Inworld/Fal), ошибки, баланс Deepgram.

Зачем: жёсткого дневного стоп-крана у Deepgram нет (решение владельца 14.12.2026 —
не ставить), поэтому расход надо хотя бы видеть цифрами: в `/ready`, в конце
каждого хода и при проверке баланса. Никаких ключей и текста реплик здесь нет.

Счётчики живут в процессе и сбрасываются при смене суток UTC. Этого достаточно:
после перезапуска контейнера цифры начинаются заново, а реальный остаток кредита
всё равно показывает сам Deepgram.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone

from app.voice import config as vc


class Usage:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.day = self._today()
        self.stt_seconds = 0.0
        self.stt_requests = 0
        self.keyterm_seconds = 0.0
        self.tts_chars = 0
        self.tts_requests = 0
        self.errors: dict[str, int] = {}
        self.balance_usd: float | None = None
        self.balance_at = ""

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _roll(self) -> None:
        day = self._today()
        if day != self.day:
            self.day = day
            self.stt_seconds = 0.0
            self.stt_requests = 0
            self.keyterm_seconds = 0.0
            self.tts_chars = 0
            self.tts_requests = 0
            self.errors = {}

    def stt(self, seconds: float, *, keyterms: bool = False) -> None:
        if seconds <= 0:
            return
        with self._lock:
            self._roll()
            self.stt_seconds += seconds
            self.stt_requests += 1
            if keyterms:
                self.keyterm_seconds += seconds

    def tts(self, chars: int) -> None:
        if chars <= 0:
            return
        with self._lock:
            self._roll()
            self.tts_chars += chars
            self.tts_requests += 1

    def error(self, code: str) -> None:
        with self._lock:
            self._roll()
            key = (code or "unknown")[:40]
            self.errors[key] = self.errors.get(key, 0) + 1

    def balance(self, usd: float | None) -> None:
        with self._lock:
            self.balance_usd = usd
            self.balance_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            self._roll()
            stt_usd = self.stt_seconds / 60 * vc.DEEPGRAM_STT_USD_PER_MINUTE
            keyterm_usd = self.keyterm_seconds / 60 * vc.DEEPGRAM_KEYTERM_USD_PER_MINUTE
            tts_usd = self.tts_chars / 1000 * vc.INWORLD_TTS_USD_PER_1K_CHARS
            result: dict[str, object] = {
                "day": self.day,
                "stt_seconds": round(self.stt_seconds, 1),
                "stt_requests": self.stt_requests,
                "keyterm_seconds": round(self.keyterm_seconds, 1),
                "tts_chars": self.tts_chars,
                "tts_requests": self.tts_requests,
                "estimated_usd": round(stt_usd + keyterm_usd + tts_usd, 4),
                "errors": dict(self.errors),
            }
            if self.balance_usd is not None:
                result["balance_usd"] = round(self.balance_usd, 4)
                result["balance_at"] = self.balance_at
            return result


USAGE = Usage()

"""Метрики одного хода голосового режима v2 (этап 1).

Пишем то, что нужно для бюджета задержки и стоимости: VAD, STT, первый звук, полный
ход. Без этого нельзя ни доказать 1,5 с, ни понять, где именно встали.
"""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from datetime import datetime, timezone

logger = logging.getLogger("medap.voice.metrics")

# Последние попытки распознавания для `/ready`. Без текста и без аудио: только
# событие, длина реплики и причина отказа. Нужно, чтобы после одного звонка
# было видно, дошёл ли звук до сервера и что ответил провайдер.
_probes: deque[dict[str, object]] = deque(maxlen=8)


def record_probe(event: str, **fields: object) -> None:
    _probes.append({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event, **fields})


def recent_probes() -> list[dict[str, object]]:
    return list(_probes)


# Последний завершённый ход: STT → ответ → первый звук. Видно в `/ready`,
# чтобы «долго» проверялось цифрами, а не на слух. Текста реплик здесь нет.
_last_turn: dict[str, object] = {}


def last_turn() -> dict[str, object]:
    return dict(_last_turn)


class TurnMetrics:
    def __init__(self, session_id: str, turn_id: int, mode: str) -> None:
        self.session_id = session_id
        self.turn_id = turn_id
        self.mode = mode
        self.started = time.monotonic()
        self.marks: dict[str, float] = {}
        self.data: dict[str, object] = {}

    def mark(self, name: str) -> None:
        self.marks[name] = (time.monotonic() - self.started) * 1000

    def set(self, name: str, value: object) -> None:
        self.data[name] = value

    def emit(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "event": "voice_turn",
            "session": self.session_id,
            "turn": self.turn_id,
            "mode": self.mode,
            "total_ms": round((time.monotonic() - self.started) * 1000),
            **{f"{k}_ms": round(v) for k, v in self.marks.items()},
            **self.data,
        }
        logger.info(json.dumps(payload, ensure_ascii=False))
        _last_turn.clear()
        _last_turn.update(payload)
        return payload

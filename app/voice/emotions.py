"""Эмоции и стиль голосового ответа (этап 3). Чистая логика: без сети, базы и моделей.

LLM в голосовом режиме ставит метку в начале смысловой фразы:

    [[e:joy:0.7:warm:nod]]

Поля: эмоция, интенсивность 0…1, стиль, жест. Метка не попадает ни в TTS, ни в
субтитры: её вырезает парсер, а сама эмоция уходит отдельным событием `emotion`.

Здесь же ограничения безопасности: негатив к личности студента запрещён, поэтому
`anger` ограничен 0,6, а `displeasure`/`sternness` при ошибке — 0,5.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

EMOTIONS = (
    "neutral",
    "joy",
    "benevolence",
    "amusement",
    "surprise",
    "displeasure",
    "sternness",
    "anger",
    "thoughtfulness",
    "doubt",
    "approval",
    "sympathy",
    "disappointment",
)

STYLES = ("warm", "calm", "strict", "playful", "academic")
GESTURES = ("nod", "tilt", "shrug", "wave", "none")

# Потолки интенсивности: эмоция — это интонация, а не оценка человека.
CAPS = {
    "anger": 0.6,
    "displeasure": 0.5,
    "sternness": 0.5,
}

_LABEL = re.compile(r"\[\[\s*e\s*:\s*([^\]]*?)\s*\]\]", re.IGNORECASE)


@dataclass(frozen=True)
class EmotionCue:
    emotion: str
    intensity: float
    style: str
    gesture: str
    at_char: int


@dataclass
class Parsed:
    text: str
    cues: list[EmotionCue]
    invalid: int


def _clamp(value: float, cap: float | None = None) -> float:
    limit = 1.0 if cap is None else min(1.0, cap)
    return max(0.0, min(limit, value))


def _parse_one(body: str) -> tuple[str, float, str, str] | None:
    parts = [p.strip() for p in body.split(":")]
    if len(parts) < 2:
        return None
    emotion = parts[0].lower()
    if emotion not in EMOTIONS:
        return None
    try:
        intensity = float(parts[1].replace(",", "."))
    except ValueError:
        return None
    style = parts[2].lower() if len(parts) > 2 and parts[2] else "warm"
    if style not in STYLES:
        style = "warm"
    gesture = parts[3].lower() if len(parts) > 3 and parts[3] else "none"
    if gesture not in GESTURES:
        gesture = "none"
    return emotion, _clamp(intensity, CAPS.get(emotion)), style, gesture


def parse(text: str) -> Parsed:
    """Вырезает метки и возвращает их позиции в уже очищенном тексте.

    Неизвестная или битая метка не ломает ответ: она вырезается, эмоция становится
    `neutral`, а счётчик `invalid` уходит в метрики (доля невалидных меток).
    """
    cues: list[EmotionCue] = []
    invalid = 0
    out = ""
    last = 0

    def add(segment: str) -> None:
        nonlocal out
        segment = re.sub(r"\s+", " ", segment)
        if out.endswith(" ") and segment.startswith(" "):
            segment = segment[1:]
        out += segment

    for match in _LABEL.finditer(text):
        add(text[last:match.start()])
        at = len(out)
        parsed = _parse_one(match.group(1))
        if parsed is None:
            invalid += 1
            parsed = ("neutral", 0.0, "warm", "none")
        emotion, intensity, style, gesture = parsed
        cues.append(EmotionCue(emotion, intensity, style, gesture, at))
        last = match.end()
    add(text[last:])
    lead = len(out) - len(out.lstrip())
    clean = out.strip()
    cues = [EmotionCue(c.emotion, c.intensity, c.style, c.gesture, max(0, c.at_char - lead)) for c in cues]
    return Parsed(text=clean, cues=cues, invalid=invalid)


def strip(text: str) -> str:
    """Только убрать метки (для текстового чата и логов)."""
    return _LABEL.sub("", text)


def neutral() -> EmotionCue:
    return EmotionCue("neutral", 0.0, "warm", "none", 0)


def to_wire(cue: EmotionCue, turn_id: int) -> dict[str, object]:
    """Событие `emotion` протокола WS."""
    return {
        "t": "emotion",
        "emotion": cue.emotion,
        "intensity": round(cue.intensity, 3),
        "style": cue.style,
        "gesture": cue.gesture,
        "atChar": cue.at_char,
        "turnId": turn_id,
    }

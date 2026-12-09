"""Общие части распознавания речи для голосового режима v2.

Провайдер один — Fal Whisper (`fal_stt.py`), решение владельца 09.12.2026.
Здесь остаются чистые функции, которые не зависят от провайдера: склейка окон
по перекрытию, дедупликация, нарезка речи на окна, WAV в памяти и порог
«это тишина». Они проверяются без сети.

OpenAI и Groq в голосе не используются: при сбое распознавания человек
получает честное сообщение, а не незаметный платный вызов.
"""

from __future__ import annotations

import io
import math
import re
import wave
from array import array
from dataclasses import dataclass

from app.voice import config as vc

# Слова-галлюцинации Whisper: появляются на тишине и шуме, в ответ студента не годятся.
HALLUCINATIONS = (
    "продолжение следует",
    "субтитры сделал",
    "субтитры подготовил",
    "спасибо за просмотр",
    "спасибо за внимание",
    "подпишитесь на канал",
    "редактор субтитров",
    "корректор",
)

_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)
_SPACES = re.compile(r"\s+", re.UNICODE)


@dataclass(frozen=True)
class SttResult:
    text: str
    provider: str
    seconds: float
    billable_seconds: float
    cost_usd: float
    cached: bool = False


class SttError(RuntimeError):
    """Распознавание недоступно: после повторов и запасного провайдера."""


def clean_text(text: str) -> str:
    """Пробелы, служебные пометки и известные галлюцинации убираются; смысл не правится."""
    t = _SPACES.sub(" ", text.replace("\n", " ")).strip()
    t = re.sub(r"\[[^\]]{0,80}\]", "", t)  # [Music], [BLANK_AUDIO]
    low = t.lower()
    if any(h in low for h in HALLUCINATIONS):
        return ""
    # Одна и та же фраза подряд 3+ раза — это зацикливание модели, а не речь.
    t = dedupe_loops(t)
    return t.strip(" -–—.,;:")


def words(text: str) -> list[str]:
    return [w for w in _SPACES.split(text.strip()) if w]


def _key(word: str) -> str:
    return _PUNCT.sub("", word).lower()


def overlap_len(prev: str, nxt: str, max_words: int = 12) -> int:
    """Сколько слов конца `prev` совпадает с началом `nxt` (по нормализованным словам)."""
    a = [_key(w) for w in words(prev)]
    b = [_key(w) for w in words(nxt)]
    if not a or not b:
        return 0
    for size in range(min(max_words, len(a), len(b)), 0, -1):
        if a[-size:] == b[:size]:
            return size
    return 0


def merge_texts(prev: str, nxt: str) -> str:
    """Склейка окон по перекрытию: убирает дубли на стыке, порядок слов сохраняется."""
    if not prev:
        return clean_text(nxt)
    if not nxt:
        return clean_text(prev)
    size = overlap_len(prev, nxt)
    return clean_text(" ".join(words(prev) + words(nxt)[size:]))


def dedupe_loops(text: str, max_repeats: int = 2) -> str:
    """«да да да да» и повтор фразы 4 раза подряд схлопываются до двух повторов."""
    ws = words(text)
    if len(ws) < 3:
        return text
    out: list[str] = []
    i = 0
    while i < len(ws):
        collapsed = False
        for size in range(1, min(8, (len(ws) - i) // 3) + 1):
            block = [w.lower() for w in ws[i:i + size]]
            repeat = 1
            while ws[i + repeat * size:i + (repeat + 1) * size] and [w.lower() for w in ws[i + repeat * size:i + (repeat + 1) * size]] == block:
                repeat += 1
            if repeat > max_repeats:
                out.extend(ws[i:i + size * max_repeats])
                i += size * repeat
                collapsed = True
                break
        if not collapsed:
            out.append(ws[i])
            i += 1
    return " ".join(out)


def window_plan(total_samples: int, sample_rate: int, window: float = 10.0, overlap: float = 0.4) -> list[tuple[int, int]]:
    """Неперекрывающиеся по смыслу окна: шаг `window`, хвост — остаток (он тарифицируется как 10 с)."""
    if total_samples <= 0 or sample_rate <= 0:
        return []
    size = max(1, int(round(window * sample_rate)))
    step = max(1, int(round((window - overlap) * sample_rate)))
    plan: list[tuple[int, int]] = []
    start = 0
    while start < total_samples:
        end = min(start + size, total_samples)
        plan.append((start, end))
        if end >= total_samples:
            break
        start += step
    return plan


def wav_bytes(pcm: bytes, sample_rate: int = 16000) -> bytes:
    """PCM16LE mono → WAV в памяти (ffmpeg не нужен)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


def pcm_duration(pcm: bytes, sample_rate: int = 16000) -> float:
    return len(pcm) / 2 / sample_rate if sample_rate else 0.0


def hint_prompt(glossary: str = "", tail: str = "") -> str:
    """Подсказка модели: только термины и конец прошлой фразы. Ответ или вопрос не передаём никогда."""
    parts = ["Медицинская терминология, латынь, названия препаратов и дозировки."]
    g = _SPACES.sub(" ", glossary or "").strip()
    if g:
        parts.append(g[:120])
    t = _SPACES.sub(" ", tail or "").strip()
    if t:
        parts.append(t[-200:])
    return " ".join(parts)[:400]


def billable_seconds(seconds: float) -> float:
    """Groq тарифицирует минимум 10 секунд за запрос."""
    return max(10.0, math.ceil(seconds))


def silence(pcm: bytes, threshold: float | None = None) -> bool:
    """Быстрая проверка «это тишина»: не отправляем шум в платный STT (в тестах и VAD-fallback)."""
    limit = vc.STT_SILENCE_THRESHOLD if threshold is None else threshold
    count = len(pcm) // 2
    if count == 0:
        return True
    samples = array("h")
    samples.frombytes(pcm[:count * 2])
    energy = sum(abs(s) for s in samples) / count
    return energy / 32768.0 < limit

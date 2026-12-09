"""Сообщения WebSocket-протокола голосового режима v2 (этап 1, контракт §3.1).

Одно сообщение — один JSON-объект. Аудио от клиента идёт бинарными кадрами PCM16LE
16 кГц, аудио от сервера — бинарные кадры после JSON-заголовка `audio` до `audio_end`.
Валидация здесь строгая: неизвестный тип или мусор не должны ронять сессию.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

MODES = ("talk", "prepare", "self-check", "exam")
PERSONAS = ("mentor", "kind", "strict", "cheerful", "professor")
EXPLAIN_STYLES = ("auto", "simple", "analogy", "film", "scene", "story", "gossip", "mnemonic", "chain")


class ClientMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    t: Literal["start", "ptt_start", "ptt_end", "speech_start", "cancel", "text", "ping", "resume", "rate"]
    # start / resume
    sampleRate: int = Field(default=16000, ge=8000, le=48000)
    mode: str = "talk"
    persona: str = "mentor"
    subject: str | None = None
    exam: str | None = None
    question: str | None = None
    explainStyle: str = "auto"
    resumeFrom: int | None = None
    # ptt / speech_start
    source: str = "button"
    durationMs: int = 0
    rms: float = 0.0
    at: float = 0.0
    # rate (скорость диктора)
    rate: float = 0.0
    # cancel
    turnId: int | None = None
    reason: Literal["barge_in", "user", "error"] = "user"
    # text
    text: str = ""


def parse(raw: str, max_bytes: int = 64 * 1024) -> ClientMessage:
    """Разбор входящего JSON. Бросает ValueError — вызывающий отвечает `error`, а не падает."""
    if len(raw.encode("utf-8")) > max_bytes:
        raise ValueError("Сообщение слишком большое")
    try:
        return ClientMessage.model_validate_json(raw)
    except Exception as exc:
        raise ValueError(f"Некорректное сообщение: {exc}") from exc


def error(code: str, message: str, *, retryable: bool = False, turn_id: int | None = None) -> dict[str, object]:
    payload: dict[str, object] = {"t": "error", "code": code, "message": message, "retryable": retryable}
    if turn_id is not None:
        payload["turnId"] = turn_id
    return payload

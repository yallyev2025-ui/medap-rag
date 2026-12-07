"""Озвучка ответов в Telegram (MedAP, этап 5/8): только подписчикам; ответ приходит голосовым сообщением (OGG/Opus).

Движок тот же, что у сайта: Silero TTS локально, без платного OpenAI (решение
владельца 07.12.2026). Если Silero недоступна, ответ остаётся текстом и
пользователь видит понятное сообщение, а не тишину.
"""

from __future__ import annotations

import logging
import re

from aiogram.types import BufferedInputFile, Message

from app.voice.bot_audio import pcm_to_ogg
from app.voice.text import prepare_for_speech, split_for_speech
from app.voice.tts import get_tts
from config import settings

logger = logging.getLogger(__name__)

VOICE_PREMIUM_TEXT = "🔊 Голосовые ответы и голосовые вопросы — для подписчиков. Остальное работает как обычно, текстом."
SPEAK_ERROR_TEXT = "Не удалось озвучить ответ — вот он текстом выше."
MAX_VOICE_PARTS = 3

_TAGS = re.compile(r"<[^>]+>")


async def speak_to(message: Message, text: str, voice: str | None) -> bool:
    """Озвучить текст ответом на сообщение. Возвращает, получилось ли; ошибка озвучки ответ не ломает."""
    spoken = prepare_for_speech(_TAGS.sub("", text))
    if not spoken:
        return False
    parts = split_for_speech(spoken, settings.TTS_MAX_CHARS)[:MAX_VOICE_PARTS]
    tts = get_tts()
    sent = 0
    for part in parts:
        try:
            result = await tts.synth(part, voice or settings.TTS_DEFAULT_VOICE, 1.0)
            if result is None:
                continue
            ogg = await pcm_to_ogg(result.audio, result.sample_rate)
            await message.answer_voice(BufferedInputFile(ogg, filename="answer.ogg"))
            sent += 1
        except Exception:
            logger.exception("Ошибка озвучки ответа")
            break
    if sent == 0:
        await message.answer(SPEAK_ERROR_TEXT)
        return False
    return True

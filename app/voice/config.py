"""Постоянные настройки голосового режима v2.

Здесь всё, что не меняется между средами: модели, таймауты, пороги, лимиты.
В переменных окружения остаются только секрет и выключатели (`VOICE_V2`,
`GROQ_API_KEY`) — чтобы не было 40 ручек, которые никто не крутит.
"""

from __future__ import annotations

# --- STT (Groq) ---------------------------------------------------------------
STT_MODEL = "whisper-large-v3-turbo"
STT_BASE_URL = "https://api.groq.com/openai/v1"
STT_TIMEOUT = 8.0
STT_TIMEOUT_TAIL = 15.0
# Окно = минимальная тарифицируемая длина Groq (10 с); перекрытие только для стыков.
STT_WINDOW_SECONDS = 10.0
STT_OVERLAP_SECONDS = 0.4
# Fal Whisper (этап 8): тот же ключ, что у картинок, отдельный не нужен.
FAL_STT_MODEL = "fal-ai/whisper"
FAL_STT_TIMEOUT = 20.0

# --- VAD и конец реплики -------------------------------------------------------
VAD_THRESHOLD = 0.5
VAD_MIN_SPEECH_MS = 250
VAD_PREROLL_MS = 300
# В обычном разговоре хватает 1 с тишины. В экзамене студент думает дольше:
# 4 с не обрывают ответ на середине (план требует не резать паузы 3–5 с).
ENDPOINT_TALK_MS = 1000
ENDPOINT_EXAM_MS = 4000
# Страховка памяти: дольше одной реплики не копим.
MAX_SPEECH_SECONDS = 30.0
# Устный экзамен: студент отвечает 10+ минут, обрывать нельзя. 600 с — верх
# одной реплики; таймаут всей сессии (30 мин) остаётся отдельным.
MAX_SPEECH_EXAM_SECONDS = 600.0

# --- Silero TTS ---------------------------------------------------------------
SILERO_MODEL_ID = "v5_6_ru"
SILERO_FALLBACK_MODEL_ID = "v4_ru"
SILERO_SAMPLE_RATE = 24000
SILERO_THREADS = 4
SILERO_WORKERS = 2
SILERO_QUEUE = 8
TTS_CACHE_MB = 256
TTS_MAX_CHARS = 300
TTS_TIMEOUT = 8.0

# --- WebSocket-сессия ---------------------------------------------------------
# Это не продуктовый лимит, а защита памяти: одна зависшая вкладка не должна
# держать модель и буфер бесконечно.
WS_MAX_JSON_BYTES = 64 * 1024
WS_MAX_FRAME_BYTES = 8 * 1024
WS_MAX_MINUTES = 30
WS_IDLE_MINUTES = 2.0
WS_MAX_SESSIONS = 8
HISTORY_TURNS = 40

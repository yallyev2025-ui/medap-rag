"""Постоянные настройки голосового режима v2.

Здесь всё, что не меняется между средами: модели, таймауты, пороги, лимиты.
В переменных окружения остаются только секрет и выключатели (`VOICE_V2`)
— чтобы не было 40 ручек, которые никто не крутит.
"""

from __future__ import annotations

# --- STT (Fal) ----------------------------------------------------------------
# Основная модель — wizper (Whisper large-v3 turbo у Fal): он быстрее обычного
# whisper. Обычный whisper остаётся запасным, если wizper не ответил.
# Аудио уходит прямо в JSON как data URL, без загрузки в хранилище Fal: один
# синхронный POST на fal.run, никаких публичных ссылок и ожиданий хранилища.
FAL_STT_MODEL = "fal-ai/wizper"
FAL_STT_FALLBACK_MODEL = "fal-ai/whisper"
FAL_BASE_URL = "https://fal.run"
# 12 с на модель: wizper обычно отвечает за 1–3 с, но холодный старт не должен
# обрывать первую фразу. Общий потолок не даёт ждать полминуты.
FAL_STT_TIMEOUT = 12.0
FAL_STT_BUDGET = 15.0
STT_TIMEOUT_TAIL = 15.0
EXAM_WINDOW_SECONDS = 10.0
EXAM_WINDOW_OVERLAP_SECONDS = 0.4
# PTT: пока человек держит кнопку, уже накопленную речь распознаём кусками.
# После отпускания остаётся только последний хвост — финальный текст почти сразу.
PTT_WINDOW_SECONDS = 4.0
PTT_WINDOW_OVERLAP_SECONDS = 0.3
# Порог «это тишина»: ниже него запись не отправляем в платное распознавание.
# 0,006 вместо 0,01: тихая, но нормальная речь (телефон на столе) не должна
# отбрасываться.
STT_SILENCE_THRESHOLD = 0.006

# --- Deepgram (единственный провайдер речи, 14.12.2026) ----------------------
# Основная модель — nova-3-medical: медицинская специализация и русский язык
# через `language=multi`. Если качество на живых записях окажется хуже, модель
# меняется одной переменной окружения, без правки кода.
DEEPGRAM_STT_MODEL = "nova-3-medical"
DEEPGRAM_STT_LANGUAGE = "multi"
DEEPGRAM_REST_URL = "https://api.eu.deepgram.com"
DEEPGRAM_WS_URL = "wss://api.eu.deepgram.com"
# Секунды и деньги — только для `/ready`; тарифы Deepgram на 14.12.2026.
DEEPGRAM_STT_USD_PER_MINUTE = 0.0077
DEEPGRAM_KEYTERM_USD_PER_MINUTE = 0.0013
DEEPGRAM_TTS_USD_PER_1K_CHARS = 0.045
# Сколько ждём финальный текст после Finalize. 1,5 с — потолок: лучше отдать
# уже подтверждённые сегменты, чем держать студента.
DEEPGRAM_STT_FINALIZE_MS = 1500
# Тишина после последнего финального сегмента: добираем хвост, но не ждём зря.
DEEPGRAM_STT_FINAL_QUIET_MS = 250
# Подсказка модели, где пауза. Конец реплики решает локальный VAD.
DEEPGRAM_STT_ENDPOINTING_MS = 300
# Deepgram закрывает простой; KeepAlive дешевле переподключения.
DEEPGRAM_STT_KEEPALIVE_S = 5.0
DEEPGRAM_STT_TIMEOUT = 20.0
# Батч-фолбэк может получить всю длинную реплику (до 10 минут в экзамене):
# 90 с хватает на загрузку и обработку, но не держит студента бесконечно.
DEEPGRAM_STT_BATCH_TIMEOUT = 90.0
# Keyterm Prompting: до 100 терминов и 500 токенов на запрос. Держим запас.
DEEPGRAM_KEYTERMS_MAX = 90
DEEPGRAM_KEYTERM_WORDS_MAX = 300
# Flux TTS: 24 кГц linear16 — то же, что играет браузер без пересчёта.
DEEPGRAM_TTS_SAMPLE_RATE = 24000
DEEPGRAM_TTS_TIMEOUT = 15.0
# Первый звук после первого фрагмента ждём недолго: лучше отдать текст и
# понятную ошибку, чем молчать секундами. Дальше между кусками аудио — пауза
# не больше idle-таймаута.
DEEPGRAM_TTS_FIRST_AUDIO_TIMEOUT = 2.5
DEEPGRAM_TTS_IDLE_TIMEOUT = 6.0
# Русские голоса Flux TTS по персонажам звонка (утверждено владельцем 14.12.2026).
DEEPGRAM_VOICES = {
    "mentor": "flux-mikhail-ru",
    "kind": "flux-olga-ru",
    "strict": "flux-kirill-ru",
    "cheerful": "flux-polina-ru",
    "professor": "flux-natalia-ru",
}
# Старые имена голосов (Silero и OpenAI) → голос Flux: настройки сайта и
# сохранённые предпочтения студентов продолжают работать.
DEEPGRAM_VOICE_ALIASES = {
    "eugene": "flux-mikhail-ru",
    "baya": "flux-olga-ru",
    "aidar": "flux-kirill-ru",
    "xenia": "flux-polina-ru",
    "kseniya": "flux-natalia-ru",
    "onyx": "flux-mikhail-ru",
    "nova": "flux-olga-ru",
    "echo": "flux-kirill-ru",
    "shimmer": "flux-polina-ru",
    "fable": "flux-natalia-ru",
    "alloy": "flux-mikhail-ru",
}
DEEPGRAM_TTS_CHUNK_CHARS = 120

# --- VAD и конец реплики -------------------------------------------------------
VAD_THRESHOLD = 0.5
VAD_MIN_SPEECH_MS = 250
VAD_PREROLL_MS = 300
# В обычном разговоре хватает 0,8 с тишины. В экзамене студент думает дольше:
# 3 с не обрывают ответ на середине (план требует не резать паузы 2,5–3 с).
ENDPOINT_TALK_MS = 800
ENDPOINT_EXAM_MS = 3000
# Долгий ответ (20–60 с) нельзя резать на паузе 2–3 с: после 8 с речи порог
# тишины поднимается до 2,5 с. Короткий вопрос по-прежнему отвечает через 0,8 с.
ENDPOINT_LONG_AFTER_MS = 8000
ENDPOINT_LONG_PAUSE_MS = 2500
# Сколько секунд после конца реплики ещё считаем продолжением мысли: если
# человек задумался и продолжил, это одна фраза, а не два вопроса. 3 с — как в
# рабочей версии: длинное окно склеивало уже распознанную фразу со следующей и
# заставляло распознавать всё заново.
CONTINUATION_WINDOW_SECONDS = 3.0
# Страховка памяти: дольше одной реплики не копим. 180 с: студент может
# рассказывать ответ две-три минуты без пауз, и это не должно обрываться.
# Буфер нужен только для батч-пути и запасного распознавания; в потоковом
# режиме звук уходит в Deepgram сразу.
MAX_SPEECH_SECONDS = 180.0
# После конца реплики (особенно PTT) хвост/эхо не должны запускать новую
# реплику и отменять ответ. Короткий карантин для VAD.
VAD_TAIL_COOLDOWN_S = 0.45
VAD_END_COOLDOWN_S = 0.2
# Устный экзамен: студент отвечает 10+ минут, обрывать нельзя. 600 с — верх
# одной реплики; таймаут всей сессии (30 мин) остаётся отдельным.
MAX_SPEECH_EXAM_SECONDS = 600.0

# --- TTS: Inworld TTS 1.5 Max через Fal ----------------------------------------
# Единственный синтез речи (15.12.2026): живые русские голоса, ключ Fal.
INWORLD_TTS_MODEL = "fal-ai/inworld-tts"
INWORLD_TTS_TIMEOUT = 20.0
INWORLD_TTS_CONNECT_TIMEOUT = 3.0
# PCM16 24 кГц — то же, что играет браузер без пересчёта.
INWORLD_TTS_SAMPLE_RATE = 24000
# Тариф Fal на 15.12.2026: $0,01 за 1000 знаков (для оценки расхода в /ready).
INWORLD_TTS_USD_PER_1K_CHARS = 0.01
# Сколько фраз синтезируем параллельно, пока звучит первая.
INWORLD_TTS_CONCURRENCY = 4
TTS_CACHE_MB = 256
TTS_MAX_CHARS = 300
# Фрагмент до 260 знаков: целое предложение не рвём, но длинное режем по запятым.
TTS_CHUNK_CHARS = 260

# --- WebSocket-сессия ---------------------------------------------------------
# Это не продуктовый лимит, а защита памяти: одна зависшая вкладка не должна
# держать модель и буфер бесконечно.
WS_MAX_JSON_BYTES = 64 * 1024
WS_MAX_FRAME_BYTES = 8 * 1024
WS_MAX_MINUTES = 30
WS_IDLE_MINUTES = 2.0
WS_MAX_SESSIONS = 8
HISTORY_TURNS = 40

# --- Приветствие --------------------------------------------------------------
# Ассистент представляется сам, до первого вопроса. Это не ход LLM: одна
# короткая фраза, синтез Inworld, эмоция joy и жест «wave» — так разговор
# начинается сразу, а не с тишины.
ASSISTANT_NAME = "Импульс"
GREETINGS = {
    "talk": "Привет! Я Импульс. О чём поговорим?",
    "prepare": "Привет! Я Импульс. С чего начнём?",
    "self-check": "Привет! Я Импульс. Проверим, что вы помните?",
    "exam": "Привет! Я Импульс. Начинаем экзамен.",
}


def greeting_for(mode: str) -> str:
    return GREETINGS.get(mode, GREETINGS["talk"])

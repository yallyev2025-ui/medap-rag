# Голосовой режим v2

Непрерывный голосовой разговор вместо записи кусками: PCM-поток, серверный VAD,
Groq STT, локальный Silero TTS, эмоции и персонажи. Старый HTTP-путь
(`MediaRecorder` → `/api/call/hear` → `/api/call/turn`) остаётся рабочим и является
откатом.

## Схема

```
Браузер (AudioWorklet, PCM16 16 кГц)
  → WS wss://<rag>/voice/ws?t=<токен>&mode=&persona=
      ├─ Silero VAD → границы реплики, pre/post-roll
      ├─ распознавание: Fal whisper (IMAGE_API_KEY) или Groq, без OpenAI
      └─ POST <site>/api/call/turn  (tts=off)
            └─ существующая логика диалога/экзамена/оценки (Next)
      ← NDJSON: say / heard / exam / done
      ├─ эмоции [[e:…]] → событие emotion
      ├─ Silero TTS (24 кГц, кэш, кроссфейд) → binary audio
      └─ сбой Silero → ответ остаётся текстом (без платного отката)
  ← Web Audio планировщик (turnId, отмена, без щелей)
```

Почему WS в `medap-rag`: эмбеддер и реранкер уже занимают ~4.5 ГБ в этом процессе.
Второй сервис с моделью Silero удвоил бы память и добавил сетевой хоп.

## Что уже в коде

| Этап | Состояние |
|---|---|
| 0. Предпосылки | флаги, конфиг, `docs/voice/decisions.md`; **замеры не делались** — по решению владельца проверяет он |
| 1. Транспорт | `app/voice/{ws,session,vad,stt,store,protocol,metrics}.py`, клиент `audio-engine/mic/voice-client/protocol` |
| 2. Silero TTS | `app/voice/tts.py`: ленивая загрузка, пул, кэш LRU, ресемплинг, кроссфейд; платного отката нет |
| 3. Эмоции/персонажи | `app/voice/emotions.py`, `apps/web/src/lib/call/personas.ts`, конверт в `real.ts` (только WS-путь) |
| 3b. Контекст | `apps/web/src/lib/call/context.ts`: конспект темы/билета при старте, поиск только как запасной |
| 7–8. Экзамен и Telegram | пауза 4 с, реплика до 10 минут; бот — Groq STT + Silero OGG/Opus |
| 9–10. Замеры и выкатка | `scripts/voice_load.py`, `load-report.md`, `runbook.md` |

Бот (`bot/voice_reply.py`) использует тот же движок: Groq STT и Silero TTS
(OGG/Opus через `ffmpeg`). OpenAI в голосе больше не используется — решение
владельца 07.12.2026.

## Включение

Новых адресов вписывать не нужно.

1. На `medap-rag`:
   - `VOICE_V2=1` (по умолчанию уже 1; `0` — откат)
   - `IMAGE_API_KEY` (Fal, тот же ключ, что у картинок) **или** `GROQ_API_KEY`
   - `SLIDES_SITE_URL` и `SERVICE_TOKEN` — как раньше
2. На сайте (`apps/web`):
   - `MEDAP_RAG_API_URL` уже задан — из него берётся `wss://…/voice/ws`
   - `MEDAP_VOICE_V2=0` — только аварийный выключатель
3. Проверить, что `wss://…/voice/ws` открывается снаружи (прокси/сертификат).

Откат: `MEDAP_VOICE_V2=0` на сайте (старый звонок) или `VOICE_V2=0` на сервере
(WS-эндпоинт закрывается).

## Ограничения этой итерации

- Замеры RTF/нагрузки не делались: цифры в `baseline.md` заполняет владелец.
- Биллинг: Silero бесплатен (CPU), платного OpenAI в голосе нет. Существующие
  резерв/списание в Next не тронуты — двойного списания нет.
- Экзаменационная сессия по-прежнему живёт в Next; WS только передаёт `exam`-события
  и `voiceSession`.
- Мобильный маскот (этап 4) не подключён: эмоции уже приходят событиями `emotion`
  и складываются в `data-emotion`/`data-gesture` на странице звонка.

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
      ├─ Groq whisper-large-v3-turbo (окна 10 с, LCP-склейка) → OpenAI Whisper (fallback)
      └─ POST <site>/api/call/turn  (tts=off)
            └─ существующая логика диалога/экзамена/оценки (Next)
      ← NDJSON: say / heard / exam / done
      ├─ эмоции [[e:…]] → событие emotion
      ├─ Silero TTS (24 кГц, кэш, кроссфейд) → binary audio
      └─ OpenAI TTS (fallback) → mp3
  ← Web Audio планировщик (turnId, отмена, без щелей)
```

Почему WS в `medap-rag`: эмбеддер и реранкер уже занимают ~4.5 ГБ в этом процессе.
Второй сервис с моделью Silero удвоил бы память и добавил сетевой хоп.

## Что уже в коде

| Этап | Состояние |
|---|---|
| 0. Предпосылки | флаги, конфиг, `docs/voice/decisions.md`; **замеры не делались** — по решению владельца проверяет он |
| 1. Транспорт | `app/voice/{ws,session,vad,stt,store,protocol,metrics}.py`, клиент `audio-engine/mic/voice-client/protocol` |
| 2. Silero TTS | `app/voice/tts.py`: ленивая загрузка, пул, кэш LRU, ресемплинг, кроссфейд, откат на OpenAI |
| 3. Эмоции/персонажи | `app/voice/emotions.py`, `apps/web/src/lib/call/personas.ts`, конверт в `real.ts` (только WS-путь) |

Бот (`bot/voice_reply.py`) по-прежнему использует OpenAI TTS: Silero + OGG/Opus для
Telegram не включены — это отдельный шаг, чтобы не менять голос бота без A/B.

## Включение

1. На `medap-rag`:
   - `VOICE_V2=1`
   - `GROQ_API_KEY=…` (можно позже: без ключа работает OpenAI Whisper)
   - `VOICE_TTS_MODE=ws`
   - `VOICE_SITE_URL=https://www.medapstudy.ru` (или `SLIDES_SITE_URL`)
2. На сайте (`apps/web`):
   - `MEDAP_VOICE_V2=1`
   - `MEDAP_VOICE_WS_URL=wss://<rag-host>` (CSP `connect-src` добавится сам)
3. Проверить, что `wss://…/voice/ws` открывается снаружи (прокси/сертификат).

Откат: `MEDAP_VOICE_V2=0` на сайте (мгновенно, без деплоя кода — переменная
читается на старте процесса Next; при изменении нужен перезапуск контейнера).
Полный откат: `VOICE_V2=0` + `VOICE_TTS_MODE=next`.

## Ограничения этой итерации

- Замеры RTF/нагрузки не делались: цифры в `baseline.md` заполняет владелец.
- Биллинг: Silero бесплатен (CPU), расход OpenAI-откатa пишется в журнал `medap-rag`.
  Существующие резерв/списание в Next не тронуты — двойного списания нет.
- Экзаменационная сессия по-прежнему живёт в Next; WS только передаёт `exam`-события
  и `voiceSession`.
- Мобильный маскот (этап 4) не подключён: эмоции уже приходят событиями `emotion`
  и складываются в `data-emotion`/`data-gesture` на странице звонка.

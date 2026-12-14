# Голосовой режим v2

Непрерывный голосовой разговор вместо записи кусками: PCM-поток, серверный VAD,
потоковое распознавание Deepgram `nova-3-medical`, потоковый синтез Deepgram Flux
TTS, эмоции и персонажи. Старого HTTP-звонка (`MediaRecorder` →
`/api/call/hear`) больше нет: при сбое клиент показывает повтор, а не другой
формат.

## Схема

```
Браузер (AudioWorklet, PCM16 16 кГц)
  → WS wss://<rag>/voice/ws?t=<токен>&mode=&persona=&hint=
      ├─ Silero VAD → границы реплики, pre-roll 300 мс
      ├─ Deepgram /v1/listen: streaming, nova-3-medical, language=multi
      │    ├─ interim → partial (в LLM не уходит)
      │    └─ Finalize → финальный текст
      └─ POST <site>/api/call/turn  (tts=off)
            └─ существующая логика диалога/экзамена/оценки (Next)
      ← NDJSON: say / heard / exam / done
      ├─ эмоции [[e:…]] → событие emotion
      ├─ Flux TTS /v2/speak: Speak + Flush на фрагмент → binary PCM16
      └─ сбой озвучки → ответ остаётся текстом, без смены провайдера
  ← Web Audio планировщик (turnId, отмена, без щелей, потоковые блоки ~100 мс)
```

Почему WS в `medap-rag`: эмбеддер и реранкер уже занимают ~4.5 ГБ в этом
процессе. Отдельный сервис добавил бы сетевой хоп и второй экземпляр VAD.

## Что уже в коде

| Этап | Состояние |
|---|---|
| 0. Предпосылки | флаги, конфиг, `docs/voice/decisions.md`; живые замеры — за владельцем |
| 1. Транспорт | `app/voice/{ws,session,vad,store,protocol,metrics}.py`, клиент `audio-engine/mic/voice-client/protocol` |
| 2. STT | `app/voice/deepgram_stt.py`: streaming + REST, keyterms, Finalize, KeepAlive, без автоматического отката |
| 3. TTS | `app/voice/deepgram_tts.py`: `/v2/speak`, Speak/Flush/Interrupt, PCM16 24 кГц, кэш коротких фраз |
| 4. Учёт | `app/voice/usage.py`, `app/voice/balance.py`: секунды, знаки, ошибки, остаток кредита |
| 5. Эмоции/персонажи | `app/voice/emotions.py`, `apps/web/src/lib/call/personas.ts`; голоса Flux по персонажам |
| 6. Экзамен и Telegram | пауза 3 с, реплика до 10 минут; бот — Deepgram STT + Flux TTS OGG/Opus |
| 7. Замеры и выкатка | `scripts/voice_load.py`, `load-report.md`, `runbook.md` |

Бот (`bot/voice_reply.py`) использует тот же движок: Deepgram STT и Flux TTS
(OGG/Opus через `ffmpeg`). OpenAI/Groq/Inworld/Silero в активном голосе не
используются.

## Включение

Новых адресов вписывать не нужно.

1. На `medap-rag`:
   - `DEEPGRAM_API_KEY` (единственный обязательный ключ речи)
   - `STT_PROVIDER=deepgram`, `TTS_PROVIDER=deepgram` (значения по умолчанию)
   - при желании `DEEPGRAM_PROJECT_ID` — для остатка кредита в `/ready`
   - `SLIDES_SITE_URL` и `SERVICE_TOKEN` — как раньше
   - `VOICE_V2=1` (`0` — аварийное отключение)
2. На сайте (`apps/web`):
   - `MEDAP_RAG_API_URL` уже задан — из него берётся `wss://…/voice/ws`
   - `MEDAP_VOICE_V2=0` — только аварийный выключатель
3. Проверить, что `wss://…/voice/ws` открывается снаружи (прокси/сертификат).

Откат: `STT_PROVIDER=fal`, `TTS_PROVIDER=inworld|silero` и перезапуск
`medap-rag` (старый код остался). Полное отключение — `MEDAP_VOICE_V2=0` на
сайте и/или `VOICE_V2=0` на сервере.

## Ограничения этой итерации

- Живые замеры задержки/нагрузки на боевом сервере — за владельцем; цифры в
  `baseline.md` не выдумываются.
- Учёт расхода — оценка по тарифам и фактическим секундам/знакам; точный счёт
  показывает кабинет Deepgram.
- Экзаменационная сессия по-прежнему живёт в Next; WS только передаёт
  `exam`-события и `voiceSession`.
- Мобильный маскот (этап 4) подключён: эмоции приходят событиями `emotion` и
  складываются в `data-emotion`/`data-gesture` на странице звонка.

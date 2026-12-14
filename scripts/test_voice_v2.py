"""Голосовой режим v2 без сети, базы и моделей: python -m scripts.test_voice_v2.

Проверяем то, что чаще всего ломается и что дешевле поймать здесь, чем в звонке:
ударения и раскрытие сокращений, метки эмоций, склейку окон STT, endpointing и
арифметику PCM.
"""

from app.voice import config as vc
from app.voice import emotions, selftest, stt, tts, vad
from app.voice import store as st_mod
from app.voice.call_link import sign_call_token, verify_call_token
from app.voice.metrics import TurnMetrics, last_turn, record_probe, recent_probes
from app.voice.text import ACCENT, prepare_for_flux, read_pressure, split_tts

checks = 0


def ok(cond: bool, what: str) -> None:
    global checks
    assert cond, what
    checks += 1


# --- текст и ударения ---------------------------------------------------------
spoken = prepare_for_flux("[[e:joy:0.7:warm:nod]] **Анамнез** и эмболия, АД 120/80 мм рт. ст.")
ok("[[e:" not in spoken and "**" not in spoken, "метка эмоции и разметка вырезаны")
ok(f"анамне{ACCENT}з" in prepare_for_flux("анамнез"), "словарное ударение поставлено")
ok(f"эмболи{ACCENT}я" in spoken, "ударение из старого словаря переведено в U+0301")
ok("120 на 80" in spoken, "давление читается «на»")
ok("2024/2025" == read_pressure("2024/2025"), "даты не трогаем")
ok("10/20" == read_pressure("10/20"), "числа меньше 40 не трогаем")
ok(prepare_for_flux("отёк") == "отёк", "«ё» не размечиваем")
parts = split_tts("Доза 5 мг/кг внутрь. " * 30, limit=120)
ok(all(len(p) <= 120 for p in parts), "фрагменты не длиннее лимита")
ok(any("мг/кг" in p for p in parts), "дозировка не разорвана")
ok(all(not p.startswith("кг") for p in parts), "не режем посреди «мг/кг»")

# --- эмоции -------------------------------------------------------------------
parsed = emotions.parse("Привет! [[e:joy:0.9:warm:nod]] Отличный ответ. [[e:sternness:0.9:strict]] Но дозу уточним.")
ok("[[" not in parsed.text and "Привет! Отличный ответ." in parsed.text, "метки вырезаны из субтитров")
ok([c.emotion for c in parsed.cues] == ["joy", "sternness"], "эмоции по порядку")
ok(parsed.cues[1].intensity == 0.5, "негатив ограничен 0,5")
ok(parsed.cues[0].at_char == len("Привет! "), "позиция эмоции в очищенном тексте")
bad = emotions.parse("[[e:злость:2]] текст")
ok(bad.cues[0].emotion == "neutral" and bad.invalid == 1, "неизвестная эмоция → neutral, счётчик")
capped = emotions.parse("[[e:anger:1]] опасный миф")
ok(capped.cues[0].intensity == 0.6, "anger не громче 0,6")
ok(emotions.parse("[[e:joy:0.4:weird:jump]] x").cues[0].style == "warm", "неизвестный стиль → warm")

# --- STT: склейка, дубли, окна ------------------------------------------------
ok(stt.merge_texts("у пациента боль в груди", "боль в груди и одышка") == "у пациента боль в груди и одышка", "склейка по перекрытию без дублей")
ok(stt.merge_texts("первая фраза", "вторая фраза") == "первая фраза вторая фраза", "без перекрытия — просто склейка")
ok(stt.merge_texts("", "текст") == "текст", "пустое начало")
ok(stt.dedupe_loops("да да да да да") == "да да", "зацикливание схлопнуто")
ok(stt.clean_text("[Music] Спасибо за просмотр") == "", "галлюцинация выброшена")
ok(stt.clean_text("  боль   в  груди ") == "боль в груди", "пробелы")
ok(stt.silence(b"\x00\x00" * 16000), "тишина распознана")
ok(not stt.silence(b"\x00\x40" * 16000), "громкий сигнал не считается тишиной")
record_probe("selftest", bytes=32000, chars=12)
probe = recent_probes()[-1]
ok(probe["event"] == "selftest" and probe["chars"] == 12, "/ready получает последнюю попытку STT")
turn = TurnMetrics("s", 1, "talk")
turn.set("stt_ms", 120)
turn.emit()
ok(last_turn()["stt_ms"] == 120, "/ready получает тайминги последнего хода")
sample_pcm, sample_rate = selftest._read_pcm()
ok(sample_rate == 16000 and len(sample_pcm) > 16000 * 2, "образец самопроверки — 16 кГц PCM16")
ok(selftest.status()["status"] == "pending", "самопроверка ждёт старта")

# --- режимы и конец реплики ---------------------------------------------------
ok(vc.ENDPOINT_TALK_MS == 800, "в разговоре конец реплики ждёт 0,8 с")
ok(2500 <= vc.ENDPOINT_EXAM_MS <= 3000, "в экзамене пауза 2,5–3 с — студент думает")
ok(vc.CONTINUATION_WINDOW_SECONDS >= 3.0, "продолжение мысли склеивается с запасом")
ok(vc.ENDPOINT_LONG_PAUSE_MS >= 2500 and vc.ENDPOINT_LONG_AFTER_MS <= 8000, "долгий ответ не режется паузой 2–3 с")

# --- endpointing --------------------------------------------------------------
ep = vad.Endpointer(end_silence_ms=1000, min_speech_ms=250, max_speech_ms=30000)
events = [ep.feed(i < 9) for i in range(45)]  # 9 кадров речи (288 мс), затем тишина
ok(events[7] == "start", "начало речи после min_speech")
ok("end" in events, "конец речи по тишине")
ep2 = vad.Endpointer(end_silence_ms=2500, min_speech_ms=250, max_speech_ms=30000)
[ep2.feed(True) for _ in range(10)]
ok(ep2.feed(False) is None, "в экзамене пауза 1 с не завершает реплику")
ok(ep2.feed(True) is None, "речь продолжается")
ep3 = vad.Endpointer(end_silence_ms=1000, min_speech_ms=250, max_speech_ms=500)
[ep3.feed(True) for _ in range(8)]
got = [ep3.feed(True) for _ in range(12)]
ok("max" in got, "долгая речь принудительно завершается")

# --- PCM / TTS ----------------------------------------------------------------
pcm = b"\x00\x10" * 2400
ok(len(tts.resample_pcm16(pcm, 24000, 12000)) == len(pcm) // 2, "понижение частоты вдвое")
ok(len(tts.concat_pcm16([pcm, pcm], sample_rate=24000)) < len(pcm) * 2, "кроссфейд не добавляет длину")
from app.voice.inworld_tts import InworldTts  # noqa: E402

ok(InworldTts.name == "inworld", "у Inworld есть имя для /ready")
loud = b"\x00\x40" * 100
ok(max(abs(int.from_bytes(loud[i:i + 2], "little", signed=True)) for i in range(0, len(loud), 2)) > 0, "подготовка сэмплов")
cache = tts.LruCache(max_mb=1)
item = tts.TtsResult(b"\x00" * 1000, "pcm16", 24000, 0.0, "inworld")
cache.put("a", item)
ok(cache.get("a") is item and cache.hits == 1, "кэш попадает")
for i in range(2000):
    cache.put(f"k{i}", tts.TtsResult(b"\x00" * 1000, "pcm16", 24000, 0.0, "inworld"))
ok(cache.size_bytes <= 1024 * 1024, "кэш ограничен по памяти")

# --- память сессии ------------------------------------------------------------
store = st_mod.SessionStore(max_items=2, ttl_seconds=60)
key = st_mod.SessionStore.key_for("секретный-токен")
store.put(key, st_mod.Snapshot(history=[{"role": "student", "text": "вопрос"}], turn_id=3))
restored = store.get(key)
ok(restored is not None and restored.turn_id == 3 and restored.history[0]["text"] == "вопрос", "история переживает переподключение")
store.put(st_mod.SessionStore.key_for("b"), st_mod.Snapshot())
store.put(st_mod.SessionStore.key_for("c"), st_mod.Snapshot())
ok(store.size() == 2, "хранилище ограничено по числу сессий")

# --- токен --------------------------------------------------------------------
secret = "секрет"
token = sign_call_token(secret, 42, "Патологическая физиология", now=1000, ttl=3600)
claims = verify_call_token(secret, token, now=1500)
ok(claims is not None and claims["tg"] == "42", "подпись принята")
ok(verify_call_token(secret, token, now=9999) is None, "просроченный токен отклонён")
ok(verify_call_token("другой", token, now=1500) is None, "чужая подпись отклонена")
ok(verify_call_token(secret, token[:-1] + "0", now=1500) is None, "подмена MAC отклонена")

print(f"voice_v2: {checks} проверок прошло")

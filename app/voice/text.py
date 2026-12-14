"""Подготовка текста ответа ментора к озвучке (MedAP, этап 5). Чистая логика: без сети, базы и моделей.

Что делает: убирает разметку, ссылки и метки источников, раскрывает сокращения и единицы,
подставляет ударения из словаря (для голосов, которые принимают «+» перед ударной гласной), режет длинный
текст на части по абзацам и предложениям.
"""

from __future__ import annotations

import re

# Сокращения и единицы → как их читают вслух. Порядок важен: длинные сначала.
SPOKEN: list[tuple[str, str]] = [
    (r"мм\s*рт\.?\s*ст\.?", "миллиметров ртутного столба"),
    (r"мкмоль/л", "микромоль на литр"),
    (r"ммоль/л", "миллимоль на литр"),
    (r"мг/дл", "миллиграммов на децилитр"),
    (r"мг/кг", "миллиграммов на килограмм"),
    (r"мкг/мл", "микрограммов на миллилитр"),
    (r"г/л", "граммов на литр"),
    (r"уд\./мин\.?", "ударов в минуту"),
    (r"в\s+ч\.\s*числе", "в том числе"),
    (r"т\.\s*е\.", "то есть"),
    (r"т\.\s*к\.", "так как"),
    (r"т\.\s*д\.", "так далее"),
    (r"т\.\s*п\.", "тому подобное"),
    (r"и\s+др\.", "и другие"),
    (r"напр\.", "например"),
    (r"см\.", "смотрите"),
    (r"\bАД\b", "артериальное давление"),
    (r"\bЧСС\b", "частота сердечных сокращений"),
    (r"\bЧДД\b", "частота дыхательных движений"),
    (r"\bСОЭ\b", "скорость оседания эритроцитов"),
    (r"\bДВС\b", "диссеминированное внутрисосудистое свёртывание"),
    (r"\bТЭЛА\b", "тромбоэмболия лёгочной артерии"),
    (r"\bИБС\b", "ишемическая болезнь сердца"),
    (r"\bОРДС\b", "острый респираторный дистресс-синдром"),
    (r"\bPubMed\b", "паб-мед"),
    (r"%", " процентов"),
    (r"°С|°C", " градусов Цельсия"),
]

# Слова с трудным ударением: слово → слово с «+» перед ударной гласной (формат принимают Piper и подобные).
STRESS: dict[str, str] = {
    "эмболия": "эмбол+ия",
    "тромбоз": "тромб+оз",
    "ишемия": "ишем+ия",
    "гипоксия": "гипокс+ия",
    "гангрена": "гангр+ена",
    "некроз": "некр+оз",
    "воспаление": "воспалени+е",
    "патогенез": "патог+енез",
    "этиология": "этиол+огия",
    "дефис": "деф+ис",
    "анамнез": "ан+амнез",
    "диагноз": "диагн+оз",
    "ацидоз": "ацид+оз",
    "алкалоз": "алкал+оз",
    "отёк": "от+ёк",
}

_LINK = re.compile(r"\bhttps?://\S+", re.IGNORECASE)
_MD_LINK = re.compile(r"\[([^\]]+)\]\((?:[^)]+)\)")
_MARK = re.compile(r"\[\d+(?:[,–-]\s*\d+)*\]")
# Метки эмоций [[e:joy:0.7:warm:nod]] — не озвучиваются и не показываются (этап 3).
_EMOTION = re.compile(r"\[\[\s*e\s*:[^\]]*\]\]")
_CODE = re.compile(r"`+([^`]*)`+")
_EMPH = re.compile(r"(\*\*|__|\*|_)(.+?)\1")
_HEAD = re.compile(r"^\s{0,3}#{1,6}\s*", re.MULTILINE)
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+", re.MULTILINE)
_SOURCE_LINE = re.compile(r"^\s*(?:Источники?|Литература)\s*:.*$", re.MULTILINE | re.IGNORECASE)
_SPACES = re.compile(r"[ \t]+")


def strip_markup(text: str) -> str:
    """Разметка, ссылки и метки источников уходят: вслух их не читают."""
    t = text.replace("\r", "")
    t = _SOURCE_LINE.sub("", t)
    t = _EMOTION.sub("", t)
    t = _MD_LINK.sub(r"\1", t)
    t = _LINK.sub("", t)
    t = _MARK.sub("", t)
    t = _CODE.sub(r"\1", t)
    t = _EMPH.sub(r"\2", t)
    t = _HEAD.sub("", t)
    t = _BULLET.sub("", t)
    t = _SPACES.sub(" ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def expand_spoken(text: str) -> str:
    t = text
    for pattern, spoken in SPOKEN:
        t = re.sub(pattern, spoken, t)
    t = read_pressure(_SPACES.sub(" ", t).strip())
    return t


def apply_stress(text: str, stress: dict[str, str] | None = None) -> str:
    """Подставляет «+» перед ударной гласной в словарных словах (регистр сохраняется, окончания — по началу слова)."""
    table = STRESS if stress is None else stress

    def repl(m: re.Match[str]) -> str:
        word = m.group(0)
        low = word.lower()
        for key, marked in table.items():
            if low.startswith(key):
                out = marked + word[len(key):]
                return out[0].upper() + out[1:] if word[0].isupper() else out
        return word

    return re.sub(r"[А-Яа-яЁё]{4,}", repl, text)


def prepare_for_speech(text: str, *, stress: bool = False) -> str:
    """Полный путь: разметка → сокращения → (по желанию) ударения. Для OpenAI ударения не нужны."""
    t = expand_spoken(strip_markup(text))
    return apply_stress(t) if stress else t


# --- Silero TTS (этап 2): ударение комбинирующим знаком, а не «+» ---------------
# Silero принимает ударение знаком U+0301 сразу после ударной гласной и «ё».
# Свой словарь перекрывает авто-ударение там, где модель ошибается на медицинских
# терминах: лучше отметить вручную, чем переозвучивать ответ.
ACCENT = "\u0301"

# Слово → ударная форма с U+0301. Ключ — начало слова, чтобы работали окончания.
STRESS_ACUTE: dict[str, str] = {
    "анамнез": f"анамне{ACCENT}з",
    "диагноз": f"диа{ACCENT}гноз",
    "диагностика": f"диагно{ACCENT}стика",
    "патогенез": f"патогене{ACCENT}з",
    "этиология": f"этиоло{ACCENT}гия",
    "эмболия": f"эмболи{ACCENT}я",
    "тромбоз": f"тромбо{ACCENT}з",
    "тромбоцитопения": f"тромбоцитопени{ACCENT}я",
    "ишемия": f"ишеми{ACCENT}я",
    "гипоксия": f"гипокси{ACCENT}я",
    "гангрена": f"гангре{ACCENT}на",
    "некроз": f"некро{ACCENT}з",
    "воспаление": f"воспале{ACCENT}ние",
    "ацидоз": f"ацидо{ACCENT}з",
    "алкалоз": f"алкало{ACCENT}з",
    "аорта": f"ао{ACCENT}рта",
    "аортальный": f"аорта{ACCENT}льный",
    "анемия": f"анеми{ACCENT}я",
    "гемолиз": f"гемо{ACCENT}лиз",
    "гемостаз": f"гемоста{ACCENT}з",
    "коагуляция": f"коагуля{ACCENT}ция",
    "фибринолиз": f"фибриноли{ACCENT}з",
    "сепсис": f"се{ACCENT}псис",
    "инфаркт": f"инфа{ACCENT}ркт",
    "инсульт": f"инсу{ACCENT}льт",
    "стенокардия": f"стенока{ACCENT}рдия",
    "гипертензия": f"гиперте{ACCENT}нзия",
    "гипотензия": f"гипотензи{ACCENT}я",
    "гипергликемия": f"гипергликеми{ACCENT}я",
    "гипогликемия": f"гипогликеми{ACCENT}я",
    "гиперкалиемия": f"гиперкалиеми{ACCENT}я",
    "гипокалиемия": f"гипокалиеми{ACCENT}я",
    "гиперкальциемия": f"гиперкальциеми{ACCENT}я",
    "гипокальциемия": f"гипокальциеми{ACCENT}я",
    "гипернатриемия": f"гипернатриеми{ACCENT}я",
    "гипонатриемия": f"гипонатриеми{ACCENT}я",
    "аритмия": f"аритми{ACCENT}я",
    "тахикардия": f"тахикарди{ACCENT}я",
    "брадикардия": f"брадикарди{ACCENT}я",
    "экстрасистолия": f"экстрасисто{ACCENT}лия",
    "атеросклероз": f"атеросклеро{ACCENT}з",
    "пневмония": f"пневмони{ACCENT}я",
    "пневмоторакс": f"пневмото{ACCENT}ракс",
    "гидроторакс": f"гидрото{ACCENT}ракс",
    "бронхит": f"бронхи{ACCENT}т",
    "бронхиолит": f"бронхиоли{ACCENT}т",
    "трахеит": f"трахеи{ACCENT}т",
    "ларингит": f"ларинги{ACCENT}т",
    "фарингит": f"фаринги{ACCENT}т",
    "гастрит": f"гастри{ACCENT}т",
    "гепатит": f"гепати{ACCENT}т",
    "панкреатит": f"панкреати{ACCENT}т",
    "холецистит": f"холецисти{ACCENT}т",
    "аппендицит": f"аппендици{ACCENT}т",
    "пиелонефрит": f"пиелонефри{ACCENT}т",
    "гломерулонефрит": f"гломерулонефри{ACCENT}т",
    "цистит": f"цисти{ACCENT}т",
    "уретрит": f"уретри{ACCENT}т",
    "энцефалит": f"энцефали{ACCENT}т",
    "менингит": f"менинги{ACCENT}т",
    "миокардит": f"миокарди{ACCENT}т",
    "перикардит": f"перикарди{ACCENT}т",
    "эндокардит": f"эндокарди{ACCENT}т",
    "артрит": f"артри{ACCENT}т",
    "артроз": f"артро{ACCENT}з",
    "остеопороз": f"остеопоро{ACCENT}з",
    "остеомиелит": f"остеомиели{ACCENT}т",
    "дерматит": f"дермати{ACCENT}т",
    "экзема": f"экзе{ACCENT}ма",
    "псориаз": f"псориа{ACCENT}з",
    "асцит": f"асци{ACCENT}т",
    "анурия": f"анури{ACCENT}я",
    "олигурия": f"олигури{ACCENT}я",
    "полиурия": f"полиури{ACCENT}я",
    "гематурия": f"гематури{ACCENT}я",
    "протеинурия": f"протеинури{ACCENT}я",
    "дизурия": f"дизури{ACCENT}я",
    "никтурия": f"никтури{ACCENT}я",
    "гипертермия": f"гипертерми{ACCENT}я",
    "гипотермия": f"гипотерми{ACCENT}я",
    "лихорадка": f"лихора{ACCENT}дка",
    "интоксикация": f"интоксика{ACCENT}ция",
    "дегидратация": f"дегидрата{ACCENT}ция",
    "регидратация": f"регидрата{ACCENT}ция",
    "аспирация": f"аспира{ACCENT}ция",
    "аускультация": f"аускульта{ACCENT}ция",
    "перкуссия": f"перку{ACCENT}ссия",
    "пальпация": f"пальпа{ACCENT}ция",
    "биопсия": f"биопси{ACCENT}я",
    "терапия": f"терапи{ACCENT}я",
    "хирургия": f"хиру{ACCENT}ргия",
    "симптом": f"симпто{ACCENT}м",
    "синдром": f"синдро{ACCENT}м",
    "прогноз": f"прогно{ACCENT}з",
    "ремиссия": f"реми{ACCENT}ссия",
    "рецидив": f"рециди{ACCENT}в",
    "метастаз": f"метаста{ACCENT}з",
    "абсцесс": f"абсце{ACCENT}сс",
    "аневризма": f"аневри{ACCENT}зма",
    "тромбофлебит": f"тромбофлеби{ACCENT}т",
    "варикоз": f"варико{ACCENT}з",
    "лимфома": f"лимфо{ACCENT}ма",
    "лейкоз": f"лейко{ACCENT}з",
    "миелома": f"миело{ACCENT}ма",
    "саркома": f"сарко{ACCENT}ма",
    "карцинома": f"карцино{ACCENT}ма",
    "аденома": f"адено{ACCENT}ма",
    "эрозия": f"эро{ACCENT}зия",
    "стеноз": f"стено{ACCENT}з",
    "окклюзия": f"окклю{ACCENT}зия",
    "перфорация": f"перфора{ACCENT}ция",
    # Частые слова в ответах и вопросах (стемы, чтобы работали окончания).
    "одышк": f"оды{ACCENT}шк",
    "цианоз": f"циано{ACCENT}з",
    "сердцебиени": f"сердцебие{ACCENT}ни",
    "головокружени": f"головокруже{ACCENT}ни",
    "сознани": f"созна{ACCENT}ни",
    "обморок": f"о{ACCENT}бморок",
    "рвот": f"рво{ACCENT}т",
    "диаре": f"диаре{ACCENT}",
    "желтух": f"желту{ACCENT}х",
    "бледност": f"бле{ACCENT}дност",
    "дыхани": f"дыха{ACCENT}ни",
    "давлени": f"давле{ACCENT}ни",
    "артериальн": f"артериа{ACCENT}льн",
    "систоличес": f"систоли{ACCENT}чес",
    "диастоличес": f"диастоли{ACCENT}чес",
    "кровообращени": f"кровообраще{ACCENT}ни",
    "кровотечени": f"кровотече{ACCENT}ни",
    "кровоизлияни": f"кровоизлия{ACCENT}ни",
    "кислород": f"кислоро{ACCENT}д",
    "обмен": f"обме{ACCENT}н",
    "энерги": f"эне{ACCENT}рги",
    "фермент": f"ферме{ACCENT}нт",
    "гормон": f"гормо{ACCENT}н",
    "рецептор": f"реце{ACCENT}птор",
    "клетк": f"кле{ACCENT}тк",
    "организм": f"органи{ACCENT}зм",
    "функци": f"фу{ACCENT}нкци",
    "структур": f"структу{ACCENT}р",
    "причин": f"причи{ACCENT}н",
    "механизм": f"механи{ACCENT}зм",
    "стади": f"ста{ACCENT}ди",
    "период": f"пери{ACCENT}од",
    "течени": f"тече{ACCENT}ни",
    "хроничес": f"хрони{ACCENT}чес",
    "патологичес": f"патологи{ACCENT}чес",
    "физиологичес": f"физиологи{ACCENT}чес",
    "клиничес": f"клини{ACCENT}чес",
    "лечени": f"лече{ACCENT}ни",
    "профилактик": f"профила{ACCENT}ктик",
    "реабилитаци": f"реабилита{ACCENT}ци",
    "операци": f"опера{ACCENT}ци",
    "показани": f"показа{ACCENT}ни",
    "противопоказани": f"противопоказа{ACCENT}ни",
    "осложнени": f"осложне{ACCENT}ни",
    "смертност": f"сме{ACCENT}ртност",
    "нормальн": f"норма{ACCENT}льн",
    "выраженн": f"вы{ACCENT}раженн",
    "умеренн": f"уме{ACCENT}ренн",
    "местн": f"ме{ACCENT}стн",
}


def _acute(marked: str) -> str:
    """«эмбол+ия» → «эмболи́я»: «+» ставится перед ударной гласной."""
    out: list[str] = []
    for ch in marked:
        if ch == "+":
            if out:
                out[-1] = out[-1] + ACCENT
            continue
        out.append(ch)
    return "".join(out)


def _acute_table(extra: dict[str, str] | None = None) -> dict[str, str]:
    table = {key: _acute(value) for key, value in STRESS.items()}
    table.update(STRESS_ACUTE)
    if extra:
        table.update(extra)
    return table


def apply_stress_acute(text: str, extra: dict[str, str] | None = None) -> str:
    """Ударение для Silero: U+0301 после ударной гласной. «ё» не трогаем — она ударная сама."""
    table = _acute_table(extra)

    def repl(m: re.Match[str]) -> str:
        word = m.group(0)
        if "ё" in word.lower() or ACCENT in word:
            return word
        low = word.lower()
        for key, marked in table.items():
            if low.startswith(key):
                out = marked + word[len(key):]
                return out[0].upper() + out[1:] if word[0].isupper() else out
        return word

    return re.sub(r"[А-Яа-яЁё]{4,}", repl, text)


def prepare_for_silero(text: str) -> str:
    """Полный путь для локального синтеза: без разметки и меток, с сокращениями и ударениями."""
    return apply_stress_acute(expand_spoken(strip_markup(text)))


def prepare_for_flux(text: str) -> str:
    """Текст для Deepgram Flux: разметка/сокращения как обычно, плюс ударения U+0301.

    Применяется только к тексту, который уходит в TTS. В чат и субтитры
    уходит исходный текст без ударений.
    """
    t = expand_spoken(strip_markup(text))
    return t if ACCENT in t else apply_stress_acute(t)


_PRESSURE = re.compile(r"(?<![\d/])(\d{2,3})/(\d{2,3})(?![\d/])")


def read_pressure(text: str) -> str:
    """«120/80» читается «120 на 80», но даты и дроби не трогаем: оба числа 40…300 и верхнее больше нижнего."""

    def repl(m: re.Match[str]) -> str:
        top, bottom = int(m.group(1)), int(m.group(2))
        if 40 <= top <= 300 and 40 <= bottom <= 300 and top > bottom:
            return f"{top} на {bottom}"
        return m.group(0)

    return _PRESSURE.sub(repl, text)


_TTS_STOPS = re.compile(r"(?<=[.!?…;:])\s+")


def split_tts(text: str, limit: int = 180) -> list[str]:
    """Режет ответ на фрагменты для синтеза: не рвёт числа, дозировки и аббревиатуры, склеивает короткие."""
    limit = max(40, limit)
    chunks: list[str] = []
    for sentence in _TTS_STOPS.split(text.strip()):
        sentence = sentence.strip()
        if not sentence:
            continue
        # Длинное предложение режем по запятым и тире — там разрыв безопасен.
        pieces = [p for p in re.split(r"(?<=[,—–])\s+", sentence) if p]
        buf = ""
        for piece in pieces:
            while len(piece) > limit:
                cut = max(piece.rfind(" ", 0, limit), piece.rfind("-", 0, limit))
                cut = cut if cut > limit // 3 else limit
                if buf:
                    chunks.append(buf)
                    buf = ""
                chunks.append(piece[:cut].strip())
                piece = piece[cut:].strip()
            if len(buf) + len(piece) + 1 > limit and buf:
                chunks.append(buf)
                buf = piece
            else:
                buf = f"{buf} {piece}".strip()
        if buf:
            chunks.append(buf)
    return [c for c in chunks if c]



def split_for_speech(text: str, limit: int = 1200) -> list[str]:
    """Режет по абзацам, а слишком длинный абзац — по предложениям; части не длиннее `limit` знаков."""
    parts: list[str] = []
    for para in [p.strip() for p in text.split("\n") if p.strip()]:
        if len(para) <= limit:
            parts.append(para)
            continue
        buf = ""
        for sentence in re.split(r"(?<=[.!?])\s+", para):
            while len(sentence) > limit:
                cut = sentence.rfind(" ", 0, limit)
                cut = cut if cut > limit // 2 else limit
                if buf:
                    parts.append(buf)
                    buf = ""
                parts.append(sentence[:cut].strip())
                sentence = sentence[cut:].strip()
            if len(buf) + len(sentence) + 1 > limit and buf:
                parts.append(buf)
                buf = sentence
            else:
                buf = f"{buf} {sentence}".strip()
        if buf:
            parts.append(buf)
    return parts

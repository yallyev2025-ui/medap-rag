"""Планировщик исследования (этап 1 Mentor 2.0).

Вопрос студента сначала превращается в план: что обязательно раскрыть и какими
словами искать. План нужен по трём причинам:

1. **Полнота.** Одна длинная фраза даёт модели размазанный ответ: на вопрос
   «Таламус: все ядра, группы, функции каждого ядра» одна выдача приносит три
   ядра из двенадцати. Части вопроса — отдельные поисковые фразы.
2. **Проверка.** Без списка обязательных пунктов не с чем сравнивать готовый
   ответ, и «полно» превращается в «модель написала много букв».
3. **Экономия.** Простой вопрос не нуждается в плане и втором круге поиска.
   Планировщик на дешёвой модели вызывается только там, где план окупается.

Модуль держит две половины: **чистые** решения (`looks_complex`,
`fallback_plan` — проверяются тестом без сети и без модели) и **вызов модели**
(`plan_research`), который при любой ошибке откатывается на чистую половину.
Отказ планировщика не должен ронять ответ студенту.
"""

import re
from dataclasses import dataclass, replace

from app.research.text import meaningful_words
from app.workflows.expand import query_variants, topic_query

# Виды задач. От вида зависит и формат ответа, и нужен ли многошаговый поиск.
KIND_SIMPLE = "simple"      # короткий факт: «что такое ацидоз»
KIND_EXPLAIN = "explain"    # объяснение механизма
KIND_CONSPECT = "conspect"  # полный конспект по теме
KIND_COMPARE = "compare"    # сравнение препаратов/методов
KIND_LIST = "list"          # перечисление: классификация, все виды, функции каждого
KIND_CLINICAL = "clinical"  # клинический вопрос: диагностика, лечение, дозы
KIND_RESEARCH = "research"  # разбор исследования или рекомендаций

KINDS = (KIND_SIMPLE, KIND_EXPLAIN, KIND_CONSPECT, KIND_COMPARE, KIND_LIST, KIND_CLINICAL, KIND_RESEARCH)

# Признаки составного запроса. Не медицинский шаблон, а признаки самой
# формулировки: просят перечислить, сравнить, сделать конспект или раскрыть
# несколько сторон. Такой вопрос без плана почти всегда выходит неполным.
_COMPLEX = re.compile(
    r"\b(все|всё|всех|кажд\w+|перечисл\w*|классификац\w*|виды|типы|формы|"
    r"сравн\w*|отличи\w*|разниц\w*|конспект\w*|подробн\w*|полн\w+|"
    r"механизм\w*|патогенез\w*|этиолог\w*|диагностик\w*|лечени\w*|"
    r"доз\w*|схем\w*|показан\w*|противопоказан\w*|осложнен\w*|"
    r"рекомендац\w*|исследован\w*|доказательств\w*)\b",
    re.IGNORECASE,
)

_SPLIT = re.compile(r"[,;:()\n]|\s[—–-]\s")
_SPACES = re.compile(r"\s+")
_TAIL = re.compile(r"[\s.!?…:;,-]+$")

# Вопросы, которые звучат как одна тема, но на самом деле требуют полного
# разбора: «топография сердца», «строение почки», «функции черепных нервов».
# Это не шаблон болезни: слова лишь подсказывают, что одной фразой ответ не
# собрать. Сам список пунктов всё равно строит модель под конкретный вопрос.
_TOPIC_SHAPE = re.compile(
    r"\b(топограф\w*|строени\w*|анатом\w*|иннервац\w*|кровоснабж\w*|"
    r"функци\w*|ветв\w*|ядр\w*|проекци\w*|границ\w*|синтопи\w*|"
    r"скелетотопи\w*|голотопи\w*|классификац\w*|вид\w*|тип\w*|форм\w*)\b",
    re.IGNORECASE,
)

# Число в вопросе («12 черепных нервов», «три стадии») — почти всегда
# перечисление, даже если нет слова «все». Ловим цифры и частые числительные.
_NUMBER = re.compile(
    r"\b(\d{1,2}|двенадцат\w*|одиннадцат\w*|десят\w*|девят\w*|восем\w*|"
    r"сем\w*|шест\w*|пят\w*|четыр\w*|тр\w*|дв\w*)\b",
    re.IGNORECASE,
)

# Совсем короткий вопрос-определение: планировщик ему не нужен, ответ ищется
# одной фразой. Всё остальное — включая «12 черепных нервов» и «топографию
# сердца» — идёт через план, иначе полноту нечем проверить.
_SIMPLE_FACT = re.compile(
    r"^\s*(что\s+такое|кто\s+такой|что\s+значит|дай\s+определение|определение)\b",
    re.IGNORECASE,
)

# Порог «вопрос из нескольких частей»: три и больше смысловых слов в части и
# хотя бы две части. Односложный вопрос («что такое ацидоз») сюда не попадает.
_MIN_WORDS_IN_PART = 2
_MAX_QUERIES = 8
# Обычный вопрос: модель не должна раздувать план. Перечисление — можно:
# двенадцать нервов обязаны стать двенадцатью пунктами, а не «несколько».
_MAX_ASPECTS = 8
_MAX_ASPECTS_LIST = 16


@dataclass(frozen=True)
class Aspect:
    """Обязательный пункт ответа.

    `weight` 2 — без него ответ неполный (определение, классификация, лечение);
    1 — желательно, но пропуск не делает ответ неверным.
    `from_requirement` — пункт прямо назван студентом («и лечение тоже»), такие
    не выбрасываются при сокращении плана.
    """

    title: str
    weight: int = 1
    from_requirement: bool = False


@dataclass(frozen=True)
class ResearchPlan:
    """План одного вопроса. Пустой план — законное состояние: искать как раньше."""

    kind: str
    goal: str
    aspects: tuple[Aspect, ...]
    queries: tuple[str, ...]
    # Сложный вопрос: нужен второй круг поиска при пробелах.
    deep: bool = False
    # Откуда план: `model` | `code` — видно в диагностике, не влияет на ответ.
    origin: str = "code"

    @property
    def must(self) -> tuple[Aspect, ...]:
        return tuple(a for a in self.aspects if a.weight >= 2)

    @property
    def empty(self) -> bool:
        return not self.queries


def _parts(question: str) -> list[str]:
    base = " ".join((question or "").split())
    return [p.strip(" .?!") for p in _SPLIT.split(base) if p.strip(" .?!")]


def looks_complex(question: str) -> bool:
    """Нужен ли план и второй круг. Решает формулировка, а не длина ответа:
    «сравни А и Б», «все ядра и функции каждого», «сделай полный конспект» —
    сложные даже в одну строку."""
    if not question or len(question.strip()) < 12:
        return False
    if _COMPLEX.search(question):
        return True
    parts = _parts(question)
    long_parts = [p for p in parts if len(meaningful_words(p)) >= _MIN_WORDS_IN_PART]
    if len(long_parts) >= 2:
        return True
    # Длинный вопрос без маркеров: две и больше фразы — тоже несколько тем.
    return len(re.findall(r"[.?!]", question)) >= 2 and len(meaningful_words(question)) >= 8


def needs_plan(question: str) -> bool:
    """Нужен ли план ответа (и вызов дешёвого планировщика).

    Раньше план включался только по словам «все», «перечисли», «механизм».
    Из-за этого «12 черепных нервов» и «топография сердца» считались простыми:
    один поиск одной фразой, без пунктов, без проверки полноты и без добора.
    Студент видел неполный ответ или отказ, хотя материал в учебнике был.

    Теперь план нужен всему, что не является коротким вопросом-определением:
    число или «топография/строение/функции» в вопросе — уже достаточный
    признак. Простой вопрос («что такое ацидоз») по-прежнему не платит за
    планировщика.
    """
    text = " ".join((question or "").split())
    if not text or len(text) < 8:
        return False
    if looks_complex(text):
        return True
    words = meaningful_words(text)
    if _NUMBER.search(text) and len(words) >= 2:
        return True
    if _TOPIC_SHAPE.search(text) and len(words) >= 2:
        return True
    if _SIMPLE_FACT.match(text) and len(words) <= 5:
        return False
    return len(words) >= 2


def guess_kind(question: str) -> str:
    """Вид задачи по формулировке — запасной вариант, когда модель недоступна."""
    q = (question or "").lower()
    # Границы слов обязательны: «ацидоз» содержит «доз», но это не вопрос о дозах.
    if re.search(r"\b(конспект|план ответа|шпаргалк)", q):
        return KIND_CONSPECT
    if re.search(r"\b(сравн|отличи|разниц|лучше|хуже)", q):
        return KIND_COMPARE
    if re.search(r"\b(перечисл|классификац|все виды|все формы|кажд\w+)", q):
        return KIND_LIST
    if re.search(r"\b(доз|схем\w+ лечен|назнач|противопоказан|показан)", q):
        return KIND_CLINICAL
    if re.search(r"\b(клиническ\w+ рекомендац|исследован|доказательств)", q):
        return KIND_RESEARCH
    if re.search(r"\b(механизм|патогенез|почему|как работает|объясни)", q):
        return KIND_EXPLAIN
    return KIND_SIMPLE


def looks_like_bare_topic(question: str) -> bool:
    """Сообщение — только название темы («Антикоагулянты», «12 черепных нервов»).

    Студент не обязан знать, из каких разделов состоит тема. Такое сообщение
    по умолчанию означает «раскрой тему полно», а не «дай одно определение».
    """
    text = " ".join((question or "").split())
    if not text or len(text) > 80 or re.search(r"[?!]", text):
        return False
    if re.match(r"^\s*(что\s+такое|кто\s+такой|что\s+значит|определение)\b", text, re.IGNORECASE):
        return False
    if re.search(r"\b(сделай|придумай|объясни|расскажи|перепиши|сократи|сравни)\b", text, re.IGNORECASE):
        return False
    words = meaningful_words(text)
    return 1 <= len(words) <= 4


def fallback_plan(question: str) -> ResearchPlan:
    """План без модели: части вопроса как пункты, `query_variants` как запросы.

    Ошибка планировщика или его отсутствие не отменяют полноту: даже без модели
    составной вопрос ищется по частям, а не одной длинной фразой.
    """
    kind = guess_kind(question)
    parts = [p for p in _parts(question) if len(meaningful_words(p)) >= _MIN_WORDS_IN_PART]
    aspects = tuple(Aspect(title=p, weight=2 if i == 0 else 1, from_requirement=True) for i, p in enumerate(parts[:_MAX_ASPECTS_LIST]))
    clean_topic = topic_query(question)
    queries = tuple(query_variants(clean_topic)[:_MAX_QUERIES])
    deep = needs_plan(question) or looks_like_bare_topic(question)
    # Планировщик недоступен, но вопрос явно перечислимый/темовой: даже с
    # запасным планом нельзя возвращаться к десяти фрагментам. Ярлык list
    # включает расширенную выдачу; пункты при этом могут быть неполными —
    # это честный запасной путь, а не обещание полноты.
    if deep and (_NUMBER.search(question) or _TOPIC_SHAPE.search(question)):
        kind = KIND_LIST
    if looks_like_bare_topic(question) and kind in (KIND_SIMPLE, KIND_EXPLAIN):
        kind = KIND_CONSPECT
    goal = clean_topic or question.strip()
    return ResearchPlan(
        kind=kind,
        goal=goal,
        aspects=aspects,
        queries=queries or (question.strip(),),
        deep=deep,
        origin="code",
    )


PLAN_SYSTEM = """Ты — медицинский методист, который готовит план ответа для студента-медика.
Тебе дают вопрос студента и, если есть, прошлые реплики разговора.

Задача: понять, какую ЦЕЛЬ студент ставит, и что обязано быть в ответе, чтобы он
не пришёл переспрашивать «а где классификация», «добавь лечение».

Правила:
- План строится под ЭТОТ вопрос, а не по универсальному шаблону болезни. На
  вопрос про сравнение препаратов нужны критерии сравнения, а не «этиология».
- Обязательные пункты — только те, без которых ответ на этот вопрос будет
  неверным или явно неполным.
- Обычный вопрос: 2–6 пунктов. Перечисление (list) — по одному пункту на
  каждый названный элемент, до 16 пунктов. Если студент назвал число
  («12 черепных нервов»), пунктов должно быть столько же, по одному на
  элемент, а не «несколько главных».
- Полнота не означает «добавить всё о теме». Не добавляй пункты, которых
  вопрос не требует: на «топографию сердца» не нужны этиология и лечение.
  Но и не ограничивайся буквальными словами вопроса: если у темы есть
  обязательные составляющие, перечисли их.
  Примеры:
  · «12 черепных нервов» → каждый нерв отдельным пунктом: номер, название,
    функция/зона иннервации; если вопрос про анатомию — ядра, выход из
    черепа, ветви; если про поражение — клинические признаки.
  · «топография сердца» → скелетотопия, синтопия, голотопия, границы,
    проекция на грудную стенку, отношение к соседним органам, проекция
    клапанов/точки аускультации, кровоснабжение и иннервация — всё, что
    входит в топографию, но не этиология/патогенез/лечение.
  · «стаз: определение, этиология, патогенез» → ровно эти три пункта;
    если студент не просил лечение, не добавляй его.
- Формулируй пункты словами темы («классификация по функции», «пороги дозы»),
  а не общими («определение»).
- Поисковые фразы — самостоятельные запросы, которые прозвучали бы в учебнике.
  Обязательно включи медицинские синонимы и латинские названия, если студент
  написал по-русски. 3–8 фраз, без повторов. Для перечисления не обязательно
  по фразе на каждый пункт: сгруппируй соседние элементы и добавь общий запрос
  по теме, чтобы не делать двенадцать тяжёлых поисков.
- Если просят форму, а не содержание («сделай мнемонику», «объясни историей»,
  «нарисуй схему», «реши тест»), ищи по ТЕМЕ, а не по слову «мнемоника»,
  «история» или «схема»: в учебнике этих слов нет. Тема — то, о чём просят
  мнемонику или схему.
- Если сообщение — ТОЛЬКО название темы без вопроса («Антикоагулянты»,
  «12 черепных нервов», «Цикл Кребса»), это запрос на полный образовательный
  разбор: kind=list или conspect, 8–16 пунктов по структуре этой дисциплины,
  6–8 поисковых фраз. Не ограничивайся определением.
- Ничего не придумывай о медицине: ты не отвечаешь, ты только планируешь поиск.

Верни JSON: {"kind": "...", "goal": "...", "must": ["..."], "nice": ["..."], "queries": ["..."]}
kind — одно из: simple, explain, conspect, compare, list, clinical, research.
goal — тема вопроса («ЭКГ», «12 черепных нервов»), а не просьба «сделай мнемонику»."""


def _clean_strings(raw, limit: int) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        text = " ".join(item.split())
        if not text or len(text) > 300 or text.lower() in {o.lower() for o in out}:
            continue
        out.append(text)
    return out[:limit]


def parse_plan(data: dict, question: str) -> ResearchPlan | None:
    """Сборка плана из ответа модели. Кривой ответ — `None`, вызывающий возьмёт
    запасной план; мусор в поля не пропускаем."""
    if not isinstance(data, dict):
        return None
    queries = _clean_strings(data.get("queries"), _MAX_QUERIES)
    if not queries:
        return None
    kind = str(data.get("kind") or "").strip()
    if kind not in KINDS:
        kind = guess_kind(question)

    # Перечисление не помещается в восемь пунктов: двенадцать нервов должны
    # остаться двенадцатью, иначе проверка полноты снова пропустит половину.
    # Смотрим и на ярлык, и на фактическое число пунктов: модель иногда называет
    # перечисление «explain», но обязательных пунктов всё равно двенадцать.
    raw_must = data.get("must")
    many_must = isinstance(raw_must, list) and len(raw_must) >= 8
    limit = _MAX_ASPECTS_LIST if kind in (KIND_LIST, KIND_CONSPECT) or many_must else _MAX_ASPECTS
    aspects: list[Aspect] = []
    for weight, field_name in ((2, "must"), (1, "nice")):
        for title in _clean_strings(data.get(field_name), limit):
            if any(a.title.lower() == title.lower() for a in aspects):
                continue
            aspects.append(Aspect(title=title, weight=weight, from_requirement=False))
    if not aspects:
        # Модель дала только запросы — пунктами станут они, чтобы проверять было с чем.
        aspects = [Aspect(title=q, weight=2 if i == 0 else 1) for i, q in enumerate(queries[: min(limit, 8)])]

    goal = " ".join(str(data.get("goal") or "").split())[:300] or question.strip()
    return ResearchPlan(
        kind=kind,
        goal=goal,
        aspects=tuple(aspects[:limit]),
        queries=tuple(queries),
        deep=True,
        origin="model",
    )


async def plan_research(question: str, turns: list[tuple[str, str]] | None = None) -> ResearchPlan:
    """План для сложного вопроса. Простой вопрос не тратит вызов модели.

    `turns` — прошлые обмены: «а добавь лечение» без истории не понять.
    """
    bare = looks_like_bare_topic(question)
    if not needs_plan(question) and not bare:
        spoken = " ".join((question or "").split())
        return ResearchPlan(
            kind=guess_kind(question),
            goal=spoken,
            aspects=(),
            queries=(spoken,),
            deep=False,
            origin="code",
        )

    # Импорт внутри функции: чистая половина модуля (планы без модели, разбор
    # ответа) должна работать без провайдера и без ключей — ею пользуются тесты.
    from app.llm import provider as llm
    from app.llm.task_map import Task

    context = ""
    if turns:
        context = "Прошлые реплики:\n" + "\n".join(
            f"Студент: {q}\nОтвет: {a[:400]}" for q, a in turns[-2:]
        ) + "\n\n"

    try:
        result = await llm.complete(
            Task.PLAN,
            [
                {"role": "system", "content": PLAN_SYSTEM},
                {"role": "user", "content": f"{context}Вопрос студента: {question}"},
            ],
            temperature=0.0,
            max_output_tokens=600,
            json_schema={"required": ["kind", "goal", "queries"]},
        )
    except llm.LLMError:
        return fallback_plan(question)

    parsed = parse_plan(result.data or {}, question)
    plan = parsed or fallback_plan(question)
    if bare and plan.kind in (KIND_SIMPLE, KIND_EXPLAIN):
        plan = replace(plan, kind=KIND_CONSPECT, deep=True)
    return plan

def normalize_question(question: str) -> str:
    """Ключ кеша планов: регистр, лишние пробелы и знаки на конце не создают новый план."""
    text = _SPACES.sub(" ", (question or "").strip().lower())
    return _TAIL.sub("", text)[:500]


def plan_to_dict(plan: ResearchPlan) -> dict:
    """План в JSON — для кеша и журнала исследования."""
    return {
        "kind": plan.kind,
        "goal": plan.goal,
        "aspects": [
            {"title": a.title, "weight": a.weight, "from_requirement": a.from_requirement}
            for a in plan.aspects
        ],
        "queries": list(plan.queries),
        "deep": plan.deep,
        "origin": plan.origin,
    }


def plan_from_dict(data: dict) -> ResearchPlan | None:
    """План из кеша. Битая или чужая запись — `None`: план соберётся заново, а не сломает ответ."""
    if not isinstance(data, dict):
        return None
    queries = tuple(q for q in data.get("queries") or [] if isinstance(q, str) and q.strip())
    if not queries:
        return None
    aspects = tuple(
        Aspect(
            title=str(item.get("title") or "").strip(),
            weight=int(item.get("weight") or 1),
            from_requirement=bool(item.get("from_requirement")),
        )
        for item in data.get("aspects") or []
        if isinstance(item, dict) and str(item.get("title") or "").strip()
    )
    return ResearchPlan(
        kind=str(data.get("kind") or "simple"),
        goal=str(data.get("goal") or "").strip() or queries[0],
        aspects=aspects[:_MAX_ASPECTS_LIST],
        queries=queries[:_MAX_QUERIES],
        deep=bool(data.get("deep", True)),
        origin="cache",
    )

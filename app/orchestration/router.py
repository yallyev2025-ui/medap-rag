"""Orchestrator / Intent Router (§5 ТЗ).

Определяет, какой workflow запускать и нужен ли дорогой Evidence pipeline вообще.
По §2 обычный безопасный немедицинский запрос («привет», «спасибо») получает
короткий ответ и НЕ запускает retrieval: MedAP остаётся medical-first продуктом,
но не платит за поиск там, где искать нечего.

Решение детерминированное: по §5 там, где хватает обычного кода, лишняя LLM не
добавляется.
"""

import re
from dataclasses import dataclass
from enum import Enum

from app.llm.task_map import Task

# Короткие бытовые обращения без медицинского содержания.
_SMALL_TALK = re.compile(
    r"^\s*(привет\w*|здравствуй\w*|добрый\s+(день|вечер|утро)|хай|hello|hi|"
    r"спасибо\w*|благодар\w+|пока|до\s+свидания|ок|окей|ясно|понял\w*|"
    r"что\s+ты\s+умеешь|кто\s+ты|как\s+дела|"
    r"нет|не\s+надо|не\s+нужно|не\s+хочу|не\s+сейчас|хватит|достаточно|стоп)[\s!.?)]*$",
    re.IGNORECASE,
)

# Просьба объяснить тему, а не ответить на конкретный вопрос.
_EXPLAIN_HINT = re.compile(
    r"\b(объясни|расскажи|разбер[иё]м|что такое|как работает|механизм|простыми словами|"
    r"мнемоник\w*|ассоциац\w*|запомнить|не\s+понял|не\s+понимаю|как\s+фильм|сценари\w*)\b",
    re.IGNORECASE,
)


class Workflow(str, Enum):
    GROUNDED_QA = "GROUNDED_QA"
    EXPLAIN = "EXPLAIN"
    CLASS_QUICK = "CLASS_QUICK"
    SMALL_TALK = "SMALL_TALK"


@dataclass(frozen=True)
class RoutingDecision:
    workflow: Workflow
    task: Task
    needs_retrieval: bool
    reason: str


_TASK_BY_WORKFLOW = {
    Workflow.GROUNDED_QA: Task.GROUNDED_QA,
    Workflow.EXPLAIN: Task.EXPLAIN,
    Workflow.CLASS_QUICK: Task.CLASS_QUICK,
    Workflow.SMALL_TALK: Task.GROUNDED_QA,
}


def route(question: str, requested_workflow: str | None = None) -> RoutingDecision:
    """Выбирает минимально достаточный workflow (§4: не каждый запрос обязан
    проходить весь pipeline).

    `requested_workflow` — явное указание клиента (например, режим «на паре» с
    образовательного сайта); оно имеет приоритет над эвристикой.
    """
    if requested_workflow:
        try:
            workflow = Workflow(requested_workflow.upper())
        except ValueError:
            workflow = Workflow.GROUNDED_QA
        else:
            return RoutingDecision(
                workflow=workflow,
                task=_TASK_BY_WORKFLOW[workflow],
                needs_retrieval=workflow is not Workflow.SMALL_TALK,
                reason="явно запрошен клиентом",
            )

    if _SMALL_TALK.match(question):
        return RoutingDecision(
            workflow=Workflow.SMALL_TALK,
            task=Task.GROUNDED_QA,
            needs_retrieval=False,
            reason="немедицинское бытовое сообщение",
        )

    if _EXPLAIN_HINT.search(question):
        return RoutingDecision(
            workflow=Workflow.EXPLAIN,
            task=Task.EXPLAIN,
            needs_retrieval=True,
            reason="просьба объяснить тему",
        )

    return RoutingDecision(
        workflow=Workflow.GROUNDED_QA,
        task=Task.GROUNDED_QA,
        needs_retrieval=True,
        reason="медицинский вопрос по материалам",
    )


# --- Семантический диспетчер (2026-12-11) ------------------------------------
# Регулярки выше остаются бесплатным быстрым путём и запасным вариантом, но
# больше не решают всё: «давай газ», «хуйня, сделай другую», «я устал» и
# «а механизм подробнее» понимает модель по истории разговора.

INTENT_CHITCHAT = "chitchat"
INTENT_TRANSFORM = "transform"
INTENT_MEDICAL = "medical"
INTENT_CLARIFY = "clarify"

CLASSIFY_SYSTEM = """Ты — диспетчер ИИ-тьютора MedAP. Тебе дают последние реплики
разговора и новое сообщение студента. Определи, что он хочет.

Верни JSON:
{"intent": "...", "search_query": "...", "answer_request": "...", "needs_search": true}

intent:
- "chitchat" — приветствие, благодарность, эмоции, болтовня, «давай газ»,
  «я устал», «как дела», вопрос о тебе. Медицинский поиск не нужен.
- "transform" — переработка предыдущего ответа: «проще», «короче», «подробнее»,
  «таблицей», «другая мнемоника», «не нравится», «хуйня», «сделай нормальную»,
  «перепиши», «а почему?» (если ответ выводится из предыдущего). Новые
  медицинские факты не требуются.
- "medical" — медицинский вопрос или тема, включая одно название темы
  («Антикоагулянты», «12 черепных нервов»). Нужен поиск.
- "clarify" — непонятно, что делать, и без уточнения нельзя ответить.

search_query — для medical: самостоятельный поисковый запрос, понятный без
истории. Раскрой отсылки: «а механизм подробнее» → «механизм действия
антикоагулянтов». Для chitchat/transform — пустая строка.
answer_request — что студент просит, одной фразой, понятной без истории.
needs_search — true только для medical.

Правила:
- «Антикоагулянты», «12 черепных нервов», «Цикл Кребса» — medical, полное
  раскрытие темы.
- «Давай газ», «ну чё», «спасибо», «я устал» — chitchat.
- Вопросы про учёбу, подготовку, мотивацию, усталость без медицинской темы —
  тоже chitchat: это разговор, а не поиск в учебнике.
- «Хуйня, сделай другую» после мнемоники — transform.
- «А почему?» после объяснения — transform, если причина уже есть в предыдущем
  ответе; иначе medical.
- Если студент соглашается с последним предложением тьютора («да», «давай»,
  «ну ищи», «ага», «давай уже») — transform, answer_request = что именно
  предложено сделать.
- Не придумывай медицинские факты. Ты только классифицируешь.

Верни ТОЛЬКО JSON."""

_CLASSIFY_SCHEMA = {"required": ["intent", "search_query", "answer_request", "needs_search"]}


@dataclass(frozen=True)
class AskPlan:
    """Что делать с сообщением: ответить, переработать, искать или уточнить."""

    intent: str
    search_query: str
    answer_request: str
    needs_search: bool
    reason: str
    # "model" — решила модель, "fallback" — старый route(), "requested" — явный режим клиента.
    source: str = "model"


def _history_block(turns: list[tuple[str, str]] | None) -> str:
    if not turns:
        return ""
    lines = []
    for q, a in turns[-6:]:
        lines.append(f"Студент: {q}")
        lines.append(f"Тьютор: {a[:400]}")
    return "Последние реплики:\n" + "\n".join(lines) + "\n\n"


def _fallback_plan(question: str, requested_workflow: str | None) -> AskPlan:
    decision = route(question, requested_workflow)
    if decision.workflow is Workflow.SMALL_TALK:
        return AskPlan(
            intent=INTENT_CHITCHAT,
            search_query="",
            answer_request=question,
            needs_search=False,
            reason=decision.reason,
            source="fallback",
        )
    return AskPlan(
        intent=INTENT_MEDICAL,
        search_query=question,
        answer_request=question,
        needs_search=True,
        reason=decision.reason,
        source="fallback",
    )


async def classify(
    question: str,
    turns: list[tuple[str, str]] | None = None,
    requested_workflow: str | None = None,
) -> AskPlan:
    """Понимает произвольное сообщение по истории. Любой сбой — старый route()."""
    if requested_workflow:
        decision = route(question, requested_workflow)
        return AskPlan(
            intent=INTENT_MEDICAL if decision.needs_retrieval else INTENT_CHITCHAT,
            search_query=question,
            answer_request=question,
            needs_search=decision.needs_retrieval,
            reason="явно запрошен клиентом",
            source="requested",
        )

    # Дешёвый путь: точное приветствие/благодарность не стоит вызова модели.
    if _SMALL_TALK.match(question):
        return AskPlan(
            intent=INTENT_CHITCHAT,
            search_query="",
            answer_request=question,
            needs_search=False,
            reason="бытовое сообщение (быстрый путь)",
            source="fallback",
        )

    from app.llm import provider as llm

    try:
        result = await llm.complete(
            Task.INTENT_ROUTER,
            [
                {"role": "system", "content": CLASSIFY_SYSTEM},
                {"role": "user", "content": f"{_history_block(turns)}Новое сообщение: {question}"},
            ],
            temperature=0.0,
            max_output_tokens=400,
            json_schema=_CLASSIFY_SCHEMA,
        )
    except Exception:
        # Диспетчер не должен ронять ответ студенту: любой сбой — старый route().
        return _fallback_plan(question, requested_workflow)

    data = result.data or {}
    intent = str(data.get("intent") or "").strip().lower()
    if intent not in (INTENT_CHITCHAT, INTENT_TRANSFORM, INTENT_MEDICAL, INTENT_CLARIFY):
        return _fallback_plan(question, requested_workflow)

    search_query = " ".join(str(data.get("search_query") or "").split())
    answer_request = " ".join(str(data.get("answer_request") or "").split()) or question
    needs_search = bool(data.get("needs_search")) and intent == INTENT_MEDICAL
    if intent == INTENT_MEDICAL and not search_query:
        search_query = question

    return AskPlan(
        intent=intent,
        search_query=search_query,
        answer_request=answer_request,
        needs_search=needs_search,
        reason="семантический диспетчер",
        source="model",
    )

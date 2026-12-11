"""Семантический диспетчер: разбор ответа модели и запасной путь.

Проверяется без сети: модель подменяется функцией, которая возвращает
заготовленный JSON. Живой провайдер здесь не нужен.
"""

import asyncio
import types

from app.llm import provider as llm
from app.orchestration.router import (
    INTENT_CHITCHAT,
    INTENT_MEDICAL,
    INTENT_TRANSFORM,
    classify,
)


def _run(coro):
    return asyncio.run(coro)


def test_small_talk_is_free_path() -> None:
    # «Привет» не должен стоить вызова модели.
    plan = _run(classify("привет"))
    assert plan.intent == INTENT_CHITCHAT
    assert plan.needs_search is False


def test_model_transform_is_parsed() -> None:
    original = llm.complete

    async def fake(task, messages, **kwargs):
        return types.SimpleNamespace(
            data={
                "intent": "transform",
                "search_query": "",
                "answer_request": "сделай другую мнемонику",
                "needs_search": False,
            }
        )

    llm.complete = fake
    try:
        plan = _run(classify("хуйня, сделай другую", [("Антикоагулянты", "Определение…")]))
    finally:
        llm.complete = original

    assert plan.intent == INTENT_TRANSFORM
    assert plan.needs_search is False
    assert plan.answer_request == "сделай другую мнемонику"


def test_model_resolves_follow_up_topic() -> None:
    original = llm.complete

    async def fake(task, messages, **kwargs):
        return types.SimpleNamespace(
            data={
                "intent": "medical",
                "search_query": "механизм действия антикоагулянтов",
                "answer_request": "раскрой механизм подробнее",
                "needs_search": True,
            }
        )

    llm.complete = fake
    try:
        plan = _run(classify("а механизм подробнее", [("Антикоагулянты", "Базовый ответ")]))
    finally:
        llm.complete = original

    assert plan.intent == INTENT_MEDICAL
    assert plan.search_query == "механизм действия антикоагулянтов"
    assert plan.needs_search is True


def test_model_failure_falls_back_to_route() -> None:
    original = llm.complete

    async def broken(task, messages, **kwargs):
        raise RuntimeError("нет провайдера")

    llm.complete = broken
    try:
        plan = _run(classify("Антикоагулянты"))
    finally:
        llm.complete = original

    assert plan.intent == INTENT_MEDICAL
    assert plan.search_query == "Антикоагулянты"
    assert plan.source == "fallback"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)

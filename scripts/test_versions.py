"""Версии обработки книги не меняют действующий поиск: python -m scripts.test_versions"""

import sys
import types

try:
    import torch  # noqa: F401
except ImportError:
    sys.modules.setdefault("rag.embedder", types.SimpleNamespace(embed_query=None))

from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.workflows.answer_cache import overlap
from db.models import BookChunk
from rag.retriever import _base_filters


def _sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))


def test_search_filters_by_active_version() -> None:
    sql = _sql(_base_filters(select(BookChunk.id), None, "pathphys", None))
    assert "book_chunks.processing_version = books.active_version" in sql
    assert "books.status IN" in sql  # прежний фильтр статуса на месте


def test_new_version_chunks_do_not_hit_old_cached_answers() -> None:
    # Кеш ответов отдаёт ответ только при общих фрагментах. После переключения версии книги поиск
    # возвращает новые id, пересечения со старым кешем нет — ответ пишется заново, ничего чистить не надо.
    old_ids = [101, 102, 103]
    new_ids = [9001, 9002, 9003]
    assert overlap(old_ids, new_ids) == 0.0
    assert overlap(old_ids, [101, 102, 9001]) > 0.5  # до переключения кеш работает как раньше


def test_exam_chat_can_disable_semantic_cache() -> None:
    # Экзаменационный ответ не берётся из смыслового кеша по похожести: два вопроса,
    # отличающиеся одним термином, — разные вопросы. Поле noCache проходит до ask().
    import inspect

    from app.api.v1 import ChatRequest, StudentAIContext
    from app.workflows.ask import _ask, ask_grounded

    ctx = StudentAIContext(userId="system")
    assert ChatRequest(question="Эпителий", context=ctx).noCache is False
    assert ChatRequest(question="Эпителий", context=ctx, noCache=True).noCache is True
    assert "no_cache" in inspect.signature(ask_grounded).parameters
    assert "no_cache" in inspect.signature(_ask).parameters


def test_general_search_never_sees_student_files() -> None:
    # Личные файлы студентов лежат с user_id; общий поиск без user_id берёт только общую базу.
    general = _sql(_base_filters(select(BookChunk.id), None, "pathphys", None))
    assert "book_chunks.user_id IS NULL" in general
    own = _sql(_base_filters(select(BookChunk.id), "документ_студента", None, None, 5, "u1"))
    assert "book_chunks.user_id =" in own and "user_id IS NULL" not in own


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)

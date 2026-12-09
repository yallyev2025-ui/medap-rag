"""Ход исследования: план → поиск по частям → проверка полноты → добор → материал для ответа.

Это не отдельный сервис и не «агент»: один вход `research_material`, который
заменяет одиночный поиск там, где вопрос составной. Всё остальное (генерация,
проверка заземления, цитаты, кеш ответов) остаётся прежним — модуль отдаёт
найденный материал и рассказ о том, что делал.

Пределы зашиты в код, а не в промпт:
- первый круг всегда один реранк (самая дорогая часть поиска);
- второй круг — только при пробелах и только один раз;
- планировщик и уточняющая проверка вызываются лишь у сложных вопросов.
"""

from dataclasses import dataclass

from app.research.coverage import Coverage, assess_coverage, confirm_gaps, gap_queries, rounded
from app.research.store import plan_with_cache
from app.research.planner import KIND_CONSPECT, KIND_LIST, ResearchPlan
from config import settings
from rag.generator import relevant_chunks
from rag.retriever import ChunkResult, retrieve, retrieve_multi


@dataclass(frozen=True)
class ResearchOutcome:
    """Что было сделано и что из этого вышло. Идёт в диагностику и в рассказ студенту."""

    plan: ResearchPlan
    coverage: Coverage
    rounds: int
    queries: tuple[str, ...]
    steps: tuple[str, ...]

    def as_dict(self) -> dict:
        return {
            "kind": self.plan.kind,
            "origin": self.plan.origin,
            "goal": self.plan.goal,
            "deep": self.plan.deep,
            "queries": list(self.queries),
            "aspects": [{"title": a.title, "weight": a.weight} for a in self.plan.aspects],
            "covered": list(self.coverage.covered),
            "gaps": [
                {"title": g.aspect.title, "weight": g.aspect.weight, "share": round(g.share, 2)}
                for g in self.coverage.gaps
            ],
            "score": rounded(self.coverage.score),
            "rounds": self.rounds,
            "steps": list(self.steps),
        }


def _uniq(chunks: list[ChunkResult]) -> list[ChunkResult]:
    seen: set[int] = set()
    out: list[ChunkResult] = []
    for chunk in chunks:
        if chunk.id in seen:
            continue
        seen.add(chunk.id)
        out.append(chunk)
    return out


def _sources(chunks: list[ChunkResult]) -> int:
    return len({chunk.book_id for chunk in chunks})


def _is_list(plan: ResearchPlan) -> bool:
    # Не только по ярлыку: если модель собрала 8+ пунктов, это уже перечисление,
    # и 10 фрагментов на него не хватит. Ярлык может ошибиться, число пунктов — нет.
    return plan.kind in (KIND_LIST, KIND_CONSPECT) or len(plan.aspects) >= 8


def _effective_top_k(plan: ResearchPlan, top_k: int) -> int:
    """Перечислению нужен кусок на каждый элемент, обычному вопросу — нет."""
    return max(top_k, settings.MENTOR_LIST_TOP_K) if _is_list(plan) else top_k


def _effective_candidates(plan: ResearchPlan, candidates: int | None) -> int | None:
    if not _is_list(plan):
        return candidates
    return max(candidates or 0, settings.MENTOR_LIST_CANDIDATES)


async def research_material(
    question: str,
    *,
    source_type: str,
    subject: str | None,
    top_k: int,
    turns: list[tuple[str, str]] | None = None,
    candidates: int | None = None,
) -> tuple[list[ChunkResult], list[ChunkResult], ResearchOutcome]:
    """Ищет материал для ответа с проверкой полноты.

    Возвращает `(все найденные куски, релевантные куски, ход исследования)`.
    Никогда не бросает исключений из-за плана: сбой планировщика или проверки
    означает «ищи как раньше», а не отказ студенту.
    """
    plan = await plan_with_cache(question, turns)
    steps: list[str] = []

    if plan.deep and plan.aspects:
        must = len(plan.must)
        steps.append(f"Разобрал вопрос: пунктов {len(plan.aspects)}, обязательных {must}")
    elif plan.deep:
        steps.append("Вопрос составной — ищу по частям")
    else:
        steps.append("Вопрос простой — ищу напрямую")

    queries = list(plan.queries) or [question]
    # Перечисление («12 черепных нервов») получает больше фрагментов и
    # кандидатов: иначе 12 пунктов не помещаются в 10 кусков, и проверка
    # полноты честно показывает пробелы там, где материал есть.
    effective_top_k = _effective_top_k(plan, top_k)
    effective_candidates = _effective_candidates(plan, candidates)
    extra_args = {"candidates": effective_candidates} if effective_candidates else {}
    if len(queries) > 1:
        chunks = await retrieve_multi(
            question,
            queries,
            source_type=source_type,
            subject=subject,
            top_k=effective_top_k,
            **extra_args,
        )
        steps.append(f"Искал по {len(queries)} формулировкам")
    else:
        chunks = await retrieve(
            question,
            source_type=source_type,
            subject=subject,
            top_k=effective_top_k,
            spread=False,
            **extra_args,
        )
        steps.append("Искал по учебникам")

    relevant = relevant_chunks(chunks)
    rounds = 1
    steps.append(f"Нашёл фрагментов: {len(chunks)}, подходящих: {len(relevant)}")
    coverage = assess_coverage(plan.aspects, relevant)

    # Второй круг: только обязательные пробелы, только один раз, только у сложных.
    if plan.deep and not coverage.full and relevant:
        if plan.aspects:
            steps.append(f"Проверил полноту: покрыто {len(coverage.covered)} из {len(plan.aspects)}")
            coverage = await confirm_gaps(plan, coverage, relevant)
        open_must = [g for g in coverage.gaps if g.aspect.weight >= 2]
        extra_limit = (
            settings.RESEARCH_EXTRA_QUERIES_LIST
            if _is_list(plan)
            else settings.RESEARCH_EXTRA_QUERIES
        )
        extra_queries = gap_queries(plan, coverage, limit=max(0, extra_limit))
        if extra_queries and (open_must or not plan.aspects):
            more = await retrieve_multi(
                question,
                extra_queries,
                source_type=source_type,
                subject=subject,
                top_k=effective_top_k,
                **extra_args,
            )
            before = {c.id for c in relevant}
            merged = _uniq([*chunks, *more])
            new_relevant = relevant_chunks(merged)
            if any(c.id not in before for c in new_relevant):
                chunks, relevant = merged, new_relevant
                rounds = 2
                steps.append("Добрал по незакрытым пунктам: " + "; ".join(extra_queries[:3]))
                coverage = assess_coverage(plan.aspects, relevant)
            if plan.aspects:
                steps.append(f"После добора покрыто {len(coverage.covered)} из {len(plan.aspects)}")

    if plan.aspects:
        steps.append(f"Итог проверки: покрыто {len(coverage.covered)} из {len(plan.aspects)}")
    steps.append(f"Источников: {_sources(relevant) or _sources(chunks)}")

    outcome = ResearchOutcome(
        plan=plan,
        coverage=coverage,
        rounds=rounds,
        queries=tuple(queries),
        steps=tuple(steps),
    )
    return chunks, relevant, outcome


def plan_titles(outcome: ResearchOutcome) -> tuple[str, ...]:
    """Полный план ответа — структура, по которой пишется ответ.

    Раньше в генерацию уходили только покрытые пункты, и при строгой проверке
    план схлопывался: ответ терял разделы и выглядел короче, чем позволял
    материал. Теперь передаём весь план, а промпт требует не упоминать пункты
    без сведений — ни заголовком, ни фразой «не указано».
    """
    return tuple(a.title for a in outcome.plan.aspects)


def covered_titles(outcome: ResearchOutcome) -> tuple[str, ...]:
    """Покрытые пункты — для диагностики; в текст ответа они не превращаются."""
    return tuple(outcome.coverage.covered)
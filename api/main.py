"""HTTP-обёртка над `rag.retriever.retrieve()` для внешних потребителей (например,
сценариста рилсов в репозитории `medap`). Бот (`bot/main.py`) — основной потребитель
для людей через Telegram; этот API — для сервисов.

Запускается В ТОМ ЖЕ процессе, что и бот (см. `bot/main.py`), а не отдельным
Railway-сервисом — чтобы не грузить эмбеддер (~2.2 ГБ) и реранкер (~2.3 ГБ) дважды.
Из-за этого сервис в Railway теперь должен быть проброшен как web (слушает $PORT),
а не как чистый polling-воркер — см. README про переменные окружения.

Авторизация — простой статический ключ в заголовке `X-API-Key` (сверяется с
`RAG_API_KEY` из конфига). Этого достаточно для внутреннего сервис-сервис вызова
(сценарист medap → этот API); если понадобится публичный доступ — усилить отдельно.
"""

import asyncio
import logging

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.admin.routes import router as admin_router
from app.api.v1 import router as v1_router
from app.security.body_size import MaxBodySizeMiddleware, v1_body_limits
from app.security.admin_boundary import AdminBoundaryMiddleware

from config import settings
from constants import SOURCE_TEXTBOOK, clinrek_label, subject_label
from db.models import Book
from db.session import async_session
from rag.generator import NO_CONTEXT_ANSWER, generate_answer, relevant_chunks
from rag.retriever import ChunkResult, retrieve

logger = logging.getLogger(__name__)

app = FastAPI(title="MedAP Student AI")

# /v1 — стабильный контракт для образовательного сайта MedAP (§27 ТЗ),
# /admin — закрытая панель управления (дополнение к ТЗ, раздел 2).
# Оба подключаются к ЭТОМУ приложению, а не поднимают свой процесс: эмбеддер и
# реранкер занимают ~4.5 ГБ и должны жить в памяти в единственном экземпляре.
app.include_router(v1_router)
app.include_router(admin_router)
# Голосовой режим v2 (план docs/voice): WS живёт в этом же процессе, чтобы модель
# Silero и эмбеддер не дублировались в памяти. При VOICE_V2=0 эндпоинт закрывается.
from app.voice import ws as voice_ws  # noqa: E402

app.include_router(voice_ws.router)


async def _voice_keep_warm() -> None:
    """Держим wizper и TTS тёплыми между звонками: холодный старт съедает секунды."""
    from app.voice.fal_stt import make_stt
    from app.voice.tts import get_tts

    while True:
        await asyncio.sleep(90)
        try:
            await make_stt().warmup()
        except Exception as exc:
            logger.warning("Прогрев STT не удался: %s", exc)
        try:
            await get_tts().warmup()
        except Exception as exc:
            logger.warning("Прогрев TTS не удался: %s", exc)


@app.on_event("startup")
async def _voice_v2_warmup() -> None:
    # Прогрев в фоне: не задерживает старт бота и healthcheck.
    asyncio.create_task(voice_ws.warmup())
    # Лёгкий прогрев STT: 0,3 с аудио в wizper, чтобы модель проснулась до
    # первой фразы человека. Результат не важен, ошибка не валит процесс.
    from app.voice.fal_stt import make_stt

    asyncio.create_task(make_stt().warmup())
    asyncio.create_task(_voice_keep_warm())

# Лимит на размер тела запроса ДО парсинга в модель (батч 14, app/security/body_size.py) —
# запас ~40% сверх декодированного MB-предела задачи: тело — это base64 (+33%) плюс
# сама JSON-обёртка, легитимный запрос ровно на предельный размер файла не должен
# отбиваться здесь раньше точной проверки внутри обработчика/workflow.
app.add_middleware(
    MaxBodySizeMiddleware,
    limits=v1_body_limits(),
)
app.add_middleware(AdminBoundaryMiddleware)


def _source_str(c: ChunkResult) -> str:
    """[Автор, Название, стр. N] — тот же формат, что бот показывает пользователю."""
    head = f"{c.author}, {c.title}" if c.author else c.title
    if c.page_from is None:
        return head
    if c.page_from == c.page_to:
        return f"{head}, стр. {c.page_from}"
    return f"{head}, стр. {c.page_from}-{c.page_to}"


class SearchRequest(BaseModel):
    question: str = Field(..., min_length=1, description="Поисковый запрос (тема/вопрос)")
    source_type: str | None = Field(
        None, description="'учебник' или 'клинрек'; None — без фильтра (не рекомендуется, базы разной природы)"
    )
    subject: str | None = Field(
        None,
        description="Предмет учебника (pathanatomy/pathphys/physiology/anatomy/biochemistry/pharmacology/other) "
        "или категория клинрека (взрослые/дети/взрослые_и_дети); None — без фильтра по предмету",
    )
    top_k: int | None = Field(None, ge=1, le=50, description="Сколько фрагментов вернуть после реранка; по умолчанию — настройка сервиса")
    focus_document: bool = Field(
        False, description="Только для клинреков: сфокусироваться на одной доминирующей рекомендации вместо смеси нескольких"
    )


class SearchResultItem(BaseModel):
    content: str
    subject: str
    author: str
    title: str
    page_from: int | None
    page_to: int | None
    # None у находок только по ключевым словам (BM25): у них нет векторной
    # дистанции — retriever.RetrievedChunk.distance тоже float | None. С
    # обязательным float весь /search падал 500 на любом предмете, где
    # попадалась такая находка (патофизиология, 04.10.2026)
    distance: float | None
    rerank_score: float | None


def _check_api_key(x_api_key: str = Header(default="")) -> None:
    if not settings.RAG_API_KEY:
        logger.error("RAG_API_KEY не задан в конфиге сервиса — /search отключён")
        raise HTTPException(status_code=503, detail="RAG API не сконфигурирован (нет RAG_API_KEY на сервере)")
    if x_api_key != settings.RAG_API_KEY:
        raise HTTPException(status_code=401, detail="Неверный или отсутствующий X-API-Key")


@app.get("/health")
async def health() -> dict:
    """Живость процесса. Ничего не ждёт: ни базу, ни модели — только «сервер слушает»."""
    return {"status": "ok"}


@app.get("/ready")
async def ready():
    """Готовность отвечать по материалам: база доступна и модели поиска загружены.

    Платформа деплоя проверяет `/health` (жив ли процесс), а этот адрес нужен
    людям и мониторингу: «starting» — сервер уже принимает запросы, но тяжёлые
    компоненты ещё греются (ТЗ 22.11.2026: не выдавать занятость за поломку).
    """
    from fastapi.responses import JSONResponse

    from app.readiness import ModelsState, models_state
    from sqlalchemy import text as sql_text

    db_ok = True
    try:
        async with async_session() as session:
            await session.execute(sql_text("select 1"))
    except Exception:
        db_ok = False

    models = models_state()
    status = "ready" if db_ok and models is ModelsState.READY else "starting"
    code = 200 if db_ok else 503

    return JSONResponse(
        status_code=code,
        content={"status": status, "db": db_ok, "models": models.value, "voice": voice_ws.status()},
    )


class SubjectItem(BaseModel):
    code: str  # значение subject как в БД — передавай обратно в /answer и /search
    label: str  # человекочитаемое название


@app.get("/subjects", response_model=list[SubjectItem])
async def subjects(source_type: str = SOURCE_TEXTBOOK, _: None = Depends(_check_api_key)) -> list[SubjectItem]:
    """Реально загруженные предметы (для учебников — динамически, что фактически
    есть в базе, а не статичный список; так внешний потребитель — сценарист рилсов
    в medap — не привязан к жёсткому набору дисциплин и подхватывает новые предметы
    без изменений кода). Для клинреков категории — фиксированная таксономия
    (взрослые/дети/взрослые_и_дети), это не то, что "загружено", а всегда одни и те
    же 3 значения — их проще жёстко задать на стороне потребителя (см. constants.CLINREK_CATEGORIES),
    но эндпоинт всё равно отвечает и на них для единообразия API.
    """
    stmt = select(Book.subject).where(Book.source_type == source_type).distinct().order_by(Book.subject)
    async with async_session() as session:
        result = await session.execute(stmt)
        codes = [row[0] for row in result.all()]

    label_fn = subject_label if source_type == SOURCE_TEXTBOOK else clinrek_label
    return [SubjectItem(code=c, label=label_fn(c)) for c in codes]


@app.post("/search", response_model=list[SearchResultItem])
async def search(req: SearchRequest, _: None = Depends(_check_api_key)) -> list[SearchResultItem]:
    kwargs = dict(source_type=req.source_type, subject=req.subject, focus_document=req.focus_document)
    if req.top_k is not None:
        kwargs["top_k"] = req.top_k

    chunks = await retrieve(req.question, **kwargs)
    return [
        SearchResultItem(
            content=c.content,
            subject=c.subject,
            author=c.author,
            title=c.title,
            page_from=c.page_from,
            page_to=c.page_to,
            distance=c.distance,
            rerank_score=c.rerank_score,
        )
        for c in chunks
    ]


class AnswerRequest(BaseModel):
    question: str = Field(..., min_length=1, description="Тема/вопрос для ответа по материалам")
    source_type: str = Field(SOURCE_TEXTBOOK, description="'учебник' (по умолчанию) или 'клинрек'")
    subject: str | None = Field(
        None, description="Предмет учебника (pathanatomy/pathphys/physiology/...) или категория клинрека"
    )
    top_k: int | None = Field(None, ge=1, le=50)


class AnswerResponse(BaseModel):
    found: bool  # False = по теме в материалах ничего релевантного не нашлось
    answer: str  # готовый, заземлённый и проверенный ответ по учебникам (или "" если found=false)
    sources: list[str]  # ["Автор, Название, стр. N", ...]


@app.post("/answer", response_model=AnswerResponse)
async def answer(req: AnswerRequest, _: None = Depends(_check_api_key)) -> AnswerResponse:
    """Готовый ОТВЕТ бота по материалам (retrieve → generate_answer с проверкой
    заземления), а не сырые фрагменты. Это то, что потребитель (сценарист рилсов
    в medap) должен «переделывать под видео»: факты уже собраны, сверены с учебником
    и снабжены источниками.

    ВАЖНО: в отличие от бота, здесь при отсутствии материалов НЕ включается фолбэк
    на общие знания ИИ — возвращаем `found=false, answer=""`. Для генерации видео
    факты обязаны быть из учебников, поэтому «нет материала» = честный отказ, а
    решение (стоп/повтор) принимает вызывающая сторона.
    """
    kwargs = dict(source_type=req.source_type, subject=req.subject)
    if req.top_k is not None:
        kwargs["top_k"] = req.top_k

    chunks = await retrieve(req.question, **kwargs)
    relevant = relevant_chunks(chunks)
    if not relevant:
        return AnswerResponse(found=False, answer="", sources=[])

    generated = await generate_answer(req.question, chunks, source_type=req.source_type)
    text = generated.text
    # generate_answer может всё равно отказать, если контекст лишь упоминает тему
    # без раскрытия (см. его системный промпт), либо Verification Layer не смогла
    # подтвердить ответ даже после перегенерации — тогда возвращаем "не найдено".
    if text.strip() == NO_CONTEXT_ANSWER.strip():
        return AnswerResponse(found=False, answer="", sources=[])

    sources = [_source_str(c) for c in relevant]
    return AnswerResponse(found=True, answer=text, sources=sources)

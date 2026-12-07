"""Хендлер вопросов: лёгкая память диалога, роутер интентов (одна болезнь /
дифдиагноз / сочетание / приветствие), поиск под стратегию и генерация. Плюс
согласие на общие знания, режим «Разбор по симптомам» и статус-индикатор «думает»."""

import asyncio
import logging
import re
import time

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.observability.context import request_context
from app.workflows.ask import ask
from app.workflows.pubmed import SOURCE_EUROPEPMC, search_pubmed
from app.workflows.web_search import search_and_answer
from bot.formatting import split_for_telegram, to_telegram_html
from bot.fragments import citation_buttons
from bot.waiting_phrases import FIRST_PHRASE, rotate_status
from bot.last_answer import remember_last_answer
from bot.handlers.menu import CLINREK_PREMIUM_TEXT, has_clinrek_access, send_main_menu
from bot.handlers.panel import explain_problem, prepare_scope
from constants import SCOPE_BOTH, SCOPE_DOCUMENTS, SOURCE_CLINREK, SOURCE_TEXTBOOK
from db.crud import (
    get_or_create_user,
    save_pending_question,
    take_pending_question,
    can_use_deep,
    get_recent_turns,
    get_voice,
    increment_usage,
    is_limit_exceeded,
    log_query,
    reset_chat,
    user_scope,
)
from db.models import User
from db.session import async_session
from rag.generator import generate_fallback
from bot.voice_reply import VOICE_PREMIUM_TEXT, speak_to

logger = logging.getLogger(__name__)

router = Router()

# Сколько последних обменов держим в лёгкой памяти диалога.
HISTORY_TURNS = 3

ERROR_TEXT = "⚠️ Произошла ошибка, попробуй ещё раз через минуту."
CHOOSE_MODE_TEXT = "Сначала выберите режим — я ищу ответы строго по выбранной базе."
NEW_CHAT_TEXT = "🆕 Начал новую тему — предыдущий разговор забыт."
# Решение владельца 22.11.2026 (Mentor 2.0): кнопка одна — «Общие знания». Внутри неё
# сначала PubMed, затем интернет, и только если ни там, ни там ничего нет — знания модели.
# Фраза «по КР РФ» / «клинические рекомендации» — ответ строго по клинрекомендациям.
GUIDELINE_PHRASE = re.compile(r"(^|\s)(по\s+)?(кр\s*рф|клиническ\w*\s+рекомендац\w*|клинрек)", re.IGNORECASE)

NOT_FOUND_ASK = (
    "В материалах кафедры и учебниках ответа на этот вопрос не нашлось.\n"
    "Могу поискать в PubMed и интернете, а если и там ничего — ответить общими знаниями модели. "
    "Это не официальные источники MedAP: ответ нужно перепроверять."
)
NOT_FOUND_ASK_NO_PUBMED = (
    "В учебниках и научных статьях по этому вопросу ничего не нашлось. Как ответить?\n"
    "Учти: общие знания ИИ и интернет — не официальные источники MedAP, перепроверяйте."
)
NOT_FOUND_FINAL_TEXT = (
    "В материалах кафедры, учебниках и научных статьях ответа на этот вопрос не нашлось. "
    "Я отвечаю только по ним и ничего не домысливаю. Попробуй спросить иначе или конкретнее."
)
# Для клинреков fallback (общие знания/интернет/PubMed) запрещён полностью —
# никаких вариантов не предлагается, в отличие от учебников выше.
CLINREK_NOT_FOUND_TEXT = "Этой информации нет в представленных клинических рекомендациях."
# Режимы с документами: только выбранные источники, общие знания не предлагаются.
DOCUMENT_NOT_FOUND_TEXT = "📄 В твоих документах по этому вопросу ничего нет. Переформулируй вопрос или включи другой документ."
BOTH_NOT_FOUND_TEXT = "📄📚 Ни в твоих документах, ни в учебниках по этому вопросу ничего нет. Переформулируй вопрос."

CONSENT_KEYBOARD = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(text="Общие знания", callback_data="genk:yes"),
            InlineKeyboardButton(text="🌐 Интернет", callback_data="web:yes"),
            InlineKeyboardButton(text="🔬 PubMed", callback_data="pubmed:yes"),
        ],
        [
            InlineKeyboardButton(text="Нет", callback_data="genk:no"),
        ],
    ]
)

# Без PubMed: он уже искал сам (MedAP, этап 3); остаются общие знания и интернет — только по согласию
CONSENT_KEYBOARD_NO_PUBMED = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(text="Общие знания", callback_data="genk:yes"),
            InlineKeyboardButton(text="🌐 Интернет", callback_data="web:yes"),
        ],
        [
            InlineKeyboardButton(text="Нет", callback_data="genk:no"),
        ],
    ]
)

# Одна кнопка (решение владельца 22.11.2026): PubMed, интернет и знания модели проходятся
# по порядку внутри неё, студенту не нужно выбирать источник самому.
GENERAL_KNOWLEDGE_KEYBOARD = InlineKeyboardMarkup(
    inline_keyboard=[
        [InlineKeyboardButton(text="Общие знания", callback_data="genk:yes")],
        [InlineKeyboardButton(text="Нет", callback_data="genk:no")],
    ]
)

async def _remember_pending(user_id: int, question: str) -> None:
    """Вопрос, ожидающий согласия, — в базе, а не в памяти процесса: переживает перезапуск бота."""
    async with async_session() as session:
        await save_pending_question(session, user_id, question)
        await session.commit()


async def _take_pending(user_id: int) -> str | None:
    async with async_session() as session:
        question = await take_pending_question(session, user_id)
        await session.commit()
    return question


class SearchStates(StatesGroup):
    """Прямой вход в веб-поиск/PubMed по команде — не только когда бот сам не
    нашёл ответ (CONSENT_KEYBOARD ниже), но и когда студент сразу хочет искать."""

    waiting_web_query = State()
    waiting_pubmed_query = State()


async def _send_answer(message: Message, answer: str, reply_markup=None) -> None:
    """`reply_markup` (кнопки «📖 источник») крепится к ПОСЛЕДНЕЙ части ответа."""
    # Для «сделай документ из этого ответа» (bot/handlers/docs.py): запоминаем сам текст ответа, до разметки
    remember_last_answer(message.chat.id, answer)
    parts = split_for_telegram(to_telegram_html(answer))
    for index, part in enumerate(parts):
        is_last = index == len(parts) - 1
        await message.answer(part, parse_mode=ParseMode.HTML, reply_markup=reply_markup if is_last else None)


async def _set_status(status: Message | None, text: str) -> None:
    if status is None:
        return
    try:
        await status.edit_text(text)
    except Exception:
        pass


async def _clear_status(status: Message | None) -> None:
    if status is None:
        return
    try:
        await status.delete()
    except Exception:
        pass


async def _run_web_search(message: Message, user_id: int, query: str, *, quiet: bool = False) -> bool:
    """True — ответ по интернету отправлен. `quiet=True` — внутри «Общих знаний»:
    при неудаче статус убирается, и бот идёт к следующей ступени (знаниям модели)."""
    status = await message.answer("🌐 Ищу в интернете…")
    try:
        with request_context(user_id=f"telegram:{user_id}", channel="telegram", workflow="WEB_SEARCH"):
            result = await search_and_answer(query)
    except Exception:
        logger.exception("Ошибка при веб-поиске")
        if quiet:
            await _clear_status(status)
        else:
            await _set_status(status, ERROR_TEXT)
        return False

    if result.error or not (result.answer or "").strip():
        if quiet:
            await _clear_status(status)
        else:
            await _set_status(status, f"⚠️ {result.error or 'ничего не найдено'}")
        return False

    await _clear_status(status)
    # Ссылка каждого источника уже стоит под его описанием (собрано в app/workflows/web_search.py).
    await _send_answer(message, result.answer)
    return True


async def _run_pubmed_search(message: Message, user_id: int, query: str, *, quiet: bool = False) -> bool:
    """True — ответ по статьям отправлен. `quiet=True` (автопоиск): при неудаче статус-сообщение убирается, студент увидит выбор."""
    status = await message.answer("🔬 Ищу в PubMed…")
    try:
        with request_context(user_id=f"telegram:{user_id}", channel="telegram", workflow="PUBMED_SEARCH"):
            result = await search_pubmed(query)
    except Exception:
        logger.exception("Ошибка при поиске в PubMed")
        if quiet:
            await _clear_status(status)
        else:
            await _set_status(status, ERROR_TEXT)
        return False

    if result.error or not (result.answer or "").strip():
        if quiet:
            await _clear_status(status)
        else:
            await _set_status(status, f"⚠️ {result.error or 'ничего не найдено'}")
        return False

    await _clear_status(status)
    # Ссылка каждой статьи уже стоит под её описанием (собрано в app/workflows/pubmed.py).
    answer = result.answer
    if result.source == SOURCE_EUROPEPMC:
        answer = f"{answer}\n\n*Источник данных: Europe PMC — те же статьи PubMed/MEDLINE (PubMed напрямую сейчас недоступен).*"
    await _send_answer(message, answer)
    return True


@router.message(Command("new"))
async def cmd_new(message: Message) -> None:
    async with async_session() as session:
        user = await get_or_create_user(session, message.from_user)
        await reset_chat(session, user.id)
        await session.commit()
    await message.answer(NEW_CHAT_TEXT)


@router.message(Command("websearch"))
async def cmd_websearch(message: Message, state: FSMContext) -> None:
    await state.set_state(SearchStates.waiting_web_query)
    await message.answer("Что найти в интернете?")


@router.message(SearchStates.waiting_web_query, F.text)
async def websearch_run(message: Message, state: FSMContext, db_user: User, usage_ctx: dict) -> None:
    await state.clear()
    await _run_web_search(message, db_user.id, message.text)


@router.message(Command("pubmed"))
async def cmd_pubmed(message: Message, state: FSMContext) -> None:
    await state.set_state(SearchStates.waiting_pubmed_query)
    await message.answer(
        "Что искать в PubMed? Пиши по-русски — я сам переведу запрос на английский и найду исследования."
    )


@router.message(SearchStates.waiting_pubmed_query, F.text)
async def pubmed_run(message: Message, state: FSMContext, db_user: User, usage_ctx: dict) -> None:
    await state.clear()
    await _run_pubmed_search(message, db_user.id, message.text)


SPEAK_BUTTON = InlineKeyboardButton(text="🔊 Озвучить", callback_data="speak:1")


def _with_speak(markup, premium: bool):
    """Подписчикам под последней частью ответа добавляется «🔊 Озвучить» (кнопки источников сохраняются)."""
    if not premium:
        return markup
    rows = [list(r) for r in markup.inline_keyboard] if markup is not None else []
    rows.append([SPEAK_BUTTON])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(F.text & ~F.text.startswith("/"))
async def handle_question(message: Message, db_user: User, usage_ctx: dict) -> None:
    await answer_question(message, db_user, usage_ctx, message.text)


@router.message(F.voice, StateFilter(None))
async def handle_voice_question(message: Message, db_user: User, usage_ctx: dict) -> None:
    """Голосовой вопрос (подписчикам): распознаём Groq, отвечаем текстом и голосом Silero. Остальным — вежливый отказ без траты лимита."""
    from app.voice.bot_audio import transcribe_ogg
    from config import settings

    if not can_use_deep(db_user):
        await message.answer(VOICE_PREMIUM_TEXT)
        usage_ctx["count"] = False
        return
    status = await message.answer("🎤 Слушаю…")
    try:
        buffer = await message.bot.download(message.voice)
        with request_context(user_id=f"telegram:{db_user.id}", channel="telegram", workflow="SPEECH_TO_TEXT"):
            question = await transcribe_ogg(buffer.read(), settings.GROQ_API_KEY)
    except Exception:
        logger.exception("Ошибка распознавания голосового вопроса")
        await _set_status(status, ERROR_TEXT)
        usage_ctx["count"] = False
        return
    await _clear_status(status)
    if not question.strip():
        await message.answer("Не расслышал: повторите вопрос погромче.")
        usage_ctx["count"] = False
        return
    await message.answer(f"🎤 Вы спросили: {question}")
    # Тот же алгоритм, что в «Звонке»: ответ текстом и голосом Silero.
    await answer_question(message, db_user, usage_ctx, question, voice_reply=True)


@router.callback_query(F.data == "speak:1")
async def speak_callback(callback: CallbackQuery) -> None:
    """«🔊 Озвучить» под ответом: берём текст самого сообщения; только подписчикам."""
    async with async_session() as session:
        user = await get_or_create_user(session, callback.from_user)
        premium = can_use_deep(user)
        voice = await get_voice(session, user.id)
    if not premium:
        await callback.answer(VOICE_PREMIUM_TEXT, show_alert=True)
        return
    await callback.answer("Готовлю звук…")
    text = (callback.message.text or callback.message.caption or "").strip()
    await speak_to(callback.message, text, voice)


async def answer_question(message: Message, db_user: User, usage_ctx: dict, question: str, voice_reply: bool = False) -> None:
    # Откуда отвечать (батч 27): учебники / мои документы / мои и учебники вместе.
    mode = user_scope(db_user)
    scope, problem = await prepare_scope(db_user)
    if problem is not None:
        await explain_problem(message, db_user, problem)
        usage_ctx["count"] = False
        return

    # «По КР РФ …» — просьба ответить по клиническим рекомендациям, даже если в панели
    # выбран учебник (ТЗ 22.11.2026: одна фраза и кнопка на сайте). Доступ проверяется
    # ниже тем же правилом, что для режима клинреков.
    guideline_asked = bool(GUIDELINE_PHRASE.search(question))

    # Режим не выбран — просим выбрать и не тратим лимит на это сообщение.
    if mode != SCOPE_DOCUMENTS and db_user.current_source_type is None and not guideline_asked:
        await message.answer(CHOOSE_MODE_TEXT)
        await send_main_menu(message)
        usage_ctx["count"] = False
        return

    source_type = SOURCE_CLINREK if guideline_asked else (db_user.current_source_type or SOURCE_TEXTBOOK)
    subject = db_user.current_subject if (mode != SCOPE_DOCUMENTS and not guideline_asked) else None

    # Клинреки — только премиум/админ (режим мог быть выбран до отзыва премиума).
    if source_type == SOURCE_CLINREK and not has_clinrek_access(db_user):
        await message.answer(CLINREK_PREMIUM_TEXT)
        await send_main_menu(message)
        usage_ctx["count"] = False
        return

    async def budget_ok() -> bool:
        # Много вопросов порциями: перед каждой следующей порцией проверяем месячный лимит.
        async with async_session() as session:
            user = await get_or_create_user(session, message.from_user)
            return not await is_limit_exceeded(session, user)

    status = await message.answer(FIRST_PHRASE)

    try:
        start_time = time.monotonic()

        # Лёгкая память: последние обмены текущего чата.
        async with async_session() as session:
            turns = await get_recent_turns(
                session, db_user.id, db_user.chat_started_at, HISTORY_TURNS
            )

        # Пока идёт генерация — бесплатные «думаю»-фразы в статус-сообщении (без LLM).
        rotator = asyncio.create_task(rotate_status(lambda text: _set_status(status, text), user_key=db_user.id))
        # Весь конвейер (роутинг интента, переписывание запроса, поиск, генерация)
        # живёт в общем workflow — том же, что обслуживает образовательный сайт
        # через /v1. Здесь остаётся только телеграмный UI.
        try:
            with request_context(user_id=f"telegram:{db_user.id}", channel="telegram"):
                result = await ask(
                    question,
                    source_type=source_type,
                    subject=subject,
                    turns=turns,
                    symptom_mode=db_user.clinrek_symptom_mode,
                    scope=scope,
                    budget_ok=budget_ok,
                    # Глубину Ментор выбирает сам (решение владельца 22.11.2026): переключателя
                    # нет ни в панели, ни в чате, поэтому и `tier` не передаём.
                )
        finally:
            rotator.cancel()

        # Приветствие / small talk — дружелюбный ответ, лимит не тратим.
        if result.intent == "CHITCHAT":
            await _clear_status(status)
            await _send_answer(message, result.answer)
            usage_ctx["count"] = False
            return

        # В материалах ничего релевантного.
        if result.answer is None:
            await _clear_status(status)
            # Клинреки: fallback (общие знания/интернет/PubMed) запрещён полностью —
            # не просто под кнопкой согласия, а вообще не предлагается (§ клинического
            # промпта). Учебники — как раньше, три варианта на выбор.
            if mode == SCOPE_DOCUMENTS:
                await message.answer(DOCUMENT_NOT_FOUND_TEXT)
            elif mode == SCOPE_BOTH:
                await message.answer(BOTH_NOT_FOUND_TEXT)
            elif source_type == SOURCE_CLINREK:
                await message.answer(CLINREK_NOT_FOUND_TEXT)
            else:
                # PubMed сам больше не запускается (решение владельца 22.11.2026): студент нажимает
                # «Общие знания», и бот проходит PubMed → интернет → знания модели по порядку.
                await _remember_pending(db_user.id, question)
                await message.answer(NOT_FOUND_ASK, reply_markup=GENERAL_KNOWLEDGE_KEYBOARD)
            usage_ctx["count"] = False
            return

        answer = result.answer
        response_time_ms = int((time.monotonic() - start_time) * 1000)
    except Exception:
        logger.exception("Ошибка при обработке вопроса")
        await _set_status(status, ERROR_TEXT)
        usage_ctx["count"] = False
        return

    await _clear_status(status)
    # Кнопки «📖 источник · стр.» по реально процитированным источникам (проверенные id из базы)
    await _send_answer(message, answer, citation_buttons(result.citations))
    if voice_reply:
        async with async_session() as session:
            voice = await get_voice(session, db_user.id)
        await speak_to(message, answer, voice)
    async with async_session() as session:
        await log_query(
            session, db_user.id, question, answer, result.subject_used, response_time_ms
        )
        await session.commit()


@router.callback_query(F.data == "genk:yes")
async def consent_general_yes(callback: CallbackQuery) -> None:
    await callback.answer()
    question = await _take_pending(callback.from_user.id)
    try:
        await callback.message.edit_reply_markup()
    except Exception:
        pass

    if not question:
        await callback.message.answer("Запрос устарел — задайте вопрос заново.")
        return

    # Порядок ступеней (решение владельца 22.11.2026): сначала источники, знания модели — последними.
    if await _run_pubmed_search(callback.message, callback.from_user.id, question, quiet=True):
        async with async_session() as session:
            user = await get_or_create_user(session, callback.from_user)
            await increment_usage(session, user.id)
            await session.commit()
        return

    if await _run_web_search(callback.message, callback.from_user.id, question, quiet=True):
        async with async_session() as session:
            user = await get_or_create_user(session, callback.from_user)
            await increment_usage(session, user.id)
            await session.commit()
        return

    status = await callback.message.answer("🧠 Ни в PubMed, ни в интернете не нашлось — отвечаю общими знаниями…")
    try:
        with request_context(user_id=f"telegram:{callback.from_user.id}", channel="telegram"):
            answer = await generate_fallback(question)
    except Exception:
        logger.exception("Ошибка при ответе из общих знаний")
        await _set_status(status, ERROR_TEXT)
        return

    await _clear_status(status)
    await _send_answer(callback.message, answer)

    async with async_session() as session:
        user = await get_or_create_user(session, callback.from_user)
        await increment_usage(session, user.id)
        await session.commit()


@router.callback_query(F.data == "web:yes")
async def consent_web_search(callback: CallbackQuery) -> None:
    await callback.answer()
    question = await _take_pending(callback.from_user.id)
    try:
        await callback.message.edit_reply_markup()
    except Exception:
        pass

    if not question:
        await callback.message.answer("Запрос устарел — задайте вопрос заново.")
        return

    await _run_web_search(callback.message, callback.from_user.id, question)

    async with async_session() as session:
        user = await get_or_create_user(session, callback.from_user)
        await increment_usage(session, user.id)
        await session.commit()


@router.callback_query(F.data == "pubmed:yes")
async def consent_pubmed_search(callback: CallbackQuery) -> None:
    await callback.answer()
    question = await _take_pending(callback.from_user.id)
    try:
        await callback.message.edit_reply_markup()
    except Exception:
        pass

    if not question:
        await callback.message.answer("Запрос устарел — задайте вопрос заново.")
        return

    await _run_pubmed_search(callback.message, callback.from_user.id, question)

    async with async_session() as session:
        user = await get_or_create_user(session, callback.from_user)
        await increment_usage(session, user.id)
        await session.commit()


@router.callback_query(F.data == "genk:no")
async def consent_general_no(callback: CallbackQuery) -> None:
    await callback.answer()
    await _take_pending(callback.from_user.id)
    try:
        await callback.message.edit_reply_markup()
    except Exception:
        pass
    await callback.message.answer(
        "Хорошо — отвечаю только по загруженным материалам. Задайте другой вопрос."
    )


VOICE_LABELS = {"nova": "Нова (женский, мягкий)", "shimmer": "Шиммер (женский, ровный)", "alloy": "Эллой (нейтральный)", "echo": "Эхо (мужской, спокойный)", "onyx": "Оникс (мужской, низкий)", "fable": "Фейбл (выразительный)"}


@router.message(Command("voice"))
async def cmd_voice(message: Message, db_user: User, usage_ctx: dict) -> None:
    """Выбор голоса озвучки (подписчикам)."""
    usage_ctx["count"] = False
    if not can_use_deep(db_user):
        await message.answer(VOICE_PREMIUM_TEXT)
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, callback_data=f"voice:{key}")] for key, label in VOICE_LABELS.items()])
    await message.answer("Какой голос озвучивать ответы?", reply_markup=keyboard)


@router.callback_query(F.data.startswith("voice:"))
async def voice_chosen(callback: CallbackQuery) -> None:
    from db.crud import set_voice

    key = (callback.data or "").split(":", 1)[1]
    if key not in VOICE_LABELS:
        await callback.answer("Такого голоса нет", show_alert=True)
        return
    async with async_session() as session:
        user = await get_or_create_user(session, callback.from_user)
        if not can_use_deep(user):
            await callback.answer(VOICE_PREMIUM_TEXT, show_alert=True)
            return
        await set_voice(session, user.id, key)
        await session.commit()
    await callback.answer("Голос выбран")
    await callback.message.answer(f"Голос: {VOICE_LABELS[key]}. Нажмите «🔊 Озвучить» под ответом или задайте вопрос голосом.")

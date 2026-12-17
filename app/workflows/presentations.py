"""Посредник моделей для презентаций сайта (этап 3 презентаций, 16.10.2026).

Сайт сам собирает промпты, источники и разбирает ответ; боту достаётся только вызов модели: модели Sonnet и Luna
доступны лишь с этого сервера (за границей). Это не «умный роутер»: сайт называет модель явно, список закрыт,
всё остальное отклоняется. Потолок вывода и размера запроса защищает от случайных и вредных трат: токен сервиса
есть только у сайта, но ошибка в сайте не должна разорить счёт.

Расход пишется как у остальных задач (AIUsageEvent, §59 ТЗ) и возвращается сайту, который ведёт свой журнал шагов.
"""

import asyncio
import dataclasses
import logging
import time
from dataclasses import dataclass
from typing import Literal

import httpx

from app.llm import provider as llm
from app.llm.registry import ModelProfile, profile
from app.llm.task_map import OPENAI
from app.llm.usage import record_usage
from config import settings

logger = logging.getLogger(__name__)

ModelKey = Literal["sonnet", "luna"]

SONNET_MODEL = "claude-sonnet-5-5"
LUNA_MODEL = "gpt-6-luna"

# Шаги конвейера сайта: незнакомый шаг отклоняется (опечатка в сайте не должна молча уходить в модель).
STEPS = frozenset(
    {
        "outline", "write", "rewrite", "parse", "command", "notes", "verify", "look", "place", "photoplan", "photojudge",
        # MedAP, этап 1: роли конвейера знаний (docs/medap/plan, таблица ролей) идут через тот же посредник:
        # сайт стоит в России и до модели не дотягивается, бот — да. Потолки и учёт расхода общие.
        "role_structure", "role_passport", "role_extractor", "role_writer", "role_checker", "role_fixer", "role_completeness",
        # MedAP, этап 5: голосовой «Звонок» (мини-приложение на сайте): короткие реплики быстрой моделью
        "call_lead", "call_answer", "call_check", "call_fix", "call_full", "call_exam",
        # Content Studio: раскладка вставленного текста и привязка фото к теме.
        # Сайт уже шлёт эти шаги (paste-llm.ts, media-ai.ts), без них бот отвечал
        # «Неизвестный шаг» и Luna не вызывалась вовсе.
        "paste", "media-look",
        # Карточки Ментора: сайт отдаёт готовый материал, Luna делает из него
        # вопросы и ответы строго по тексту.
        "mentor-cards",
        # Content Studio: генерации по конспекту. Сайт шлёт эти шаги через
        # того же посредника, чтобы все учебные материалы писала Luna.
        "lesson-plan", "lesson-write", "test-questions", "recall-items",
        "scheme", "clinical-case", "content-edit",
        # Поиск по конспектам: синонимы перед честным «в материалах нет».
        "search-rewrite",
        # Все прочие текстовые вызовы сайта через единый шлюз Luna
        # (ответы Ментора, память, подготовка, оценка).
        "metered",
    }
)

# Снимки человека (шаг «look»), найденные/нарисованные картинки на строгом отборе (шаг «photojudge») и
# привязка фото к теме в медиатеке («media-look»): картинки уходят модели только на этих шагах;
# потолки защищают счёт и память.
IMAGE_STEPS = frozenset({"look", "photojudge", "media-look"})
MAX_IMAGES = 12
MAX_IMAGE_B64_CHARS = 600_000  # ~450 КБ файла
IMAGE_MIMES = frozenset({"image/jpeg", "image/png", "image/webp"})

# Потолки: вывод одного вызова и размер запроса (знаков). Пачка из 5 слайдов «подробно» укладывается с запасом.
MAX_OUTPUT_TOKENS = 16_000
MAX_REQUEST_CHARS = 150_000

ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_TIMEOUT_S = 170.0
ANTHROPIC_RETRY_STATUSES = frozenset({429, 500, 502, 503, 529})

# Цены Sonnet 5.5, $ за миллион токенов (кэш-чтение — десятая часть входа).
SONNET_PROFILE = ModelProfile(
    provider="anthropic",
    model_id=SONNET_MODEL,
    base_url=None,
    supports_vision=True,
    supports_structured_output=False,
    supports_tools=True,
    context_window=200_000,
    pricing_version="2026-10",
    input_price_usd=2.0,
    cached_input_price_usd=0.2,
    output_price_usd=10.0,
    enabled=True,
)


class RelayError(RuntimeError):
    """Ошибка посредника: текст предназначен владельцу, ключей и адресов в нём нет."""


@dataclass
class RelayResult:
    text: str
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    model: str
    truncated: bool = False


def check_request(system: str, user: str, max_tokens: int, step: str, images: list[dict] | None = None) -> None:
    """Проверка потолков до любого платного вызова."""
    if images:
        if step not in IMAGE_STEPS:
            raise RelayError(f"Шаг «{step}» не принимает картинки")
        if len(images) > MAX_IMAGES:
            raise RelayError(f"Картинок не больше {MAX_IMAGES}")
        for img in images:
            if img.get("mime") not in IMAGE_MIMES:
                raise RelayError("Картинка должна быть JPEG, PNG или WebP")
            if not img.get("data") or len(img["data"]) > MAX_IMAGE_B64_CHARS:
                raise RelayError("Картинка пустая или слишком большая")
    if step not in STEPS:
        raise RelayError(f"Неизвестный шаг «{step}»")
    if max_tokens < 1 or max_tokens > MAX_OUTPUT_TOKENS:
        raise RelayError(f"Лимит вывода должен быть от 1 до {MAX_OUTPUT_TOKENS} токенов")
    if len(system) + len(user) > MAX_REQUEST_CHARS:
        raise RelayError(f"Запрос длиннее {MAX_REQUEST_CHARS} знаков")
    if not user.strip():
        raise RelayError("Пустой запрос")


def anthropic_body(system: str, user: str, max_tokens: int, json_mode: bool, images: list[dict] | None = None) -> dict:
    """Тело запроса Sonnet. «Мысли» модели входят в выходные токены, поэтому усилие низкое: иначе дороже реального пути."""
    sys_text = f"{system}\n\nОтвет — ровно один JSON-объект, без пояснений и без markdown." if json_mode else system
    return {
        "model": SONNET_MODEL,
        "max_tokens": max_tokens,
        "system": sys_text,
        "messages": [{"role": "user", "content": [*[{"type": "image", "source": {"type": "base64", "media_type": i["mime"], "data": i["data"]}} for i in images or []], {"type": "text", "text": user}]}],
        "output_config": {"effort": "low"},
    }


def parse_anthropic(data: dict) -> RelayResult:
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    usage = data.get("usage") or {}
    cached = int(usage.get("cache_read_input_tokens") or 0)
    created = int(usage.get("cache_creation_input_tokens") or 0)
    return RelayResult(
        text=text,
        input_tokens=int(usage.get("input_tokens") or 0) + cached + created,
        cached_input_tokens=cached,
        output_tokens=int(usage.get("output_tokens") or 0),
        model=str(data.get("model") or SONNET_MODEL),
        truncated=data.get("stop_reason") == "max_tokens",
    )


async def _sonnet(system: str, user: str, max_tokens: int, json_mode: bool, images: list[dict] | None = None) -> RelayResult:
    if not settings.ANTHROPIC_API_KEY:
        raise RelayError("Sonnet не подключён: в переменных бота нет ANTHROPIC_API_KEY")
    base = (settings.ANTHROPIC_BASE_URL or "https://api.anthropic.com").rstrip("/")
    headers = {"content-type": "application/json", "x-api-key": settings.ANTHROPIC_API_KEY, "anthropic-version": ANTHROPIC_VERSION}
    body = anthropic_body(system, user, max_tokens, json_mode, images)
    async with httpx.AsyncClient(timeout=ANTHROPIC_TIMEOUT_S) as client:
        for attempt in (1, 2):
            try:
                response = await client.post(f"{base}/v1/messages", headers=headers, json=body)
            except httpx.HTTPError as exc:
                if attempt == 1:
                    await asyncio.sleep(1.0)
                    continue
                raise RelayError(f"Anthropic не ответил: {type(exc).__name__}") from exc
            if response.status_code in ANTHROPIC_RETRY_STATUSES and attempt == 1:
                await asyncio.sleep(1.0)
                continue
            if response.status_code != 200:
                # Тело ответа может содержать подробности поставщика; наружу — только код и тип ошибки.
                kind = ""
                try:
                    kind = str((response.json().get("error") or {}).get("type") or "")
                except ValueError:
                    pass
                raise RelayError(f"Anthropic ответил ошибкой {response.status_code}{f' ({kind})' if kind else ''}")
            return parse_anthropic(response.json())
    raise RelayError("Anthropic не ответил")  # недостижимо, для типизации


async def _luna(
    system: str,
    user: str,
    max_tokens: int,
    json_mode: bool,
    images: list[dict] | None = None,
    *,
    reasoning: bool = True,
) -> RelayResult:
    if not settings.OPENAI_API_KEY:
        raise RelayError("Luna не подключена: в переменных бота нет OPENAI_API_KEY")
    content: object = user
    if images:
        content = [{"type": "text", "text": user}, *[{"type": "image_url", "image_url": {"url": f"data:{i['mime']};base64,{i['data']}"}} for i in images]]
    messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
    request = llm._build_request(OPENAI, LUNA_MODEL, messages, 0.2, max_tokens, json_mode, reasoning=reasoning)  # noqa: SLF001
    try:
        response = await llm._call_with_compat(OPENAI, llm._client(OPENAI), request, reasoning=reasoning)  # noqa: SLF001
    except llm.openai.APIError as exc:
        raise RelayError(f"OpenAI: {llm.classify_error(exc, OPENAI, request['model'])}") from exc
    choice = response.choices[0]
    text = choice.message.content or ""
    # Рассуждающая модель может потратить весь лимит на размышления и вернуть
    # пустой текст. Один повтор с увеличенным потолком спасает план и слайды,
    # вместо того чтобы отдавать человеку «модель вернула пустой ответ».
    if not text.strip() and max_tokens < MAX_OUTPUT_TOKENS:
        bigger = min(MAX_OUTPUT_TOKENS, max(max_tokens * 2, max_tokens + 2000))
        retry_request = llm._build_request(OPENAI, LUNA_MODEL, messages, 0.2, bigger, json_mode, reasoning=reasoning)  # noqa: SLF001
        try:
            response = await llm._call_with_compat(OPENAI, llm._client(OPENAI), retry_request, reasoning=reasoning)  # noqa: SLF001
            choice = response.choices[0]
            text = choice.message.content or ""
            request = retry_request
        except llm.openai.APIError as exc:
            raise RelayError(f"OpenAI: {llm.classify_error(exc, OPENAI, request['model'])}") from exc
    input_tokens, cached, output_tokens = llm._usage_tokens(response)  # noqa: SLF001
    return RelayResult(
        text=text,
        input_tokens=input_tokens,
        cached_input_tokens=cached,
        output_tokens=output_tokens,
        model=request["model"],
        truncated=getattr(choice, "finish_reason", None) == "length",
    )


async def _luna_stream(
    system: str,
    user: str,
    max_tokens: int,
    json_mode: bool,
    images: list[dict] | None = None,
    *,
    reasoning: bool = True,
):
    """Поток Luna: те же сообщения и потолки, но текст отдаётся по кускам.

    Через `_call_with_compat`: модель, не принявшая параметр или потоковый
    режим, не роняет звонок молча в обычный полный ответ.
    """
    if not settings.OPENAI_API_KEY:
        raise RelayError("Luna не подключена: в переменных бота нет OPENAI_API_KEY")
    content: object = user
    if images:
        content = [{"type": "text", "text": user}, *[{"type": "image_url", "image_url": {"url": f"data:{i['mime']};base64,{i['data']}"}} for i in images]]
    messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
    request = llm._build_request(OPENAI, LUNA_MODEL, messages, 0.2, max_tokens, json_mode, reasoning=reasoning)  # noqa: SLF001
    client = llm._client(OPENAI)  # noqa: SLF001
    try:
        stream = await llm._call_with_compat(OPENAI, client, request, stream=True, reasoning=reasoning)  # noqa: SLF001
        async for chunk in stream:
            choice = chunk.choices[0] if getattr(chunk, "choices", None) else None
            delta = getattr(getattr(choice, "delta", None), "content", None) if choice is not None else None
            if delta:
                yield delta
    except llm.openai.APIError as exc:
        raise RelayError(f"OpenAI: {llm.classify_error(exc, OPENAI, request['model'])}") from exc


async def stream(
    model: ModelKey, step: str, system: str, user: str, max_tokens: int, json_mode: bool
):
    """Потоковый вызов для живого звонка: сайт получает текст по мере генерации.

    Расход пишется в конце: точный usage у потоковых ответов приходит не у всех
    провайдеров, поэтому оцениваем выход по символам (4 символа ≈ 1 токен).
    """
    check_request(system, user, max_tokens, step)
    started = time.monotonic()
    prof = SONNET_PROFILE if model == "sonnet" else dataclasses.replace(profile(OPENAI), model_id=LUNA_MODEL)
    # Голосовые шаги («call_*»): без долгих рассуждений — первый текст должен
    # уйти в TTS как можно раньше, а не после скрытых «мыслей» модели.
    reasoning = not step.startswith("call_")
    chars = 0
    try:
        if model == "sonnet":
            result = await _sonnet(system, user, max_tokens, json_mode)
            chars = len(result.text)
            if result.text:
                yield result.text
        else:
            async for delta in _luna_stream(system, user, max_tokens, json_mode, reasoning=reasoning):
                if not chars:
                    logger.info("Luna stream: первый текст за %d мс (шаг %s)", (time.monotonic() - started) * 1000, step)
                chars += len(delta)
                yield delta
    except RelayError as exc:
        # Ошибку фиксируем сразу: в finally нельзя await при закрытии генератора.
        await record_usage(
            task="PRESENTATION_COMPLETE",
            profile=prof,
            input_tokens=0,
            cached_input_tokens=0,
            output_tokens=max(1, chars // 4) if chars else 0,
            latency_ms=int((time.monotonic() - started) * 1000),
            error=str(exc)[:300],
        )
        raise
    await record_usage(
        task="PRESENTATION_COMPLETE",
        profile=prof,
        input_tokens=0,
        cached_input_tokens=0,
        output_tokens=max(1, chars // 4) if chars else 0,
        latency_ms=int((time.monotonic() - started) * 1000),
    )


async def complete(
    model: ModelKey, step: str, system: str, user: str, max_tokens: int, json_mode: bool, images: list[dict] | None = None
) -> RelayResult:
    """Один вызов модели по просьбе сайта; расход записывается в любом исходе."""
    check_request(system, user, max_tokens, step, images)
    started = time.monotonic()
    prof = SONNET_PROFILE if model == "sonnet" else dataclasses.replace(profile(OPENAI), model_id=LUNA_MODEL)
    reasoning = not step.startswith("call_")
    try:
        if model == "sonnet":
            result = await _sonnet(system, user, max_tokens, json_mode, images)
        else:
            result = await _luna(system, user, max_tokens, json_mode, images, reasoning=reasoning)
    except RelayError as exc:
        await record_usage(
            task="PRESENTATION_COMPLETE", profile=prof, input_tokens=0, cached_input_tokens=0, output_tokens=0,
            latency_ms=int((time.monotonic() - started) * 1000), error=str(exc)[:300],
        )
        raise
    prof = dataclasses.replace(prof, model_id=result.model)
    await record_usage(
        task="PRESENTATION_COMPLETE", profile=prof, input_tokens=result.input_tokens,
        cached_input_tokens=result.cached_input_tokens, output_tokens=result.output_tokens,
        latency_ms=int((time.monotonic() - started) * 1000),
    )
    if result.truncated:
        logger.warning("Презентации: шаг %s (%s) упёрся в лимит вывода %s", step, model, max_tokens)
    return result

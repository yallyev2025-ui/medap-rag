"""Остаток кредита Deepgram для `/ready`.

Жёсткого дневного лимита нет (решение владельца 14.12.2026): при исчерпании
Deepgram сам вернёт 402, и человек увидит понятное сообщение. Но видеть остаток
нужно заранее — поэтому раз в час читаем баланс проекта. Ключ и суммы не
пишутся в логи: только «баланс обновлён» и число.

Автопополнение в кабинете Deepgram должно быть выключено — это настройка
аккаунта, код её не трогает.
"""

from __future__ import annotations

import logging

from app.voice import config as vc
from app.voice.usage import USAGE

logger = logging.getLogger(__name__)


async def refresh_balance() -> float | None:
    """Прочитать баланс проекта. Ошибка не критична: звонок продолжает работать."""
    from config import settings

    key = settings.DEEPGRAM_API_KEY or ""
    project = settings.DEEPGRAM_PROJECT_ID or ""
    if not key or not project:
        return None
    try:
        import httpx

        url = f"{(settings.DEEPGRAM_REST_URL or vc.DEEPGRAM_REST_URL).rstrip('/')}/v1/projects/{project}/balances"
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(url, headers={"Authorization": f"Token {key}"})
        if response.status_code >= 400:
            USAGE.error(f"balance_{response.status_code}")
            logger.warning("Deepgram: баланс не прочитан (HTTP %s)", response.status_code)
            return None
        body = response.json()
        usd = 0.0
        for item in body.get("balances") or []:
            if str(item.get("units") or "USD").upper() == "USD":
                usd += float(item.get("amount") or 0.0)
        USAGE.balance(usd)
        logger.info("Deepgram: остаток кредита обновлён")
        return usd
    except Exception as exc:
        USAGE.error("balance_network")
        logger.warning("Deepgram: баланс не прочитан: %s", exc)
        return None

"""Временное хранилище одного аудиофрагмента для Fal.

Зачем: Fal принимает ссылку на файл. Если загрузка в его хранилище недоступна
(сеть, блокировка, смена API), мы отдаём файл со своего домена по короткой
случайной ссылке. Живёт 5 минут, потом удаляется; перечислить чужие записи
нельзя — ключ случайный и нигде не публикуется, кроме самого запроса к Fal.
"""

from __future__ import annotations

import secrets
import threading
import time

TTL_SECONDS = 300
_MAX_ITEMS = 64

_lock = threading.Lock()
_items: dict[str, tuple[bytes, float]] = {}


def _cleanup(now: float) -> None:
    for key, (_, expires) in list(_items.items()):
        if expires <= now:
            _items.pop(key, None)


def put(data: bytes, ttl: float = TTL_SECONDS, now: float | None = None) -> str:
    """Положить фрагмент, вернуть ключ. Старые записи вытесняются."""
    moment = time.monotonic() if now is None else now
    key = secrets.token_urlsafe(24)
    with _lock:
        _cleanup(moment)
        while len(_items) >= _MAX_ITEMS:
            _items.pop(next(iter(_items)))
        _items[key] = (data, moment + ttl)
    return key


def get(key: str, now: float | None = None) -> bytes | None:
    moment = time.monotonic() if now is None else now
    with _lock:
        item = _items.get(key)
        if item is None:
            return None
        data, expires = item
        if expires <= moment:
            _items.pop(key, None)
            return None
        return data

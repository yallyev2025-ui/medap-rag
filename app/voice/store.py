"""Память голосовой сессии между переподключениями (этап 1).

Соединение на телефоне рвётся (свернули Telegram, метро, Wi-Fi → LTE). Без этого
хранилища после обрыва разговор начинался бы с нуля: история и экзаменационная
сессия терялись. Здесь — маленький LRU с TTL: только последние ходы, без БД и без
роста памяти. Ключ — хэш токена, а не сам токен: утечка дампа не даёт войти.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field


@dataclass
class Snapshot:
    history: list[dict[str, str]] = field(default_factory=list)
    exam: str | None = None
    question: str | None = None
    exam_session: str | None = None
    exam_state: dict[str, object] = field(default_factory=lambda: {"answers": [], "followups": 0})
    turn_id: int = 0
    updated: float = field(default_factory=time.time)


class SessionStore:
    def __init__(self, max_items: int = 200, ttl_seconds: int = 30 * 60) -> None:
        self.max_items = max(1, max_items)
        self.ttl = ttl_seconds
        self._items: OrderedDict[str, Snapshot] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def key_for(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()[:24]

    def get(self, key: str) -> Snapshot | None:
        now = time.time()
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return None
            if now - item.updated > self.ttl:
                self._items.pop(key, None)
                return None
            self._items.move_to_end(key)
            return item

    def put(self, key: str, snapshot: Snapshot) -> None:
        snapshot.updated = time.time()
        with self._lock:
            self._items[key] = snapshot
            self._items.move_to_end(key)
            while len(self._items) > self.max_items:
                self._items.popitem(last=False)

    def drop(self, key: str) -> None:
        with self._lock:
            self._items.pop(key, None)

    def size(self) -> int:
        return len(self._items)

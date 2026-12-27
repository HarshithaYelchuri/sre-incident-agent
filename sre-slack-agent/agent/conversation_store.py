import copy
import time
from collections import OrderedDict
from threading import RLock
from typing import Any


class ConversationStore:
    def __init__(self, ttl_seconds: int = 3600, max_conversations: int = 1000):
        self._ttl_seconds = ttl_seconds
        self._max_conversations = max_conversations
        self._items: OrderedDict[str, tuple[float, list[dict[str, Any]]]] = (
            OrderedDict()
        )
        self._lock = RLock()

    def get(self, session_id: str) -> list[dict[str, Any]] | None:
        with self._lock:
            item = self._items.get(session_id)
            if item is None:
                return None
            expires_at, messages = item
            if expires_at <= time.monotonic():
                del self._items[session_id]
                return None
            self._items.move_to_end(session_id)
            self._items[session_id] = (
                time.monotonic() + self._ttl_seconds,
                messages,
            )
            return copy.deepcopy(messages)

    def set(self, session_id: str, messages: list[dict[str, Any]]) -> None:
        with self._lock:
            self._items.pop(session_id, None)
            self._items[session_id] = (
                time.monotonic() + self._ttl_seconds,
                copy.deepcopy(messages),
            )
            while len(self._items) > self._max_conversations:
                self._items.popitem(last=False)

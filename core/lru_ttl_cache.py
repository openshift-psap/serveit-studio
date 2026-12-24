"""Shared bounded TTL/LRU cache used by the instance API + realtime layer."""

import hashlib
import threading
import time
from collections import OrderedDict
from typing import Optional


def token_fingerprint(token: Optional[str]) -> str:
    return hashlib.sha256((token or '').encode()).hexdigest()[:16]


class TtlCache:
    def __init__(self, cap: int, ttl_s: int):
        self.cap = cap
        self.ttl_s = ttl_s
        self._data = OrderedDict()
        self._lock = threading.Lock()

    def clear(self):
        with self._lock:
            self._data.clear()

    def get(self, key):
        with self._lock:
            entry = self._data.get(key)
            if not entry:
                return None
            ttl = entry.get('ttl', self.ttl_s)
            now = time.time()
            if now - entry['ts'] >= ttl:
                self._data.pop(key, None)
                return None
            # LRU touch: move to the end
            self._data.move_to_end(key)
            return entry['value']

    def put(self, key, value, ttl=None):
        with self._lock:
            if len(self._data) >= self.cap and key not in self._data:
                self._data.pop(next(iter(self._data)), None)
            self._data[key] = {'value': value, 'ts': time.time(), 'ttl': ttl if ttl is not None else self.ttl_s}
            self._data.move_to_end(key)

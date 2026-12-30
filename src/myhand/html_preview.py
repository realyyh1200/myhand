"""Sandboxed HTML/SVG preview URLs for local files; never served under the UI origin's trust."""

from __future__ import annotations

import secrets
import threading
import time
from pathlib import Path

from .attachments import HTML_FILES

TTL_S = 3600 * 6


class HtmlPreviews:
    def __init__(self, ttl_s: float = TTL_S) -> None:
        self.ttl_s = ttl_s
        self._items: dict[str, tuple[Path, float]] = {}
        self._lock = threading.Lock()

    def url(self, path: Path) -> str:
        token = secrets.token_urlsafe(12)
        with self._lock:
            now = time.time()
            self._items = {k: v for k, v in self._items.items() if v[1] > now}
            self._items[token] = (path.resolve(), now + self.ttl_s)
        return f"/api/preview/{token}"

    def get(self, token: str) -> Path | None:
        with self._lock:
            item = self._items.get(token)
            if item is None or item[1] <= time.time():
                self._items.pop(token, None)
                return None
            path = item[0]
        if path.suffix.lower() not in HTML_FILES or not path.is_file():
            return None
        return path

    def close(self) -> None:
        with self._lock:
            self._items.clear()

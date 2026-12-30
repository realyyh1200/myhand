"""Human-side UI state in SQLite, independent of the HTTP port and model context."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

from .settings import home_dir

KEYS = {"folded", "next", "theme", "sidebar", "drawer", "codeWrap", "wide", "noside"}
MAX_ITEM = 48 * 1024 * 1024
MAX_TOTAL = 96 * 1024 * 1024
_LOCK = threading.RLock()


def db_path() -> Path:
    return home_dir() / "workbench.sqlite3"


def _connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.execute("CREATE TABLE IF NOT EXISTS ui (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS revisions (key TEXT PRIMARY KEY, client TEXT NOT NULL, seq INTEGER NOT NULL)")
    conn.commit()
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return conn


@contextlib.contextmanager
def _db():
    with _LOCK:
        conn = _connect()
        try:
            yield conn
        finally:
            conn.close()


def read() -> dict[str, Any]:
    try:
        with _db() as conn:
            rows = conn.execute("SELECT key, value FROM ui").fetchall()
    except (sqlite3.Error, OSError):
        return {}
    out: dict[str, Any] = {}
    for key, raw in rows:
        try:
            out[key] = json.loads(raw)
        except ValueError:
            continue
    return out


def patch(changes: dict[str, Any], client: str = "", seq: int = 0) -> dict[str, Any]:
    """Merge nested dict values; reject stale client/seq writes."""
    if not isinstance(changes, dict) or len(changes) > 200:
        raise ValueError("changes must be an object of at most 200 keys")
    for key, value in changes.items():
        if not (key in KEYS or key.startswith("freehand.") or key.startswith("myhand.")):
            raise ValueError(f"unsupported UI state key: {key}")
        if len(json.dumps(value, ensure_ascii=False)) > MAX_ITEM:
            raise ValueError(f"UI state value too large: {key}")
    with _db() as conn:
        current = read()
        total = sum(len(json.dumps(v, ensure_ascii=False)) for v in current.values())
        rev = conn.execute("SELECT client, seq FROM revisions WHERE key='ui'").fetchone()
        if rev and client and rev[0] == client and seq < int(rev[1] or 0):
            return current
        for key, value in changes.items():
            old = current.get(key)
            if isinstance(old, dict) and isinstance(value, dict):
                merged = dict(old)
                for sub, item in value.items():
                    if item is None:
                        merged.pop(sub, None)
                    else:
                        merged[sub] = item
                value = merged
            if value is None:
                conn.execute("DELETE FROM ui WHERE key=?", (key,))
                current.pop(key, None)
            else:
                raw = json.dumps(value, ensure_ascii=False)
                total += len(raw) - len(json.dumps(old, ensure_ascii=False)) if old is not None else len(raw)
                if total > MAX_TOTAL:
                    raise ValueError("UI state quota exceeded")
                conn.execute("INSERT OR REPLACE INTO ui (key, value) VALUES (?, ?)", (key, raw))
                current[key] = value
        if client:
            conn.execute("INSERT OR REPLACE INTO revisions (key, client, seq) VALUES ('ui', ?, ?)",
                         (client, max(0, int(seq))))
        conn.commit()
    return current

"""User-level settings: always under ~/.myhand (or MYHAND_HOME), never inside a project."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from .runtime.safepath import write_bytes


class SettingsError(ValueError):
    """The user's settings file is damaged and must not be silently replaced."""


_LOCK = threading.RLock()


def home_dir() -> Path:
    return Path(os.environ.get("MYHAND_HOME") or (Path.home() / ".myhand"))


def settings_path() -> Path:
    return home_dir() / "config.json"


def read_settings() -> dict[str, Any]:
    """Return the user's settings, or {} when absent; raise SettingsError when invalid."""
    path = settings_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise SettingsError(f"{path} cannot be read ({exc})") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SettingsError(f"{path} is not valid JSON (line {exc.lineno}: {exc.msg})") from None
    if not isinstance(data, dict):
        raise SettingsError(f"{path} must hold a JSON object")
    return data


def load_settings() -> dict[str, Any]:
    """Best-effort read for in-flight sessions; never crash a turn on a broken settings file."""
    try:
        return read_settings()
    except SettingsError:
        return {}


def write_settings(data: dict[str, Any]) -> None:
    """Atomically write user settings, refusing to follow links out of the user home."""
    with _LOCK:
        home = home_dir()
        home.mkdir(parents=True, exist_ok=True)
        body = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        write_bytes(home, settings_path(), body)

"""Background next-question prediction for the Web composer; never enters model context."""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any, Callable

from .runtime.providers import ModelError, StreamCancelled

TIMEOUT_S = 15.0
MAX_CONTEXT_CHARS = 10000
PROMPT = (
    "根据下面最近的对话，预测用户下一句最可能输入的话。只输出一句 2–12 词的简短用户消息，"
    "不要加引号、解释或标点列表，也不要替助手作答；如果无法预测就输出空字符串。\n\n"
)


def clean(text: str) -> str:
    text = " ".join(str(text).split()).strip(" \"'`")
    text = re.sub(r"^(?:```|#+|\* |\- |\d+\. )", "", text).strip()
    return text[:160] if len(text) <= 160 else ""


def context(entries: list[dict[str, Any]]) -> str:
    visible = [e for e in entries[-8:] if e.get("role") in ("user", "assistant") and e.get("content")]
    parts = [f"{e['role']}: {str(e['content'])[-3000:]}" for e in visible]
    return "\n".join(parts)[-MAX_CONTEXT_CHARS:]


class Suggestions:
    """One off-loop prediction per completed turn, persisted before requesting."""

    def __init__(self, session: Path, *, publish: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.path = session / ".state" / "suggestion.json"
        self.publish = publish
        self._stop = threading.Event()
        self._turn: int | None = None

    def saved(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")

    def cancel(self, turn: int | None = None) -> None:
        if turn is not None and self._turn != turn:
            return
        self._stop.set()
        self._emit({"turn": self._turn, "status": "cancelled", "text": ""})

    def expire(self) -> None:
        self._stop.set()

    def _emit(self, data: dict[str, Any]) -> None:
        self._save(data)
        if self.publish:
            try:
                self.publish(data)
            except Exception:
                pass

    def request(self, turn: int, provider: Any, entries: list[dict[str, Any]]) -> None:
        if self._turn == turn:
            return
        self._stop.set()
        saved = self.saved()
        if saved and saved.get("turn") == turn and saved.get("status") in ("ready", "empty"):
            return
        self._stop = threading.Event()
        self._turn = turn
        body = PROMPT + context(entries)
        if not body.strip():
            return
        self._save({"turn": turn, "status": "pending", "text": ""})
        stop = self._stop

        def work() -> None:
            try:
                resp = provider.send(
                    "你是用户的输入助手，只输出下一句用户消息。",
                    [{"role": "user", "content": body}],
                    [],
                    cancel_check=stop.is_set,
                )
                if stop.is_set():
                    return
                raw = ""
                msg = resp.get("assistant") or {}
                if isinstance(msg, dict):
                    raw = str(msg.get("content") or "")
                text = clean(raw)
                self._emit({"turn": turn, "status": "ready" if text else "empty", "text": text})
            except (StreamCancelled, ModelError, OSError, ValueError, RuntimeError):
                if not stop.is_set():
                    self._emit({"turn": turn, "status": "failed", "text": ""})

        threading.Thread(target=work, daemon=True).start()

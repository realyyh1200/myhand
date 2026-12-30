"""Interactive question state machine for human-facing UIs (not a model tool).

MyHand keeps `bash` as the only model-visible tool; these helpers carry questions
raised by the UI or by a script into the terminal/Web answer panels.
"""

from __future__ import annotations

import secrets
import threading

SPEC = {
    "name": "request_user_input",
    "description": "在终端或 Web 界面向用户提问（由宿主 UI 使用，不加入模型工具列表）",
    "parameters": {
        "type": "object",
        "properties": {
            "questions": {
                "type": "array",
                "minItems": 1,
                "maxItems": 3,
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "options": {"type": "array", "maxItems": 6, "items": {"type": "string"}},
                    },
                    "required": ["title"],
                },
            },
            "wait": {"type": "boolean"},
        },
        "required": ["questions"],
    },
}


def validate(payload: dict) -> list[dict]:
    """Validate a question request, returning normalized questions."""
    questions = payload.get("questions")
    if not isinstance(questions, list) or not 1 <= len(questions) <= 3:
        raise ValueError("questions must be a list of 1 to 3 items")
    out: list[dict] = []
    for item in questions:
        if not isinstance(item, dict):
            raise ValueError("each question must be an object")
        title = str(item.get("title") or "").strip()
        if not title or len(title) > 500 or "\n" in title:
            raise ValueError("question title must be one non-empty line of at most 500 characters")
        options = item.get("options") or []
        if not isinstance(options, list) or len(options) > 6:
            raise ValueError("options must be a list of at most 6 strings")
        clean = [str(o).strip() for o in options if str(o).strip()]
        out.append({"title": title, "options": clean})
    return out


def receipt(answers: dict[str, str] | None) -> str:
    if answers is None:
        return "已跳过提问"
    return " · ".join(f"{q} → {a}" for q, a in answers.items()) or "已回答"


class Questions:
    """Pending question requests shared by a UI and the host."""

    def __init__(self, *, changed=None, send=None) -> None:
        self.pending: dict[str, dict] = {}
        self.waiting: str | None = None
        self._ready = threading.Event()
        self.changed = changed
        self.send = send

    def snapshot(self) -> list[dict]:
        items = sorted(self.pending.values(), key=lambda q: (not q.get("wait"), q.get("created", 0)))
        return [{"id": q["id"], "wait": bool(q.get("wait")), "questions": q["questions"]} for q in items]

    def __call__(self, payload: dict, *, cancel_check=None) -> dict:
        questions = validate(payload)
        key = secrets.token_hex(6)
        self.pending[key] = {
            "id": key,
            "questions": questions,
            "wait": bool(payload.get("wait")),
            "created": len(self.pending),
        }
        if self.changed:
            self.changed()
        if not payload.get("wait"):
            return {"status": "pending", "request_id": key}
        self.waiting = key
        self._ready.clear()
        try:
            while key in self.pending:
                if cancel_check and cancel_check():
                    self.answer(key, None)
                    return {"status": "cancelled"}
                if self._ready.wait(0.1):
                    self._ready.clear()
                    answer = self.pending.get(key, {}).get("answer")
                    return {"status": "answered" if answer is not None else "skipped", "answers": answer}
        finally:
            if self.waiting == key:
                self.waiting = None

    def answer(self, key: str, answers: dict[str, str] | None) -> bool:
        req = self.pending.get(key)
        if req is None:
            return False
        if answers is not None:
            if not isinstance(answers, dict):
                raise ValueError("answers must be an object or null")
            for q in req["questions"]:
                value = answers.get(q["title"])
                if value is not None and (not isinstance(value, str) or not value.strip() or "\n" in value):
                    raise ValueError(f"invalid answer for {q['title']!r}")
        req["answer"] = answers
        del self.pending[key]
        if self.changed:
            self.changed()
        if self.waiting == key:
            self.waiting = None
            self._ready.set()
        elif answers is not None and self.send is not None:
            text = receipt(answers)
            self.send(text)
        return True

    def clear(self) -> None:
        self.pending.clear()
        self.waiting = None
        self._ready.set()
        if self.changed:
            self.changed()

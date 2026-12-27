"""Programmatic session control: send, interrupt, steer and conversation-only rewind."""

from __future__ import annotations

import threading

from .runtime.agent import Agent


class Controller:
    """Drives one Agent while exposing human-facing control operations."""

    def __init__(self, agent: Agent) -> None:
        self.agent = agent
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._queue: list[str] = []
        self._running = False
        self.last_result: tuple[str, str] | None = None
        self.last_error: BaseException | None = None
        agent.cancel_check = self._is_cancelled
        agent.drain_messages = self._drain_messages

    @property
    def running(self) -> bool:
        return self._running

    def _is_cancelled(self) -> bool:
        return self._cancel.is_set()

    def _drain_messages(self) -> list[str]:
        with self._lock:
            queued, self._queue = self._queue, []
        return queued

    def interrupt(self) -> None:
        """Stop after the current model call and kill any running bash process tree."""
        self._cancel.set()
        self.agent.kill_active_process()

    def steer(self, text: str) -> None:
        """Queue a user message to be injected before the next model call."""
        if not text.strip():
            return
        with self._lock:
            self._queue.append(text.strip())

    def send(self, text: str) -> tuple[str, str]:
        if self._running:
            raise RuntimeError("controller is busy")
        self._cancel.clear()
        self._running = True
        try:
            return self.agent.run(text)
        finally:
            self._running = False
            self._cancel.clear()

    def send_async(self, text: str) -> threading.Thread:
        """Run send in a background thread so interrupt/steer can be called concurrently."""

        def worker() -> None:
            try:
                self.last_result = self.send(text)
            except BaseException as exc:
                self.last_error = exc
                self.last_result = ("error", str(exc))

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        return thread

    def rewind(self, turn: int) -> int:
        """Conversation-only rewind: truncate the transcript to the end of `turn`.

        Does NOT restore files changed by bash commands; file snapshots are deferred
        to a later stage. Returns the number of removed transcript items.
        """
        if self._running:
            raise RuntimeError("controller is busy")
        self.agent.load_transcript_if_edited()
        items = list(self.agent.items)
        marker = f"[harness] turn {turn} |"
        index = None
        for pos, item in enumerate(items):
            if item.get("role") == "harness" and str(item.get("content", "")).startswith(marker):
                index = pos
        if index is None:
            raise ValueError(f"turn {turn} not found in transcript")
        self.agent.items = items[: index + 1]
        self.agent.meta["turn"] = turn
        self.agent.edited_pending = False
        self.agent.save_transcript()
        self.agent.save_last_good(self.agent.items)
        self.agent.save_meta()
        return len(items) - len(self.agent.items)

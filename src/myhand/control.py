"""Programmatic session control: send, interrupt, steer, rewind and model switching."""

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
        self.last_restore: dict[str, int] | None = None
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

    def add_user_context(self, text: str) -> None:
        """Add a user message to the transcript immediately (for `!` local commands)."""
        if not text.strip() or self._running:
            raise RuntimeError("controller is busy")
        self.agent.load_transcript_if_edited()
        self.agent.items.append({"role": "user", "content": text.strip(), "origin": "user"})
        self.agent.save_transcript()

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

    def switch_model(
        self,
        model: str | None = None,
        *,
        provider: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> dict[str, str]:
        """Switch model/protocol for this session; rejected while a task is running."""
        if self._running:
            raise RuntimeError("controller is busy")
        return self.agent.switch_model(model, provider=provider, base_url=base_url, api_key=api_key)

    def changes(self, commit: str | None = None, to: str | None = None) -> dict[str, object]:
        """File changes recorded by the private snapshot store (human UI only)."""
        if self.agent.snapshots is None:
            return {"files": [], "from": None, "to": None}
        return self.agent.snapshots.changes(commit, to)

    def context(self) -> dict[str, object]:
        """Describe the model's current context without changing it."""
        from .runtime import compaction
        agent = self.agent
        return {
            "transcript_path": str(agent.transcript_path),
            "items": len(agent.items),
            "tokens": compaction.context_tokens(agent),
            "context_window": agent.context_window,
            "max_cost_usd": agent.max_cost_usd,
            "cost_known": bool(agent.meta.get("cost_known", bool(agent.pricing))),
            "meta": dict(agent.meta),
            "edited_pending": bool(agent.edited_pending),
        }

    def rewind_preview(self, turn: int = -1) -> dict[str, object]:
        if self.agent.snapshots is None:
            return {"turn": turn, "entries": 0, "available_turns": []}
        return self.agent.snapshots.rewind_preview(turn)

    def set_max_cost_usd(self, limit: float | None) -> float | None:
        """Set or clear the session's cost ceiling (None = unlimited)."""
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit <= 0:
                raise ValueError("max_cost_usd must be a positive number or null")
            limit = float(limit)
        if self._running:
            raise RuntimeError("controller is busy")
        self.agent.max_cost_usd = limit
        return limit

    def set_effort(self, effort: str | None) -> str:
        """Change reasoning effort for the active provider without switching sessions."""
        if effort is not None and effort not in {"none", "off", "low", "medium", "high", "xhigh", "max"}:
            raise ValueError(f"invalid effort: {effort!r}")
        settings = getattr(self.agent.provider, "settings", None)
        if not isinstance(settings, dict):
            raise RuntimeError("provider does not support reasoning effort")
        settings["reasoning_effort"] = effort
        return effort or "(default)"

    def rewind(self, turn: int, what: str = "conversation", *, before: bool = False) -> int:
        """Rewind to the end of `turn`.

        `what="conversation"` only truncates the transcript; `what="both"` also
        restores workdir files from the turn-boundary snapshot. Returns the number
        of removed transcript items; file restore stats are in `self.last_restore`.

        With `before=True` (Codex-style message rewind) the transcript is cut
        *before* the prompt of `turn`: that prompt and everything after it are
        removed. Rewinding before turn 1 keeps only the injected context carrier,
        so the model still sees the environment block while the prompt goes back
        to the composer.
        """
        if what not in {"conversation", "both"}:
            raise ValueError(f"invalid rewind scope: {what!r}")
        if self._running:
            raise RuntimeError("controller is busy")
        gate = self.agent._last_snap
        if gate is not None:
            gate.wait(timeout=10)
        target = turn - 1 if before else turn
        with self.agent.lock:
            restored: dict[str, int] | None = None
            if what == "both":
                if self.agent.snapshots is None:
                    raise ValueError("file snapshots disabled: no workdir configured")
                # Restore files first so a snapshot failure leaves the transcript intact.
                restored = self.agent.snapshots.restore(target)
            self.agent.load_transcript_if_edited()
            items = list(self.agent.items)
            if target <= 0:
                first = items[0] if items else None
                prefix = self.agent.context_prefix
                if before:
                    # Keep only the injected context carrier (the model needs the
                    # environment block); the prompt itself goes back to the composer.
                    if (prefix and isinstance(first, dict)
                            and isinstance(first.get("content"), str)
                            and first["content"].startswith(prefix)):
                        self.agent.items = [{**first, "content": prefix}]
                    else:
                        self.agent.items = []
                else:
                    self.agent.items = items[:1]
            else:
                marker = f"[harness] turn {target} |"
                index = None
                for pos, item in enumerate(items):
                    if item.get("role") == "harness" and str(item.get("content", "")).startswith(marker):
                        index = pos
                if index is None:
                    raise ValueError(f"turn {target} not found in transcript")
                self.agent.items = items[: index + 1]
            self.agent.meta["turn"] = target
            self.agent.edited_pending = False
            self.agent.save_transcript()
            self.agent.save_last_good(self.agent.items)
            self.agent.save_meta()
            self.last_restore = restored
            if restored and self.agent.observer:
                self.agent.observer("files_restored", restored)
            return len(items) - len(self.agent.items)

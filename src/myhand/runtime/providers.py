"""Stdlib-only streaming model provider speaking OpenAI-compatible chat completions."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from typing import Any, Callable, Iterable, Iterator


class ModelError(Exception):
    """A model request failed without producing a usable response."""

    def __init__(self, message: str, *, status: int | None = None, retryable: bool = False, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.body = body[:2000]


class StreamCancelled(ModelError):
    """The caller cancelled an in-flight model request; never retry it."""


def iter_sse(lines: Iterable[bytes]) -> Iterator[str]:
    """Yield one SSE data payload per event; blank lines delimit events."""
    data_lines: list[str] = []
    for raw in lines:
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
        elif not line and data_lines:
            yield "\n".join(data_lines)
            data_lines = []
    if data_lines:
        yield "\n".join(data_lines)


class Provider:
    """Minimal interface: send the current transcript and return one assistant item."""

    def send(
        self,
        system: str,
        items: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        listener: Callable[[str, str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError


class ChatCompletionsProvider(Provider):
    """Streams chat completions and retries transient failures with exponential backoff."""

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        api_key: str = "",
        timeout_s: float = 60.0,
        stall_s: float = 30.0,
        max_retries: int = 2,
        retry_base_s: float = 1.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout_s = timeout_s
        self.stall_s = stall_s
        self.max_retries = max_retries
        self.retry_base_s = retry_base_s

    @staticmethod
    def _to_message(item: dict[str, Any]) -> dict[str, Any]:
        role = "user" if item.get("role") == "harness" else item.get("role")
        message: dict[str, Any] = {"role": role, "content": item.get("content", "")}
        if item.get("tool_calls"):
            message["tool_calls"] = [
                {
                    "id": call.get("id", ""),
                    "type": "function",
                    "function": {
                        "name": call.get("name", ""),
                        "arguments": json.dumps(call.get("arguments") or {}),
                    },
                }
                for call in item["tool_calls"]
            ]
        if "tool_call_id" in item:
            message["tool_call_id"] = item["tool_call_id"]
        return message

    @staticmethod
    def _parse_tool_call(raw: dict[str, Any]) -> dict[str, Any]:
        fn = raw.get("function") or {}
        text = fn.get("arguments")
        if isinstance(text, dict):
            arguments = text
        else:
            try:
                arguments = json.loads(text or "{}")
            except ValueError as exc:
                # Half-baked streamed arguments must never reach the transcript.
                raise ModelError("incomplete tool arguments in model response", retryable=True) from exc
            if not isinstance(arguments, dict):
                raise ModelError("tool arguments must be a JSON object")
        return {"id": raw.get("id", ""), "name": fn.get("name", ""), "arguments": arguments}

    @staticmethod
    def _is_retryable_status(status: int) -> bool:
        return status in {408, 429} or 500 <= status < 600

    def _digest_json(self, raw: bytes, listener: Callable[[str, str], None] | None) -> dict[str, Any]:
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ModelError("invalid JSON response") from exc
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        content = message.get("content")
        if listener and isinstance(content, str) and content:
            listener("text", content)
        tool_calls = [self._parse_tool_call(item) for item in message.get("tool_calls") or []]
        return {
            "assistant": {"role": "assistant", "content": content, "tool_calls": tool_calls},
            "usage": data.get("usage") or {},
        }

    def _digest_stream(
        self,
        lines: Iterable[bytes],
        listener: Callable[[str, str], None] | None,
    ) -> dict[str, Any]:
        text_parts: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        saw_done = False
        finish_reason: str | None = None
        for payload in iter_sse(lines):
            if payload.strip() == "[DONE]":
                saw_done = True
                break
            try:
                data = json.loads(payload)
            except ValueError as exc:
                raise ModelError("invalid SSE payload") from exc
            if data.get("usage"):
                usage = data["usage"]
            for choice in data.get("choices") or []:
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
                delta = choice.get("delta") or {}
                piece = delta.get("content")
                if isinstance(piece, str) and piece:
                    text_parts.append(piece)
                    if listener:
                        listener("text", piece)
                for raw_call in delta.get("tool_calls") or []:
                    index = int(raw_call.get("index") or 0)
                    acc = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
                    if raw_call.get("id"):
                        acc["id"] = raw_call["id"]
                    fn = raw_call.get("function") or {}
                    if fn.get("name"):
                        acc["name"] += fn["name"]
                    if fn.get("arguments"):
                        acc["arguments"] += fn["arguments"]
        if not saw_done and finish_reason not in {"stop", "tool_calls", "length"}:
            raise ModelError("stream ended before completion", retryable=True)
        tool_calls = [
            self._parse_tool_call(
                {
                    "id": calls[i]["id"],
                    "function": {"name": calls[i]["name"], "arguments": calls[i]["arguments"]},
                }
            )
            for i in sorted(calls)
        ]
        return {
            "assistant": {"role": "assistant", "content": "".join(text_parts) or None, "tool_calls": tool_calls},
            "usage": usage,
        }

    def _raise_if_cancelled(self, guard: dict[str, Any]) -> None:
        cancel = guard["cancel"]
        if guard["reason"] == "cancelled" or (cancel and cancel()):
            raise StreamCancelled("model request cancelled")

    def _check_guard(self, guard: dict[str, Any]) -> None:
        self._raise_if_cancelled(guard)
        if guard["reason"] == "stalled":
            raise ModelError(f"model stream stalled after {self.stall_s:g}s", retryable=True)

    @staticmethod
    def _abort_response(resp: Any) -> None:
        """Close the underlying socket without taking BufferedReader's lock (Windows-safe)."""
        raw = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
        if raw is None:
            resp.close()
            return
        if not hasattr(raw, "cipher"):
            try:
                raw.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        try:
            raw.close()
        except OSError:
            pass

    @contextmanager
    def _watchdog(self, resp: Any, guard: dict[str, Any]) -> Iterator[None]:
        """Abort the socket from another thread to unblock a stalled or cancelled read."""
        stop = threading.Event()

        def run() -> None:
            while not stop.wait(0.05):
                if guard["cancel"] and guard["cancel"]():
                    guard["reason"] = "cancelled"
                    self._abort_response(resp)
                    return
                if self.stall_s > 0 and time.monotonic() - guard["last"] > self.stall_s:
                    guard["reason"] = "stalled"
                    self._abort_response(resp)
                    return

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=1)

    def _iter_lines(self, resp: Any, guard: dict[str, Any]) -> Iterator[bytes]:
        while True:
            self._check_guard(guard)
            try:
                line = resp.readline()
            except (OSError, ValueError, AttributeError, http.client.HTTPException):
                self._check_guard(guard)
                raise
            if not line:
                self._check_guard(guard)
                break
            guard["last"] = time.monotonic()
            yield line

    def _read_all(self, resp: Any, guard: dict[str, Any]) -> bytes:
        try:
            raw = resp.read()
        except (OSError, ValueError, http.client.HTTPException):
            self._check_guard(guard)
            raise
        self._check_guard(guard)
        guard["last"] = time.monotonic()
        return raw

    def _wait_backoff(self, delay: float, cancel_check: Callable[[], bool] | None) -> None:
        deadline = time.monotonic() + delay
        while True:
            if cancel_check and cancel_check():
                raise StreamCancelled("model request cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.05, remaining))

    def send(
        self,
        system: str,
        items: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        listener: Callable[[str, str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        messages = [{"role": "system", "content": system}]
        messages.extend(self._to_message(item) for item in items)
        payload: dict[str, Any] = {"model": self.model, "messages": messages, "stream": True}
        if tools:
            payload["tools"] = tools
        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=body,
            headers=headers,
            method="POST",
        )
        for attempt in range(self.max_retries + 1):
            if cancel_check and cancel_check():
                raise StreamCancelled("model request cancelled")
            guard: dict[str, Any] = {"last": time.monotonic(), "reason": None, "cancel": cancel_check}
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    with self._watchdog(resp, guard):
                        if "text/event-stream" in resp.headers.get("Content-Type", ""):
                            return self._digest_stream(self._iter_lines(resp, guard), listener)
                        return self._digest_json(self._read_all(resp, guard), listener)
            except StreamCancelled:
                raise
            except urllib.error.HTTPError as exc:
                self._raise_if_cancelled(guard)
                try:
                    body = exc.read().decode("utf-8", errors="replace")
                except (OSError, http.client.HTTPException):
                    body = ""
                error = ModelError(
                    f"HTTP {exc.code} {exc.reason}",
                    status=exc.code,
                    retryable=self._is_retryable_status(exc.code),
                    body=body,
                )
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, AttributeError,
                    http.client.HTTPException) as exc:
                self._raise_if_cancelled(guard)
                error = ModelError(f"model request failed: {exc}", retryable=True)
            except ModelError as exc:
                self._raise_if_cancelled(guard)
                error = exc
            if not error.retryable or attempt >= self.max_retries:
                raise error from None
            self._wait_backoff(self.retry_base_s * (2 ** attempt), cancel_check)
        raise ModelError("retries exhausted")

"""Stdlib-only streaming model providers and wire-format conversion."""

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


# Canonical internal items:
#   {"role": "user", "content": str}
#   {"role": "assistant", "content": str | None, "tool_calls": [{"id", "name", "arguments": dict}]}
#   {"role": "tool", "tool_call_id": str, "content": str}
#   {"role": "harness", "content": str}
# Wire formats fold "harness" into "user"; converting back yields a plain user message.

def to_chat(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Internal items -> OpenAI chat-completions messages."""
    messages: list[dict[str, Any]] = []
    for item in items:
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
        messages.append(message)
    return messages


def from_chat(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI chat-completions messages -> internal items."""
    items: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role not in {"user", "assistant", "tool"}:
            continue
        item: dict[str, Any] = {"role": role, "content": message.get("content")}
        if role == "assistant":
            calls: list[dict[str, Any]] = []
            for raw in message.get("tool_calls") or []:
                fn = raw.get("function") or {}
                arguments = fn.get("arguments") or {}
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except ValueError:
                        arguments = {}
                calls.append({"id": raw.get("id", ""), "name": fn.get("name", ""), "arguments": arguments})
            if calls:
                item["tool_calls"] = calls
        elif role == "tool":
            item["tool_call_id"] = message.get("tool_call_id", "")
            item["content"] = message.get("content") or ""
        items.append(item)
    return items


def to_anthropic(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Internal items -> Anthropic messages, merging consecutive same-role items."""
    messages: list[dict[str, Any]] = []
    for item in items:
        role = item.get("role")
        if role == "harness":
            role, content = "user", item.get("content", "")
        elif role == "tool":
            role, content = "user", None
        elif role in {"user", "assistant"}:
            content = item.get("content")
        else:
            continue
        blocks: list[dict[str, Any]] = []
        if content:
            blocks.append({"type": "text", "text": str(content)})
        if role == "assistant" and item.get("tool_calls"):
            for call in item["tool_calls"]:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.get("id", ""),
                        "name": call.get("name", ""),
                        "input": call.get("arguments") or {},
                    }
                )
        if item.get("role") == "tool":
            blocks.append(
                {
                    "type": "tool_result",
                    "tool_use_id": item.get("tool_call_id", ""),
                    "content": str(item.get("content") or ""),
                }
            )
        if not blocks:
            blocks.append({"type": "text", "text": ""})
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})
    return messages


def from_anthropic(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Anthropic messages -> internal items, splitting tool_use / tool_result blocks."""
    items: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role not in {"user", "assistant"}:
            continue
        content = message.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}] if content else []
        if not isinstance(content, list):
            continue
        text_parts: list[str] = []
        calls: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = []
        for block in content:
            btype = block.get("type")
            if btype == "text":
                text_parts.append(block.get("text", ""))
            elif btype == "tool_use" and role == "assistant":
                calls.append(
                    {"id": block.get("id", ""), "name": block.get("name", ""), "arguments": block.get("input") or {}}
                )
            elif btype == "tool_result" and role == "user":
                results.append(
                    {
                        "role": "tool",
                        "tool_call_id": block.get("tool_use_id", ""),
                        "content": block.get("content") or "",
                    }
                )
        if role == "user" and text_parts:
            items.append({"role": "user", "content": "".join(text_parts)})
        items.extend(results)
        if role == "assistant":
            item: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
            if calls:
                item["tool_calls"] = calls
            items.append(item)
    return items


FORMATS = {"internal", "chat", "anthropic"}


def convert(items: list[dict[str, Any]], src: str, dst: str) -> list[dict[str, Any]]:
    """Convert message lists between internal, chat and anthropic formats via the canonical items."""
    if src not in FORMATS or dst not in FORMATS:
        raise ValueError(f"unknown format; expected one of {sorted(FORMATS)}")
    canonical = from_chat(items) if src == "chat" else from_anthropic(items) if src == "anthropic" else items
    if dst == "chat":
        return to_chat(canonical)
    if dst == "anthropic":
        return to_anthropic(canonical)
    return canonical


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


class _BaseProvider(Provider):
    """Shared transport: streaming SSE, watchdog cancel/stall, and exponential retry."""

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

    def _url(self) -> str:
        raise NotImplementedError

    def _headers(self) -> dict[str, str]:
        return {"Content-Type": "application/json"}

    def _payload(self, system: str, items: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        raise NotImplementedError

    def _digest_json(self, raw: bytes, listener: Callable[[str, str], None] | None) -> dict[str, Any]:
        raise NotImplementedError

    def _digest_stream(
        self,
        lines: Iterable[bytes],
        listener: Callable[[str, str], None] | None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    @staticmethod
    def _is_retryable_status(status: int) -> bool:
        return status in {408, 429, 529} or 500 <= status < 600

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
        except (OSError, ValueError, AttributeError, http.client.HTTPException):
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
        body = json.dumps(self._payload(system, items, tools)).encode("utf-8")
        req = urllib.request.Request(self._url(), data=body, headers=self._headers(), method="POST")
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


class ChatCompletionsProvider(_BaseProvider):
    """OpenAI-compatible /chat/completions, streaming SSE and retrying transient failures."""

    def _url(self) -> str:
        return f"{self.base_url}/chat/completions"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _payload(self, system: str, items: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        messages = [{"role": "system", "content": system}, *to_chat(items)]
        payload: dict[str, Any] = {"model": self.model, "messages": messages, "stream": True}
        if tools:
            payload["tools"] = tools
        return payload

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


class AnthropicProvider(_BaseProvider):
    """Anthropic Messages API: content_block_* events normalised to the same assistant item."""

    def __init__(self, base_url: str, model: str, *, max_tokens: int = 8192, **kwargs: Any) -> None:
        super().__init__(base_url, model, **kwargs)
        self.max_tokens = max_tokens

    def _url(self) -> str:
        return f"{self.base_url}/messages" if self.base_url.endswith("/v1") else f"{self.base_url}/v1/messages"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "anthropic-version": "2023-06-01"}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        return headers

    def _payload(self, system: str, items: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": system,
            "stream": True,
            "messages": to_anthropic(items),
        }
        if tools:
            payload["tools"] = []
            for tool in tools:
                fn = tool.get("function") or tool
                payload["tools"].append(
                    {
                        "name": fn.get("name", ""),
                        "description": fn.get("description", ""),
                        "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
                    }
                )
        return payload

    @staticmethod
    def _usage(usage: dict[str, Any]) -> dict[str, Any]:
        return {
            "prompt_tokens": usage.get("input_tokens", 0),
            "completion_tokens": usage.get("output_tokens", 0),
            "cached_tokens": usage.get("cache_read_input_tokens", 0),
        }

    def _digest_json(self, raw: bytes, listener: Callable[[str, str], None] | None) -> dict[str, Any]:
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ModelError("invalid JSON response") from exc
        if data.get("type") == "error":
            err = data.get("error") or {}
            raise ModelError(err.get("message") or "anthropic error", body=json.dumps(err))
        text_parts: list[str] = []
        calls: list[dict[str, Any]] = []
        for block in data.get("content") or []:
            if block.get("type") == "text":
                piece = block.get("text") or ""
                text_parts.append(piece)
                if listener and piece:
                    listener("text", piece)
            elif block.get("type") == "tool_use":
                arguments = block.get("input") or {}
                if not isinstance(arguments, dict):
                    raise ModelError("tool arguments must be a JSON object")
                calls.append({"id": block.get("id", ""), "name": block.get("name", ""), "arguments": arguments})
        return {
            "assistant": {"role": "assistant", "content": "".join(text_parts) or None, "tool_calls": calls},
            "usage": self._usage(data.get("usage") or {}),
        }

    def _digest_stream(
        self,
        lines: Iterable[bytes],
        listener: Callable[[str, str], None] | None,
    ) -> dict[str, Any]:
        blocks: dict[int, dict[str, Any]] = {}
        text_parts: list[str] = []
        usage: dict[str, Any] = {}
        saw_stop = False
        for payload in iter_sse(lines):
            if payload.strip() in {"[DONE]", ""}:
                continue
            try:
                data = json.loads(payload)
            except ValueError as exc:
                raise ModelError("invalid SSE payload") from exc
            etype = data.get("type")
            if etype == "error":
                err = data.get("error") or {}
                retryable = err.get("type") in {"overloaded_error", "rate_limit_error", "api_error"}
                raise ModelError(
                    err.get("message") or "anthropic stream error", retryable=retryable, body=json.dumps(err)
                )
            if etype == "message_start":
                usage.update((data.get("message") or {}).get("usage") or {})
            elif etype == "content_block_start":
                index = int(data.get("index") or 0)
                block = data.get("content_block") or {}
                btype = block.get("type")
                if btype == "text":
                    blocks[index] = {"type": "text", "text": block.get("text") or ""}
                elif btype == "tool_use":
                    blocks[index] = {
                        "type": "tool_use",
                        "id": block.get("id") or "",
                        "name": block.get("name") or "",
                        "arguments": "",
                    }
                else:
                    blocks[index] = {"type": btype or "unknown"}
            elif etype == "content_block_delta":
                index = int(data.get("index") or 0)
                delta = data.get("delta") or {}
                block = blocks.setdefault(index, {"type": "text", "text": ""})
                if delta.get("type") == "text_delta":
                    piece = delta.get("text") or ""
                    block["text"] = str(block.get("text") or "") + piece
                    text_parts.append(piece)
                    if listener:
                        listener("text", piece)
                elif delta.get("type") == "input_json_delta":
                    block["arguments"] = str(block.get("arguments") or "") + (delta.get("partial_json") or "")
            elif etype == "message_delta":
                usage.update(data.get("usage") or {})
            elif etype == "message_stop":
                saw_stop = True
                break
        if not saw_stop:
            raise ModelError("stream ended before completion", retryable=True)
        calls: list[dict[str, Any]] = []
        for index in sorted(blocks):
            block = blocks[index]
            if block.get("type") != "tool_use":
                continue
            try:
                arguments = json.loads(block.get("arguments") or "{}")
            except ValueError as exc:
                raise ModelError("incomplete tool arguments in model response", retryable=True) from exc
            if not isinstance(arguments, dict):
                raise ModelError("tool arguments must be a JSON object")
            calls.append({"id": block.get("id", ""), "name": block.get("name", ""), "arguments": arguments})
        return {
            "assistant": {"role": "assistant", "content": "".join(text_parts) or None, "tool_calls": calls},
            "usage": self._usage(usage),
        }


PROVIDERS = {"chat": ChatCompletionsProvider, "anthropic": AnthropicProvider}


def get_provider(name: str) -> type[Provider]:
    """Select a provider class by config name."""
    try:
        return PROVIDERS[name]
    except KeyError as exc:
        raise ValueError(f"unknown provider: {name!r}; expected one of {sorted(PROVIDERS)}") from exc

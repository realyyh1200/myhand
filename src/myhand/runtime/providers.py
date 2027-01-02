"""Stdlib-only streaming model providers and wire-format conversion."""

from __future__ import annotations

import copy
import errno
import http.client
import json
import random
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from typing import Any, Callable, Iterable, Iterator


UNPAIRED = re.compile(
    r"`tool_use` ids were found without `tool_result` blocks|"
    r"No tool output found for function call|"
    r"must be followed by tool messages responding to each|"
    r"number of function response parts|"
    r"not the same number of function calls and responses",
    re.I,
)


class ModelError(Exception):
    """A model request failed without producing a usable response."""

    def __init__(self, message: str, *, status: int | None = None, retryable: bool = False, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.body = body[:2000]

    def rejects_transcript_edit(self) -> bool:
        """Whether the rejection points at edited tool history rather than model settings."""
        if self.status == 400:
            return True
        if self.status == 422:
            schema = r"\b(?:messages|input)(?:\[\d+\]|\.\d+)(?:\.content)?(?=\s|:|$)"
            detail = r"\b(?:missing field|invalid type|unknown variant|unknown field)\b"
            return bool(re.search(schema, self.body, re.I) and re.search(detail, self.body, re.I))
        if self.status not in (None, 200):
            return False
        return "no tool call found for function call output" in self.body.lower() or bool(UNPAIRED.search(self.body))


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
#   {"role": "user", "content": str, "images": [{"mime", "data"}] (optional)}
#   {"role": "assistant", "content": str | None, "thinking": str | None,
#    "tool_calls": [{"id", "name", "arguments": dict}]}
#   {"role": "tool", "tool_call_id": str, "content": str}
#   {"role": "harness", "content": str}
# Wire formats fold "harness" into "user"; converting back yields a plain user message.

def parse_data_image(url: str) -> dict[str, str] | None:
    """Parse a `data:<mime>;base64,<payload>` image URL into an internal image dict."""
    if not isinstance(url, str) or not url.startswith("data:"):
        return None
    head, sep, data = url[5:].partition(";base64,")
    if not sep or not head or not data:
        return None
    return {"mime": head, "data": data}


def _normalize_content(content: Any) -> tuple[str, list[dict[str, str]]]:
    """Split a list-shaped user content into canonical (text, images).

    The model may edit transcript.json and paste an image part in whichever wire
    format the current API uses (image_url / input_image / image), so accept all
    three and normalise them to internal `{"mime", "data"}` items.
    """
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        return ("" if content is None else str(content)), []
    text_parts: list[str] = []
    images: list[dict[str, str]] = []
    for part in content:
        if not isinstance(part, dict):
            text_parts.append(str(part))
            continue
        kind = part.get("type")
        if kind in {"text", "input_text"}:
            text_parts.append(str(part.get("text") or ""))
        elif kind in {"image_url", "input_image"}:
            url = part.get("image_url")
            if isinstance(url, dict):
                url = url.get("url")
            parsed = parse_data_image(str(url or ""))
            if parsed:
                images.append(parsed)
        elif kind == "image":
            source = part.get("source") or {}
            if source.get("type") == "base64" and source.get("data"):
                images.append(
                    {"mime": str(source.get("media_type") or "image/png"), "data": str(source["data"])}
                )
    return "".join(text_parts), images


def to_chat(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Internal items -> OpenAI chat-completions messages."""
    messages: list[dict[str, Any]] = []
    for item in items:
        role = "user" if item.get("role") == "harness" else item.get("role")
        content: Any = item.get("content", "")
        images = list(item.get("images") or [])
        if isinstance(content, list):
            text, inline = _normalize_content(content)
            content, images = text, [*images, *inline]
        if role == "user" and images:
            parts: list[dict[str, Any]] = []
            if content:
                parts.append({"type": "text", "text": content})
            for image in images:
                parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{image['mime']};base64,{image['data']}"},
                    }
                )
            content = parts
        message: dict[str, Any] = {"role": role, "content": content}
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
        content = message.get("content")
        images: list[dict[str, Any]] = []
        if role == "user" and isinstance(content, list):
            text_parts: list[str] = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    text_parts.append(str(part.get("text") or ""))
                elif part.get("type") == "image_url":
                    url = (part.get("image_url") or {}).get("url", "")
                    parsed = parse_data_image(url)
                    if parsed:
                        images.append(parsed)
            content = "".join(text_parts)
        item: dict[str, Any] = {"role": role, "content": content}
        if images:
            item["images"] = images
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
        images = list(item.get("images") or [])
        if isinstance(content, list):
            text, inline = _normalize_content(content)
            content, images = text, [*images, *inline]
        blocks: list[dict[str, Any]] = []
        if role == "assistant" and item.get("thinking"):
            thinking_block: dict[str, Any] = {"type": "thinking", "thinking": str(item["thinking"])}
            if item.get("thinking_signature"):
                thinking_block["signature"] = str(item["thinking_signature"])
            blocks.append(thinking_block)
        if content:
            blocks.append({"type": "text", "text": str(content)})
        if role == "user":
            for image in images:
                blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": image["mime"],
                            "data": image["data"],
                        },
                    }
                )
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
            result: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": item.get("tool_call_id", ""),
                "content": str(item.get("content") or ""),
            }
            if item.get("is_error"):
                result["is_error"] = True
            blocks.append(result)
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
        thinking_parts: list[str] = []
        signatures: list[str] = []
        images: list[dict[str, Any]] = []
        calls: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = []
        for block in content:
            btype = block.get("type")
            if btype == "image" and role == "user":
                source = block.get("source") or {}
                if source.get("type") == "base64" and source.get("data"):
                    images.append({"mime": source.get("media_type", "image/png"), "data": source["data"]})
            elif btype == "text":
                text_parts.append(block.get("text", ""))
            elif btype == "thinking" and role == "assistant":
                thinking_parts.append(block.get("thinking", ""))
                if block.get("signature"):
                    signatures.append(str(block["signature"]))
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
        if role == "user" and (text_parts or images):
            user_item: dict[str, Any] = {"role": "user", "content": "".join(text_parts)}
            if images:
                user_item["images"] = images
            items.append(user_item)
        items.extend(results)
        if role == "assistant":
            item: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
            if thinking_parts:
                item["thinking"] = "".join(thinking_parts)
            if signatures:
                item["thinking_signature"] = "".join(signatures)
            if calls:
                item["tool_calls"] = calls
            items.append(item)
    return items


# Request-level effort and reasoning mappings, aligned with FreeHand's semantics.
_INTERLEAVED_HOSTS = (
    "deepseek.com", "moonshot.ai", "moonshot.cn", "kimi.ai", "kimi.com", "bigmodel.cn", "z.ai",
    "minimax.io", "minimax.cn", "minimaxi.com", "aliyuncs.com", "qwencloud.com",
)
_INTERLEAVED_RE = re.compile(
    r"^(?:deepseek-(?:reasoner|r\d|v3\.2|v[4-9]|flash)|kimi-k[2-9]|glm-(?:4\.[5-9]|[5-9])|"
    r"minimax-m[2-9]|qwen[3-9]|qwq)", re.I
)


def _chat_target(base_url: Any, model: Any) -> tuple[str, str, str]:
    host = (urllib.parse.urlparse(str(base_url or "")).hostname or "").lower()
    raw = str(model or "").lower()
    return host, raw, raw.rsplit("/", 1)[-1].split("@", 1)[0]


def _deployment(model: Any, accounts: Any) -> str:
    """Map a gateway-prefixed model name to `<prefix>/<model>@<account>`."""
    name = str(model or "")
    if isinstance(accounts, dict):
        for prefix, account in accounts.items():
            if prefix and account and name.startswith(prefix) and len(name) > len(prefix):
                return f"{prefix.rstrip('-')}/{name[len(prefix):]}@{account}"
    return name


def _chat_effort(effort: Any, host: str, slug: str) -> dict[str, Any]:
    """Translate reasoning effort to each compatible API's field names."""
    if not effort:
        return {}
    eff = str(effort)
    off = eff in ("none", "off")
    if "openrouter.ai" in host:
        return {"reasoning": {"effort": "none" if off else eff}}
    if host.endswith("deepseek.com") or slug.startswith(("deepseek-reasoner", "deepseek-v3.2", "deepseek-v4")):
        if off:
            return {"thinking": {"type": "disabled"}}
        out: dict[str, Any] = {"thinking": {"type": "enabled"}}
        if slug.startswith(("deepseek-v4", "deepseek-flash")):
            out["reasoning_effort"] = eff
        return out
    if host.endswith(("moonshot.ai", "moonshot.cn", "kimi.ai", "kimi.com")) or slug.startswith(("kimi-k2", "kimi-k3")):
        if slug.startswith("kimi-k3"):
            return {} if off else {"reasoning_effort": eff}
        if slug.startswith("kimi-k2.7"):
            return {"thinking": {"type": "enabled"}}
        if slug.startswith("kimi-k2.5") or slug.startswith("kimi-k2.6"):
            return {"thinking": {"type": "disabled" if off else "enabled"}}
        return {}
    if host.endswith(("bigmodel.cn", "z.ai")) or slug.startswith(("glm-4.5", "glm-4.6", "glm-4.7", "glm-5")):
        if re.match(r"glm-(?:5\.[3-9]|[6-9])", slug):
            return {"thinking": {"type": "enabled"}} if off else {
                "thinking": {"type": "enabled"}, "reasoning_effort": eff}
        if slug.startswith("glm-5.2") and not off:
            return {"thinking": {"type": "enabled"}, "reasoning_effort": eff}
        return {"thinking": {"type": "disabled" if off else "enabled"}}
    if host.endswith(("minimax.io", "minimax.cn", "minimaxi.com")) or slug.startswith(("minimax-m2", "minimax-m3")):
        if slug.startswith("minimax-m3.1"):
            return {} if off else {"reasoning_effort": eff}
        if slug.startswith("minimax-m3"):
            return {"thinking": {"type": "disabled" if off else "adaptive"}}
        return {}
    if host.endswith(("aliyuncs.com", "qwencloud.com")):
        if off:
            return {"enable_thinking": False}
        out = {"enable_thinking": True}
        if slug.startswith(("qwen3.8", "qwen4")):
            out["reasoning_effort"] = eff
        return out
    if host.endswith(("mistral.ai", "groq.com")) or slug.startswith(
        ("mistral-large-4", "mistral-medium-26", "mistral-medium-3", "gpt-oss")
    ):
        if slug.startswith(("mistral-large-4", "gpt-oss")) and not off:
            return {"reasoning_effort": eff}
        if slug.startswith(("mistral-medium-26", "mistral-medium-3")):
            return {"reasoning_effort": "none" if off else eff}
        return {}
    if "generativelanguage.googleapis.com" in host or slug.startswith(
        ("gemini-2.5", "gemini-3", "gemini-4", "o1", "o3", "o4", "gpt-5", "gpt-6", "grok-3-mini", "grok-4",
         "qwen3", "qwen4")
    ):
        if off and "generativelanguage.googleapis.com" in host:
            return {}
        return {"reasoning_effort": eff}
    return {}


def _chat_sends_reasoning(setting: Any, host: str, slug: str, items: list[dict[str, Any]]) -> tuple[bool, bool]:
    """Whether earlier reasoning is sent back, and whether tool-call turns need a placeholder."""
    fill_empty = (
        any(host.endswith(h) for h in ("deepseek.com", "moonshot.ai", "moonshot.cn", "kimi.ai", "kimi.com",
                                       "bigmodel.cn", "z.ai"))
        or bool(re.match(r"^(?:deepseek-(?:reasoner|r\d|v[4-9])|kimi-k[2-9]|glm-)", slug))
    )
    if setting in (True, "on", "true", "always"):
        return True, fill_empty
    if setting in (False, "off", "false", "never"):
        return False, False
    interleaved = (
        any(host.endswith(h) for h in _INTERLEAVED_HOSTS)
        or bool(_INTERLEAVED_RE.match(slug))
        or any(isinstance(i, dict) and i.get("reasoning_details") for i in items)
    )
    return interleaved or "openrouter.ai" in host, fill_empty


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

    image_part = "an image part"
    supports_request_trace = True

    def send(
        self,
        system: str,
        items: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        listener: Callable[[str, str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        on_request: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    @staticmethod
    def open_calls(items: list[dict[str, Any]]) -> list[str]:
        """Tool call ids in the canonical transcript that have no matching tool result."""
        answered = {item.get("tool_call_id") for item in items if item.get("role") == "tool"}
        return [
            call.get("id")
            for item in items
            if item.get("role") == "assistant"
            for call in (item.get("tool_calls") or [])
            if call.get("id") not in answered
        ]

    @staticmethod
    def pair_calls(items: list[dict[str, Any]], text: str) -> int:
        """Give calls left without a result an error result right after their assistant message."""
        missing = set(Provider.open_calls(items))
        added = 0
        i = 0
        while i < len(items):
            ids = (
                [call.get("id") for call in items[i].get("tool_calls") or []]
                if items[i].get("role") == "assistant"
                else []
            )
            new = [
                {"role": "tool", "tool_call_id": call_id, "content": text, "is_error": True}
                for call_id in ids
                if call_id in missing
            ]
            items[i + 1:i + 1] = new
            added += len(new)
            i += 1 + len(new)
        return added

    def strip_reasoning(self, items: list[dict[str, Any]]) -> int:
        """Remove reasoning/thinking data from the transcript when the API rejects it."""
        removed = 0
        kept: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                kept.append(item)
                continue
            if item.get("type") == "reasoning":
                removed += 1
                continue
            for key in ("thinking", "thinking_signature", "reasoning", "reasoning_content", "reasoning_details"):
                if key in item:
                    del item[key]
                    removed += 1
            content = item.get("content")
            if isinstance(content, list):
                kept_blocks = [
                    b for b in content
                    if not (isinstance(b, dict) and b.get("type") in {"thinking", "redacted_thinking", "reasoning"})
                ]
                if len(kept_blocks) != len(content):
                    item["content"] = kept_blocks
                    removed += len(content) - len(kept_blocks)
            kept.append(item)
        if removed:
            items[:] = kept
        return removed

    @staticmethod
    def prune_transformations(
        items: list[dict[str, Any]], entries: list[Any], keep_ids: set[str] | None = None
    ) -> int:
        """Drop reasoning items the API already removed from the request."""
        removed_ids = {
            e["id"] for e in entries
            if isinstance(e, dict) and e.get("type") == "reasoning" and e.get("action") == "removed"
            and isinstance(e.get("id"), str) and e["id"]
        }
        if keep_ids:
            removed_ids -= keep_ids
        if not removed_ids:
            return 0
        kept = [
            it for it in items
            if not (isinstance(it, dict) and it.get("type") == "reasoning" and it.get("id") in removed_ids)
        ]
        dropped = len(items) - len(kept)
        if dropped:
            items[:] = kept
        return dropped


class _BaseProvider(Provider):
    """Shared transport: streaming SSE, watchdog cancel/stall, and exponential retry."""

    supports_cache_key = True

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        api_key: str = "",
        timeout_s: float = 120.0,
        stall_s: float | None = None,
        max_retries: int | None = None,
        retry_base_s: float = 0.2,
        request_max_retries: int | None = None,
        stream_max_retries: int | None = None,
        stream_idle_timeout_ms: int | None = None,
        retry_budget_s: float | None = None,
        unbounded_connection_retries: bool = True,
        cache_keepalive_s: float = 0.0,
        settings: dict[str, Any] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.settings: dict[str, Any] = dict(settings or {})
        self.timeout_s = timeout_s
        if stall_s is None:
            stall_s = (stream_idle_timeout_ms or 300000) / 1000
        self.stall_s = stall_s
        # Legacy max_retries caps both layers when explicitly set; otherwise use FreeHand's split defaults.
        def limit(value: int | None, default: int) -> int:
            chosen = max_retries if max_retries is not None else (default if value is None else value)
            return min(100, max(0, int(chosen)))

        self.request_max_retries = limit(request_max_retries, 4)
        self.stream_max_retries = limit(stream_max_retries, 5)
        self.max_retries = max(self.request_max_retries, self.stream_max_retries)
        self.retry_base_s = retry_base_s
        self.retry_budget_s = None if retry_budget_s is None else max(0.0, float(retry_budget_s))
        self.unbounded_connection_retries = unbounded_connection_retries
        self.cache_keepalive_s = max(0.0, float(cache_keepalive_s))
        self._last_send: float | None = None
        self._last_send_started: float = 0.0
        self._last_payload: dict[str, Any] | None = None

    def _url(self) -> str:
        raise NotImplementedError

    def _headers(self) -> dict[str, str]:
        return {"Content-Type": "application/json"}

    def _payload(
        self,
        system: str,
        items: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        cache_key: str | None = None,
    ) -> dict[str, Any]:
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

    @staticmethod
    def _retry_after(exc: urllib.error.HTTPError) -> float | None:
        header = exc.headers.get("Retry-After") if exc.headers else None
        if not header:
            return None
        try:
            return max(0.0, float(header))
        except ValueError:
            return None

    @staticmethod
    def _is_connection_failure(exc: BaseException) -> bool:
        cause = getattr(exc, "reason", exc)
        return isinstance(cause, (ConnectionError, socket.gaierror)) or getattr(cause, "errno", None) in (
            errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH,
        )

    def _retry_delay(self, attempt: int) -> float:
        return min(60.0, self.retry_base_s * (2 ** min(attempt, 32)) * random.uniform(0.9, 1.1))

    def _wait_retry(
        self,
        delay: float,
        waited: float,
        reason: str,
        listener: Callable[[str, str], None] | None,
        cancel_check: Callable[[], bool] | None,
        *,
        attempt: int | None = None,
        max_attempts: int | None = None,
    ) -> float:
        if self.retry_budget_s is not None and waited + delay > self.retry_budget_s:
            raise ModelError(f"retry budget exhausted after {waited:.1f}s: {reason}") from None
        # Notify before backoff so the UI can show retry progress while waiting.
        # Anything already emitted by this attempt is now invalid; let the UI reset it.
        if listener:
            listener("retry", json.dumps({
                "reason": reason,
                "attempt": attempt,
                "max": max_attempts,
                "wait_s": round(delay, 1),
            }, ensure_ascii=False))
        self._wait_backoff(delay, cancel_check)
        return waited + delay

    def send(
        self,
        system: str,
        items: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        listener: Callable[[str, str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        cache_key: str | None = None,
        on_request: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        payload = self._payload(system, items, tools, cache_key)
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self._url(), data=body, headers=self._headers(), method="POST")
        waited = 0.0
        stream_attempt = 0
        local_host = (urllib.parse.urlparse(self.base_url).hostname or "").lower() in {
            "127.0.0.1", "localhost", "::1"
        }
        while True:
            if cancel_check and cancel_check():
                raise StreamCancelled("model request cancelled")
            request_attempt = 0
            connection_attempt = 0
            while True:
                if cancel_check and cancel_check():
                    raise StreamCancelled("model request cancelled")
                started = time.monotonic()
                guard: dict[str, Any] = {"last": started, "reason": None, "cancel": cancel_check}
                self._last_send = started
                self._last_send_started = started
                self._last_payload = copy.deepcopy(payload)
                if on_request is not None:
                    try:
                        on_request(payload)
                    except Exception:
                        pass  # tracing must never break a model call
                stream_started = False
                retry_after: float | None = None
                connection_failure = False
                try:
                    with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                        stream_started = True
                        with self._watchdog(resp, guard):
                            if "text/event-stream" in resp.headers.get("Content-Type", ""):
                                return self._digest_stream(self._iter_lines(resp, guard), listener)
                            return self._digest_json(self._read_all(resp, guard), listener)
                except StreamCancelled:
                    raise
                except urllib.error.HTTPError as exc:
                    self._raise_if_cancelled(guard)
                    try:
                        raw = exc.read().decode("utf-8", errors="replace")
                    except (OSError, http.client.HTTPException):
                        raw = ""
                    retry_after = self._retry_after(exc)
                    error = ModelError(
                        f"HTTP {exc.code} {exc.reason}",
                        status=exc.code,
                        retryable=self._is_retryable_status(exc.code),
                        body=raw,
                    )
                except (urllib.error.URLError, TimeoutError, OSError, ValueError, AttributeError,
                        http.client.HTTPException) as exc:
                    self._raise_if_cancelled(guard)
                    connection_failure = self._is_connection_failure(exc)
                    error = ModelError(f"model request failed: {exc}", retryable=True)
                except ModelError as exc:
                    self._raise_if_cancelled(guard)
                    error = exc

                # A broken stream (stall, truncated SSE, invalid tool args) belongs to the stream layer.
                if stream_started and error.retryable and error.status is None:
                    break
                if not error.retryable:
                    raise error from None
                local_refused = connection_failure and local_host
                unbounded = (
                    connection_failure
                    and self.unbounded_connection_retries
                    and self.retry_budget_s is None
                    and not local_refused
                )
                if local_refused and connection_attempt >= 2:
                    raise error from None
                if not unbounded and request_attempt >= self.request_max_retries:
                    raise error from None
                delay = (
                    retry_after if retry_after is not None else
                    (min(60.0, 5.0 * 2 ** min(connection_attempt, 4)) if unbounded
                     else self._retry_delay(request_attempt))
                )
                waited = self._wait_retry(
                    delay, waited, str(error), listener, cancel_check,
                    attempt=request_attempt + 1,
                    max_attempts=None if unbounded else self.request_max_retries + 1,
                )
                request_attempt += 1
                connection_attempt += 1

            if stream_attempt >= self.stream_max_retries:
                raise error from None
            waited = self._wait_retry(
                self._retry_delay(stream_attempt), waited, str(error), listener, cancel_check,
                attempt=stream_attempt + 1,
                max_attempts=self.stream_max_retries + 1,
            )
            stream_attempt += 1


class ChatCompletionsProvider(_BaseProvider):
    """OpenAI-compatible /chat/completions, streaming SSE and retrying transient failures."""

    image_part = "an image_url part"

    def _url(self) -> str:
        return f"{self.base_url}/chat/completions"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _payload(
        self,
        system: str,
        items: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        cache_key: str | None = None,
    ) -> dict[str, Any]:
        settings = self.settings
        host, _raw, slug = _chat_target(self.base_url, self.model)
        send_reasoning, fill_empty = _chat_sends_reasoning(settings.get("send_reasoning", "auto"), host, slug, items)
        keep_reasoning = bool(settings.get("keep_reasoning_items", True))
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for item in items:
            wire = to_chat([item])[0]
            if wire.get("role") == "assistant":
                if not send_reasoning or not keep_reasoning:
                    for key in ("reasoning_content", "reasoning", "reasoning_details"):
                        wire.pop(key, None)
                elif item.get("thinking"):
                    wire["reasoning_content"] = str(item["thinking"])
                if send_reasoning and fill_empty and wire.get("tool_calls") and "reasoning_content" not in wire:
                    wire["reasoning_content"] = str(item.get("thinking") or "")
                if wire.get("content") is None:
                    wire["content"] = ""
            messages.append(wire)
        payload: dict[str, Any] = {
            "model": _deployment(self.model, settings.get("accounts")),
            "messages": messages,
            "tools": tools,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if settings.get("max_output_tokens"):
            key = "max_completion_tokens" if slug.startswith(("o1", "o3", "o4", "gpt-5", "gpt-6")) else "max_tokens"
            payload[key] = int(settings["max_output_tokens"])
        payload.update(_chat_effort(settings.get("reasoning_effort"), host, slug))
        if settings.get("service_tier") is not None:
            payload["service_tier"] = settings["service_tier"]
        if settings.get("prompt_cache_key", True) and cache_key:
            payload["prompt_cache_key"] = cache_key
        payload.update(settings.get("request_extra") or {})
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
        reasoning = message.get("reasoning_content") or message.get("reasoning")
        if listener and isinstance(content, str) and content:
            listener("text", content)
        if listener and isinstance(reasoning, str) and reasoning:
            listener("thinking", reasoning)
        tool_calls = [self._parse_tool_call(item) for item in message.get("tool_calls") or []]
        assistant: dict[str, Any] = {"role": "assistant", "content": content, "tool_calls": tool_calls}
        if isinstance(reasoning, str) and reasoning:
            assistant["thinking"] = reasoning
        result: dict[str, Any] = {
            "assistant": assistant,
            "usage": data.get("usage") or {},
        }
        if data.get("input_transformations"):
            result["input_transformations"] = data["input_transformations"]
        return result

    def _digest_stream(
        self,
        lines: Iterable[bytes],
        listener: Callable[[str, str], None] | None,
    ) -> dict[str, Any]:
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        saw_done = False
        finish_reason: str | None = None
        transformations: Any = None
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
            if data.get("input_transformations"):
                transformations = data["input_transformations"]
            for choice in data.get("choices") or []:
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
                delta = choice.get("delta") or {}
                piece = delta.get("content")
                if isinstance(piece, str) and piece:
                    text_parts.append(piece)
                    if listener:
                        listener("text", piece)
                reason = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(reason, str) and reason:
                    reasoning_parts.append(reason)
                    if listener:
                        listener("thinking", reason)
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
        assistant: dict[str, Any] = {
            "role": "assistant", "content": "".join(text_parts) or None, "tool_calls": tool_calls,
        }
        if reasoning_parts:
            assistant["thinking"] = "".join(reasoning_parts)
        result: dict[str, Any] = {
            "assistant": assistant,
            "usage": usage,
        }
        if transformations:
            result["input_transformations"] = transformations
        return result


class AnthropicProvider(_BaseProvider):
    """Anthropic Messages API: content_block_* events normalised to the same assistant item."""

    image_part = "an image block"

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        max_tokens: int = 128000,
        cache_keepalive_s: float = 0.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(base_url, model, cache_keepalive_s=cache_keepalive_s, **kwargs)
        self.max_tokens = max_tokens

    def keepalive(self, wire: dict[str, Any], *, timeout_s: float = 30.0) -> dict[str, Any]:
        """Send a zero-output request with the exact cached prefix; return its usage."""
        # Never fall back to a streamed request: a keepalive must not generate a reply.
        payload = copy.deepcopy(wire)
        payload["max_tokens"] = 0
        payload["stream"] = False
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self._url(), data=body, headers=self._headers(), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=min(self.timeout_s, timeout_s)) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read().decode("utf-8", errors="replace")
            except (OSError, http.client.HTTPException):
                raw = ""
            raise ModelError(f"HTTP {exc.code} {exc.reason}", status=exc.code, body=raw) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
            raise ModelError(f"cache keepalive failed: {exc}", retryable=True) from exc
        if data.get("type") == "error":
            err = data.get("error") or {}
            raise ModelError(err.get("message") or "anthropic error", body=json.dumps(err))
        return self._usage(data.get("usage") or {})

    def _url(self) -> str:
        return f"{self.base_url}/messages" if self.base_url.endswith("/v1") else f"{self.base_url}/v1/messages"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "anthropic-version": "2023-06-01"}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        return headers

    def _payload(
        self,
        system: str,
        items: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        cache_key: str | None = None,
    ) -> dict[str, Any]:
        settings = self.settings
        old = self.model.lower().startswith(
            ("claude-haiku-4-5", "claude-sonnet-4-5", "claude-opus-4-5", "claude-opus-4-1",
             "claude-opus-4-0", "claude-sonnet-4-0", "claude-3")
        )
        max_tokens = int(settings.get("max_output_tokens") or self.max_tokens)
        payload: dict[str, Any] = {
            "model": _deployment(self.model, settings.get("accounts")),
            "max_tokens": max_tokens,
            "system": system,
            "stream": True,
            "messages": to_anthropic(items),
        }
        effort = str(settings.get("reasoning_effort") or "medium")
        if not old:
            if effort in ("none", "off"):
                payload["thinking"] = {"type": "disabled"}
            else:
                thinking: dict[str, Any] = {"type": "adaptive"}
                if settings.get("reasoning_summary"):
                    thinking["display"] = "summarized"
                payload["thinking"] = thinking
                payload["output_config"] = {"effort": effort}
        if not settings.get("parallel_tool_calls", True):
            payload["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}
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
        payload.update(settings.get("request_extra") or {})
        return payload

    @staticmethod
    def _usage(usage: dict[str, Any]) -> dict[str, Any]:
        return {
            "prompt_tokens": usage.get("input_tokens", 0),
            "completion_tokens": usage.get("output_tokens", 0),
            "cached_tokens": usage.get("cache_read_input_tokens", 0),
            "cache_write_tokens": usage.get("cache_creation_input_tokens", 0),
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
        thinking_parts: list[str] = []
        calls: list[dict[str, Any]] = []
        for block in data.get("content") or []:
            if block.get("type") == "text":
                piece = block.get("text") or ""
                text_parts.append(piece)
                if listener and piece:
                    listener("text", piece)
            elif block.get("type") == "thinking":
                piece = block.get("thinking") or ""
                thinking_parts.append(piece)
                if listener and piece:
                    listener("thinking", piece)
            elif block.get("type") == "tool_use":
                arguments = block.get("input") or {}
                if not isinstance(arguments, dict):
                    raise ModelError("tool arguments must be a JSON object")
                calls.append({"id": block.get("id", ""), "name": block.get("name", ""), "arguments": arguments})
        assistant: dict[str, Any] = {
            "role": "assistant",
            "content": "".join(text_parts) or None,
            "tool_calls": calls,
        }
        if thinking_parts:
            assistant["thinking"] = "".join(thinking_parts)
        result: dict[str, Any] = {"assistant": assistant, "usage": self._usage(data.get("usage") or {})}
        if data.get("input_transformations"):
            result["input_transformations"] = data["input_transformations"]
        return result

    def _digest_stream(
        self,
        lines: Iterable[bytes],
        listener: Callable[[str, str], None] | None,
    ) -> dict[str, Any]:
        blocks: dict[int, dict[str, Any]] = {}
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        usage: dict[str, Any] = {}
        saw_stop = False
        transformations: Any = None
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
                message = data.get("message") or {}
                usage.update(message.get("usage") or {})
                if message.get("input_transformations"):
                    transformations = message["input_transformations"]
            elif etype == "content_block_start":
                index = int(data.get("index") or 0)
                block = data.get("content_block") or {}
                btype = block.get("type")
                if btype == "text":
                    blocks[index] = {"type": "text", "text": block.get("text") or ""}
                elif btype == "thinking":
                    blocks[index] = {"type": "thinking", "text": block.get("thinking") or "", "signature": ""}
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
                elif delta.get("type") == "thinking_delta":
                    piece = delta.get("thinking") or ""
                    block["text"] = str(block.get("text") or "") + piece
                    thinking_parts.append(piece)
                    if listener and piece:
                        listener("thinking", piece)
                elif delta.get("type") == "signature_delta":
                    block["signature"] = str(block.get("signature") or "") + (delta.get("signature") or "")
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
        assistant: dict[str, Any] = {
            "role": "assistant",
            "content": "".join(text_parts) or None,
            "tool_calls": calls,
        }
        if thinking_parts:
            assistant["thinking"] = "".join(thinking_parts)
        for block in blocks.values():
            if block.get("type") == "thinking" and block.get("signature"):
                assistant["thinking_signature"] = str(block["signature"])
                break
        result: dict[str, Any] = {"assistant": assistant, "usage": self._usage(usage)}
        if transformations:
            result["input_transformations"] = transformations
        return result


PROVIDERS = {"chat": ChatCompletionsProvider, "anthropic": AnthropicProvider}
DEFAULT_BASE_URLS = {
    "chat": "https://api.deepseek.com",
    "anthropic": "https://api.anthropic.com",
}


def get_provider(name: str) -> type[Provider]:
    """Select a provider class by config name."""
    try:
        return PROVIDERS[name]
    except KeyError as exc:
        raise ValueError(f"unknown provider: {name!r}; expected one of {sorted(PROVIDERS)}") from exc

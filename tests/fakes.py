"""Scripted local HTTP model server shared by offline tests."""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable


class SseResponse:
    """Queued scripted SSE event payloads, optionally truncated mid-stream."""

    def __init__(self, chunks: list[str], *, done: bool = True) -> None:
        self.chunks = chunks
        self.done = done

    def body(self) -> bytes:
        text = "".join(f"data: {chunk}\n\n" for chunk in self.chunks)
        if self.done:
            text += "data: [DONE]\n\n"
        return text.encode("utf-8")


class SlowSseResponse:
    """Scripted SSE chunks that stall after the first chunk or hold until the client leaves."""

    def __init__(self, chunks: list[str], *, stall_s: float = 0.0, hold: bool = False) -> None:
        self.chunks = chunks
        self.stall_s = stall_s
        self.hold = hold


class FakeModelServer:
    """Serves queued chat-completion responses without touching any real API."""

    def __init__(self, responses: list[Any] | None = None) -> None:
        self.responses = list(responses or [])
        self.requests: list[dict[str, Any]] = []
        self.paths: list[str] = []
        self.headers_list: list[dict[str, Any]] = []
        self.authorizations: list[str] = []
        self.on_request: Callable[[int, dict[str, Any]], None] | None = None
        self.status_for_request: Callable[[int, dict[str, Any]], int] | None = None
        self.rejection_body = "scripted API rejection"
        self.stop_hold = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                outer.requests.append(payload)
                outer.paths.append(self.path)
                outer.headers_list.append(dict(self.headers))
                outer.authorizations.append(self.headers.get("Authorization", ""))
                if outer.on_request:
                    outer.on_request(len(outer.requests), payload)
                forced = outer.status_for_request(len(outer.requests), payload) if outer.status_for_request else 200
                if forced != 200:
                    body = json.dumps({"error": outer.rejection_body}).encode("utf-8")
                    content_type = "application/json"
                    self.send_response(forced)
                elif outer.responses:
                    response = outer.responses.pop(0)
                    if isinstance(response, SlowSseResponse):
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-cache")
                        self.end_headers()
                        for index, chunk in enumerate(response.chunks):
                            self.wfile.write(f"data: {chunk}\n\n".encode("utf-8"))
                            self.wfile.flush()
                            if response.stall_s and index == 0:
                                time.sleep(response.stall_s)
                        if response.hold:
                            self.connection.settimeout(0.2)
                            while not outer.stop_hold.is_set():
                                try:
                                    if not self.connection.recv(1):
                                        break
                                except socket.timeout:
                                    continue
                        return
                    if isinstance(response, SseResponse):
                        body = response.body()
                        content_type = "text/event-stream"
                    else:
                        body = json.dumps(response).encode("utf-8")
                        content_type = "application/json"
                    self.send_response(200)
                else:
                    body = json.dumps({"error": "no scripted response left"}).encode("utf-8")
                    content_type = "application/json"
                    self.send_response(500)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.stop_hold.set()
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2)


def tool_call_response(command: str, *, name: str = "bash", timeout_s: Any = None, call_id: str = "call_1"):
    args: dict[str, Any] = {"command": command}
    if timeout_s is not None:
        args["timeout_s"] = timeout_s
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ],
                }
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }


def text_response(text: str):
    return {
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 10,
            "prompt_tokens_details": {"cached_tokens": 40},
        },
    }


def sse_chunks(*payloads: dict[str, Any], done: bool = True) -> SseResponse:
    return SseResponse([json.dumps(payload) for payload in payloads], done=done)


def anthropic_sse(events: list[dict[str, Any]]) -> SseResponse:
    return sse_chunks(*events, done=False)


def sse_text_chunks(text: str, *, parts: int = 2, usage: dict[str, Any] | None = None) -> SseResponse:
    step = max(1, len(text) // parts)
    chunks = [{"choices": [{"delta": {"content": text[i:i + step]}}]} for i in range(0, len(text), step)]
    final: dict[str, Any] = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
    if usage:
        final["usage"] = usage
    return sse_chunks(*chunks, final)


def sse_tool_chunks(command: str, *, call_id: str = "call_1", pieces: int = 3) -> SseResponse:
    args = json.dumps({"command": command})
    step = max(1, len(args) // pieces)
    chunks = [
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "type": "function",
                                "function": {"name": "bash", "arguments": ""},
                            }
                        ]
                    }
                }
            ]
        }
    ]
    for i in range(0, len(args), step):
        chunks.append(
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": args[i:i + step]}}]}}]}
        )
    chunks.append({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
    return sse_chunks(*chunks)

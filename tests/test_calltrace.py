"""Offline tests for calltrace recording and Anthropic prompt-cache keepalive."""

from __future__ import annotations

import json

from fakes import FakeModelServer, SseResponse, anthropic_sse, text_response, tool_call_response
from myhand.runtime.agent import Agent
from myhand.runtime.providers import AnthropicProvider, ChatCompletionsProvider


def anthropic_text(text: str) -> SseResponse:
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 50}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    return anthropic_sse(events)


def anthropic_tool_call(command: str, *, cached: int = 1000, written: int = 0) -> SseResponse:
    import json

    args = json.dumps({"command": command})
    events = [
        {
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": cached,
                    "cache_creation_input_tokens": written,
                }
            },
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "id": "toolu_1", "name": "bash", "input": {}},
        },
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": args}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 10}},
        {"type": "message_stop"},
    ]
    return anthropic_sse(events)


def test_trace_records_model_calls_without_credentials_or_content(tmp_path):
    server = FakeModelServer([tool_call_response("echo hi"), text_response("secret task answer")])
    try:
        provider = ChatCompletionsProvider(
            server.url, "fake-model", api_key="sk-top-secret", max_retries=2, retry_base_s=0.01
        )
        agent = Agent(tmp_path / "session", provider)
        assert agent.run("secret task answer")[0] == "done"

        raw = agent.trace.path.read_text(encoding="utf-8")
        assert "sk-top-secret" not in raw
        assert "secret task answer" not in raw
        rows = [json.loads(line) for line in raw.splitlines()]
        assert len(rows) == 2
        assert [row["kind"] for row in rows] == ["model_call", "model_call"]
        assert all(row["status"] == "ok" and row["attempts"] == 1 for row in rows)
        assert rows[0]["turn"] == 1 and rows[1]["turn"] == 2
        assert rows[0]["usage"]["prompt_tokens"] == 100
        assert rows[1]["usage"]["cached_tokens"] == 40
        assert agent.trace.read(1)[0] == rows[-1]
    finally:
        server.close()


def test_trace_records_retries_and_errors(tmp_path):
    server = FakeModelServer([text_response("ok")])
    server.status_for_request = lambda n, payload: 500 if n == 1 else 200
    try:
        agent = Agent(tmp_path / "session", ChatCompletionsProvider(server.url, "m", max_retries=1, retry_base_s=0.01))
        assert agent.run("ping")[0] == "done"
        rows = agent.trace.read()
        assert len(rows) == 1
        assert rows[0]["status"] == "ok" and rows[0]["attempts"] == 2
    finally:
        server.close()

    bad = FakeModelServer([])
    bad.status_for_request = lambda n, payload: 401
    try:
        agent = Agent(tmp_path / "err", ChatCompletionsProvider(bad.url, "m", max_retries=1))
        assert agent.run("ping")[0] == "error"
        rows = agent.trace.read()
        assert len(rows) == 1
        assert rows[0]["status"] == "error" and rows[0]["attempts"] == 1
        assert "401" in rows[0]["error"]
    finally:
        bad.close()


def test_anthropic_cache_keepalive_refreshes_during_bash(tmp_path):
    ping = {"type": "message", "content": [], "usage": {"input_tokens": 100, "cache_read_input_tokens": 1000}}
    server = FakeModelServer([anthropic_tool_call("sleep 0.3"), ping, anthropic_text("ok")])
    try:
        provider = AnthropicProvider(server.url, "claude-test", cache_keepalive_s=0.05, max_retries=0)
        agent = Agent(
            tmp_path / "session",
            provider,
            cache_keepalive_s=0.05,
            cache_keepalive_max=1,
            pricing={"input": 3.0, "cached": 0.5, "output": 15.0},
        )
        assert agent.run("ping")[0] == "done"

        assert len(server.requests) == 3
        assert server.requests[0]["stream"] is True and server.requests[0]["max_tokens"] == 128000
        assert server.requests[1]["stream"] is False and server.requests[1]["max_tokens"] == 0
        assert server.requests[1]["system"] == server.requests[0]["system"]
        assert server.requests[2]["stream"] is True
        assert agent.meta["cache_keepalives"] == 1
        assert any(
            row["kind"] == "cache_keepalive" and row["ok"] and row["hit"]
            for row in agent.journal.read()
        )
        assert [row["kind"] for row in agent.trace.read()] == ["model_call", "model_call"]
    finally:
        server.close()


def test_anthropic_no_keepalive_when_not_profitable(tmp_path):
    server = FakeModelServer([anthropic_tool_call("sleep 0.2"), anthropic_text("ok")])
    try:
        provider = AnthropicProvider(server.url, "claude-test", cache_keepalive_s=0.05, max_retries=0)
        agent = Agent(
            tmp_path / "session",
            provider,
            cache_keepalive_s=0.05,
            pricing={"input": 3.0, "cached": 3.0, "output": 15.0},
        )
        assert agent.run("ping")[0] == "done"
        assert len(server.requests) == 2
        assert all(req["stream"] is True for req in server.requests)
        assert agent.meta["cache_keepalives"] == 0
    finally:
        server.close()


def test_anthropic_no_keepalive_without_cached_tokens(tmp_path):
    server = FakeModelServer([anthropic_tool_call("sleep 0.2", cached=0), anthropic_text("ok")])
    try:
        provider = AnthropicProvider(server.url, "claude-test", cache_keepalive_s=0.05, max_retries=0)
        agent = Agent(
            tmp_path / "session",
            provider,
            cache_keepalive_s=0.05,
            pricing={"input": 3.0, "cached": 0.5, "output": 15.0},
        )
        assert agent.run("ping")[0] == "done"
        assert len(server.requests) == 2
        assert agent.meta["cache_keepalives"] == 0
    finally:
        server.close()

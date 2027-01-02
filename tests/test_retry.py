"""Offline tests for transient HTTP/stream retries."""

from __future__ import annotations

import json
from typing import Any

from fakes import FakeModelServer, sse_chunks, sse_text_chunks, text_response
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider


def make_agent(server: FakeModelServer, tmp_path: Any, **kwargs) -> Agent:
    provider = ChatCompletionsProvider(
        server.url, "fake-model", max_retries=kwargs.pop("max_retries", 2), retry_base_s=0.01
    )
    return Agent(tmp_path / "session", provider)


def test_retries_429_then_succeeds(tmp_path):
    server = FakeModelServer([text_response("ok")])
    server.status_for_request = lambda n, payload: 429 if n == 1 else 200
    try:
        agent = make_agent(server, tmp_path)
        status, reply = agent.run("ping")

        assert status == "done"
        assert reply == "ok"
        assert len(server.requests) == 2
        assert agent.meta["model_calls"] == 1
        assert agent.meta["rollbacks"] == 0
    finally:
        server.close()


def test_retries_5xx_then_succeeds(tmp_path):
    server = FakeModelServer([text_response("ok")])
    server.status_for_request = lambda n, payload: 503 if n <= 2 else 200
    try:
        agent = make_agent(server, tmp_path)
        status, reply = agent.run("ping")

        assert status == "done"
        assert reply == "ok"
        assert len(server.requests) == 3
    finally:
        server.close()


def test_retries_incomplete_stream_without_writing_partial(tmp_path):
    partial = sse_chunks({"choices": [{"delta": {"content": "part"}}]}, done=False)
    server = FakeModelServer([partial, sse_text_chunks("ok")])
    try:
        agent = make_agent(server, tmp_path, max_retries=1)
        status, reply = agent.run("ping")

        assert status == "done"
        assert reply == "ok"
        assert len(server.requests) == 2
        items = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert items[-2]["content"] == "ok"
    finally:
        server.close()


def test_partial_stream_retry_notifies_observer_to_reset_display(tmp_path):
    events: list[tuple[str, dict[str, Any]]] = []
    partial = sse_chunks({"choices": [{"delta": {"content": "HALF"}}]}, done=False)
    server = FakeModelServer([partial, sse_text_chunks("ok")])
    try:
        agent = make_agent(server, tmp_path, max_retries=1)
        agent.observer = lambda event, data: events.append((event, data))
        status, reply = agent.run("ping")

        assert status == "done"
        assert reply == "ok"
        kinds = [event for event, _ in events]
        assert kinds[:2] == ["text", "retry"]
        retry = next(data for event, data in events if event == "retry")
        assert "stream ended" in retry["reason"]
        after_retry = "".join(
            data["delta"] for event, data in events[kinds.index("retry") + 1 :] if event == "text"
        )
        assert after_retry == "ok"
    finally:
        server.close()


def test_retry_event_reports_attempt_progress(tmp_path):
    events: list[tuple[str, dict[str, Any]]] = []
    partial = sse_chunks({"choices": [{"delta": {"content": "HALF"}}]}, done=False)
    server = FakeModelServer([partial, sse_text_chunks("ok")])
    try:
        agent = make_agent(server, tmp_path, max_retries=1)
        agent.observer = lambda event, data: events.append((event, data))
        assert agent.run("ping")[0] == "done"
        retry = next(data for event, data in events if event == "retry")
        assert "stream ended" in retry["reason"]
        assert retry["attempt"] == 1
        assert retry["max"] == 2
        assert retry["wait_s"] >= 0
    finally:
        server.close()


def test_streaming_thinking_is_forwarded_to_observer(tmp_path):
    events: list[tuple[str, dict[str, Any]]] = []
    chunks = sse_chunks(
        {"choices": [{"delta": {"reasoning_content": "think "}}]},
        {"choices": [{"delta": {"reasoning_content": "deeper", "content": "answer"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    )
    server = FakeModelServer([chunks])
    try:
        agent = make_agent(server, tmp_path)
        agent.observer = lambda event, data: events.append((event, data))
        assert agent.run("ping") == ("done", "answer")
        assert "".join(d["delta"] for e, d in events if e == "thinking") == "think deeper"
        assert "".join(d["delta"] for e, d in events if e == "text") == "answer"
        assert agent.items[-2]["thinking"] == "think deeper"
    finally:
        server.close()


def test_auth_error_is_not_retried(tmp_path):
    server = FakeModelServer([text_response("never used")])
    server.status_for_request = lambda n, payload: 401
    try:
        agent = make_agent(server, tmp_path)
        status, message = agent.run("ping")

        assert status == "error"
        assert "401" in message
        assert len(server.requests) == 1
    finally:
        server.close()


def test_gives_up_after_max_retries(tmp_path):
    server = FakeModelServer([text_response("never used")])
    server.status_for_request = lambda n, payload: 500
    try:
        agent = make_agent(server, tmp_path, max_retries=2)
        status, message = agent.run("ping")

        assert status == "error"
        assert "500" in message
        assert len(server.requests) == 3
    finally:
        server.close()

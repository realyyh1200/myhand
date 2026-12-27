"""Offline tests for fallback compaction on context overflow."""

from __future__ import annotations

from typing import Any

from fakes import FakeModelServer, text_response
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider


def make_agent(server: FakeModelServer, tmp_path: Any, observer: Any = None) -> Agent:
    provider = ChatCompletionsProvider(server.url, "fake-model", max_retries=0)
    return Agent(tmp_path / "session", provider, observer=observer)


def bootstrap(tmp_path: Any) -> None:
    server = FakeModelServer([text_response("a long earlier reply")])
    try:
        assert make_agent(server, tmp_path).run("first task")[0] == "done"
    finally:
        server.close()


def test_context_overflow_triggers_fallback_compaction(tmp_path):
    events: list[Any] = []
    bootstrap(tmp_path)
    server = FakeModelServer([text_response("SUMMARY OF EARLIER WORK"), text_response("done")])
    server.rejection_body = "This model's maximum context length is 8192 tokens; reduce the length"
    server.status_for_request = lambda n, payload: 400 if n == 1 else 200
    try:
        agent = make_agent(server, tmp_path, observer=lambda e, d: events.append((e, d)))
        status, reply = agent.run("next task")

        assert status == "done"
        assert reply == "done"
        assert agent.meta["compactions"] == 1
        assert agent.meta["rollbacks"] == 0
        assert any(e == "compaction" for e, _ in events)
        assert len(server.requests) == 3
        assert "tools" not in server.requests[1]
        final_messages = server.requests[2]["messages"]
        assert any("SUMMARY OF EARLIER WORK" in str(m.get("content")) for m in final_messages)
        assert all("a long earlier reply" not in str(m.get("content")) for m in final_messages)
    finally:
        server.close()


def test_non_overflow_400_does_not_compact(tmp_path):
    server = FakeModelServer([text_response("unused")])
    server.rejection_body = "invalid tool parameters"
    server.status_for_request = lambda n, payload: 400
    try:
        agent = make_agent(server, tmp_path)
        status, _ = agent.run("first task")

        assert status == "error"
        assert agent.meta["compactions"] == 0
        assert len(server.requests) == 1
    finally:
        server.close()


def test_compaction_failure_returns_error(tmp_path):
    bootstrap(tmp_path)
    server = FakeModelServer([text_response("unused")])
    server.rejection_body = "maximum context length exceeded"
    server.status_for_request = lambda n, payload: 400
    try:
        agent = make_agent(server, tmp_path)
        status, _ = agent.run("next task")

        assert status == "error"
        assert agent.meta["compactions"] == 0
        assert len(server.requests) == 2
    finally:
        server.close()

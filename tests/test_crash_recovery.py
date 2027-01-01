"""Offline tests for resuming a session after a crash or broken transcript."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fakes import FakeModelServer, text_response
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider


def make_agent(server: FakeModelServer, tmp_path: Any, observer: Any = None) -> Agent:
    provider = ChatCompletionsProvider(server.url, "fake-model", max_retries=0)
    return Agent(tmp_path / "session", provider, observer=observer)


def bootstrap_session(tmp_path: Any) -> Path:
    server = FakeModelServer([text_response("first")])
    try:
        agent = make_agent(server, tmp_path)
        assert agent.run("first")[0] == "done"
        return agent.session
    finally:
        server.close()


def test_invalid_transcript_on_resume_restores_last_good(tmp_path):
    events: list[Any] = []
    session = bootstrap_session(tmp_path)
    (session / "transcript.json").write_text("{broken", encoding="utf-8")

    server = FakeModelServer([text_response("resumed")])
    try:
        agent = make_agent(server, tmp_path, observer=lambda e, d: events.append((e, d)))
        status, reply = agent.run("")

        assert status == "done"
        assert reply == "resumed"
        assert agent.meta["crashes"] == 1
        assert agent.meta["rollbacks"] >= 1
        assert "invalid transcript" in (session / ".state" / "last_error.txt").read_text(encoding="utf-8")
        assert any(e == "crash_recovery" for e, _ in events)
        assert any("first" in str(m.get("content")) for m in server.requests[0]["messages"])
        restored = json.loads((session / "transcript.json").read_text(encoding="utf-8"))
        assert restored[0] == {"role": "user", "content": "first", "origin": "user"}
    finally:
        server.close()


def test_missing_transcript_restores_last_good(tmp_path):
    session = bootstrap_session(tmp_path)
    (session / "transcript.json").unlink()

    server = FakeModelServer([text_response("back")])
    try:
        agent = make_agent(server, tmp_path)
        status, reply = agent.run("")

        assert status == "done"
        assert reply == "back"
        assert agent.meta["crashes"] == 1
        assert "missing transcript" in (session / ".state" / "last_error.txt").read_text(encoding="utf-8")
    finally:
        server.close()


def test_normal_resume_keeps_history_without_crash_count(tmp_path):
    bootstrap_session(tmp_path)

    server = FakeModelServer([text_response("second")])
    try:
        agent = make_agent(server, tmp_path)
        status, reply = agent.run("next")

        assert status == "done"
        assert reply == "second"
        assert agent.meta["crashes"] == 0
        assert agent.meta["rollbacks"] == 0
        messages = server.requests[0]["messages"]
        assert any("first" in str(m.get("content")) for m in messages)
        assert any("next" in str(m.get("content")) for m in messages)
        assert any(m.get("role") == "assistant" and "first" in (m.get("content") or "") for m in messages)
    finally:
        server.close()

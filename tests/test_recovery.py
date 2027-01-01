"""Offline tests for last_good snapshots and rollback."""

from __future__ import annotations

import json
from typing import Any

from fakes import FakeModelServer, text_response, tool_call_response
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider


def make_agent(server: FakeModelServer, tmp_path: Any, observer: Any = None) -> Agent:
    provider = ChatCompletionsProvider(server.url, "fake-model")
    return Agent(tmp_path / "session", provider, observer=observer)


def test_invalid_transcript_edit_rolls_back_to_last_good(tmp_path):
    events: list[Any] = []
    server = FakeModelServer([tool_call_response("echo hi"), text_response("done")])
    try:
        agent = make_agent(server, tmp_path, observer=lambda e, d: events.append((e, d)))
        # Simulate the model corrupting its own context via bash during the first turn.
        server.on_request = lambda n, payload: (
            agent.transcript_path.write_text("{bad json", encoding="utf-8") if n == 1 else None
        )

        status, reply = agent.run("say hi")

        assert status == "done"
        assert reply == "done"
        assert agent.meta["rollbacks"] == 1
        assert any(e == "rollback" for e, _ in events)
        items = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert [item["role"] for item in items[:2]] == ["user", "harness"]
        assert items[-2]["content"] == "done"
        saved = json.loads(agent.last_good_path.read_text(encoding="utf-8"))
        assert saved[0] == {"role": "user", "content": "say hi", "origin": "user"}
        assert saved[1]["role"] == "harness"
    finally:
        server.close()


def test_api_rejection_of_edited_history_rolls_back(tmp_path):
    server = FakeModelServer([text_response("first"), text_response("done")])
    try:
        agent = make_agent(server, tmp_path)
        assert agent.run("first")[0] == "done"

        items = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        items.insert(1, {"role": "user", "content": "BAD EDIT"})
        agent.transcript_path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        server.status_for_request = lambda n, payload: 400 if n == 2 else 200

        status, reply = agent.run("continue")

        assert status == "done"
        assert reply == "done"
        assert agent.meta["rollbacks"] == 1
        assert any("BAD EDIT" in str(msg.get("content")) for msg in server.requests[1]["messages"])
        assert all("BAD EDIT" not in str(msg.get("content")) for msg in server.requests[2]["messages"])
        assert all("continue" not in str(msg.get("content")) for msg in server.requests[2]["messages"])
        restored = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert restored[0] == {"role": "user", "content": "first", "origin": "user"}
    finally:
        server.close()


def test_plain_api_error_does_not_roll_back(tmp_path):
    server = FakeModelServer([text_response("first")])
    try:
        agent = make_agent(server, tmp_path)
        assert agent.run("first")[0] == "done"

        status, _ = agent.run("second")

        assert status == "error"
        assert agent.meta["rollbacks"] == 0
    finally:
        server.close()

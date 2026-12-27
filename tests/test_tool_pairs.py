"""Offline tests for tool_call / tool_result pairing repair."""

from __future__ import annotations

import json
from typing import Any

from fakes import FakeModelServer, text_response
from myhand.runtime.agent import Agent, repair_tool_pairs
from myhand.runtime.providers import ChatCompletionsProvider


def make_agent(server: FakeModelServer, tmp_path: Any, observer: Any = None) -> Agent:
    provider = ChatCompletionsProvider(server.url, "fake-model", max_retries=0)
    return Agent(tmp_path / "session", provider, observer=observer)


def test_repair_tool_pairs_drops_orphan_calls_and_results():
    items = [
        {"role": "user", "content": "task"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "name": "bash", "arguments": {"command": "echo ok"}},
                {"id": "orphan_call", "name": "bash", "arguments": {"command": "echo bad"}},
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "ok [exit 0]"},
        {"role": "tool", "tool_call_id": "orphan_result", "content": "stray"},
        {"role": "harness", "content": "[harness] turn 1"},
    ]

    repaired, removed = repair_tool_pairs(items)

    # One orphan tool result and one orphan tool call were dropped.
    assert removed == 2
    assert [item["role"] for item in repaired] == ["user", "assistant", "tool", "harness"]
    assert [call["id"] for call in repaired[1]["tool_calls"]] == ["c1"]
    assert repaired[2]["tool_call_id"] == "c1"
    assert len(items[1]["tool_calls"]) == 2


def test_startup_repairs_resumed_transcript(tmp_path):
    events: list[Any] = []
    session = tmp_path / "session"
    session.mkdir(parents=True)
    corrupt = [
        {"role": "user", "content": "task"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "orphan", "name": "bash", "arguments": {"command": "echo hi"}}],
        },
    ]
    (session / "transcript.json").write_text(json.dumps(corrupt), encoding="utf-8")

    server = FakeModelServer([text_response("done")])
    try:
        agent = make_agent(server, tmp_path, observer=lambda e, d: events.append((e, d)))
        status, reply = agent.run("")

        assert status == "done"
        assert reply == "done"
        assert agent.meta["tool_pair_repairs"] == 1
        assert any(e == "repair" and d["reason"] == "startup" for e, d in events)
        sent_calls = [c for m in server.requests[0]["messages"] for c in m.get("tool_calls") or []]
        assert sent_calls == []
    finally:
        server.close()


def test_api_400_rejects_orphan_then_repair_continues(tmp_path):
    events: list[Any] = []
    server = FakeModelServer([text_response("done")])
    server.status_for_request = lambda n, payload: 400 if n == 1 else 200
    try:
        agent = make_agent(server, tmp_path, observer=lambda e, d: events.append((e, d)))
        agent.start("task")
        items = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        items.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "orphan", "name": "bash", "arguments": {"command": "echo hi"}}],
            }
        )
        agent.transcript_path.write_text(json.dumps(items), encoding="utf-8")

        status, reply = agent.run("")

        assert status == "done"
        assert reply == "done"
        assert agent.meta["tool_pair_repairs"] == 1
        assert agent.meta["rollbacks"] == 0
        assert any(e == "repair" and d["reason"] == "api_rejection" for e, d in events)
        assert len(server.requests) == 2
        assert any("task" in str(m.get("content")) for m in server.requests[1]["messages"])
        sent_calls = [c.get("id") for m in server.requests[1]["messages"] for c in m.get("tool_calls") or []]
        assert sent_calls == []
    finally:
        server.close()

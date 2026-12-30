"""Offline tests for tool_call / tool_result pairing repair (aligned with FreeHand)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from fakes import FakeModelServer, text_response
from myhand.runtime.agent import NO_RESULT, Agent
from myhand.runtime.providers import ChatCompletionsProvider, ModelError, Provider, to_anthropic


def make_agent(server: FakeModelServer, tmp_path: Any, observer: Any = None) -> Agent:
    provider = ChatCompletionsProvider(server.url, "fake-model", max_retries=0)
    return Agent(tmp_path / "session", provider, observer=observer)


def orphan_call() -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "orphan", "name": "bash", "arguments": {"command": "echo hi"}}],
    }


def test_pair_calls_adds_error_results_in_place():
    items: list[dict[str, Any]] = [
        {"role": "user", "content": "task"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "name": "bash", "arguments": {"command": "echo ok"}},
                {"id": "c2", "name": "bash", "arguments": {"command": "echo lost"}},
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "ok [exit 0]"},
        {"role": "harness", "content": "[harness] turn 1"},
    ]
    assert Provider.open_calls(items) == ["c2"]
    assert Provider().pair_calls(items, NO_RESULT) == 1
    assert Provider().pair_calls(items, NO_RESULT) == 0
    assert [it["role"] for it in items] == ["user", "assistant", "tool", "tool", "harness"]
    assert items[2] == {"role": "tool", "tool_call_id": "c2", "content": NO_RESULT, "is_error": True}
    assert items[3] == {"role": "tool", "tool_call_id": "c1", "content": "ok [exit 0]"}
    assert items[1]["content"] is None

    anthropic = to_anthropic(items)
    result_blocks = [
        block
        for message in anthropic
        for block in message["content"]
        if block.get("type") == "tool_result" and block.get("tool_use_id") == "c2"
    ]
    assert result_blocks == [{"type": "tool_result", "tool_use_id": "c2", "content": NO_RESULT, "is_error": True}]


def test_startup_repairs_resumed_transcript(tmp_path):
    events: list[Any] = []
    session = tmp_path / "session"
    session.mkdir(parents=True)
    (session / "transcript.json").write_text(
        json.dumps([{"role": "user", "content": "task"}, orphan_call()]), encoding="utf-8"
    )

    server = FakeModelServer([text_response("done")])
    try:
        agent = make_agent(server, tmp_path, observer=lambda e, d: events.append((e, d)))
        status, reply = agent.run("")

        assert status == "done"
        assert reply == "done"
        assert agent.meta["tool_pair_repairs"] == 1
        assert any(e == "repair" and d["reason"] == "startup" and d["added"] == 1 for e, d in events)
        assert any(row["kind"] == "tool_result_repair" for row in agent.journal.read())
        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert any(it.get("role") == "tool" and it.get("tool_call_id") == "orphan" for it in saved)
        assert any("[harness]" in str(it.get("content")) and "重新执行" in str(it.get("content")) for it in saved)
        sent_calls = [c.get("id") for m in server.requests[0]["messages"] for c in m.get("tool_calls") or []]
        assert sent_calls == ["orphan"]
        sent_results = [m.get("tool_call_id") for m in server.requests[0]["messages"] if m.get("role") == "tool"]
        assert sent_results == ["orphan"]
    finally:
        server.close()


def test_api_400_unpaired_repair_adds_result_and_continues(tmp_path):
    events: list[Any] = []
    server = FakeModelServer([text_response("done")])
    server.status_for_request = lambda n, payload: 400 if n == 1 else 200
    server.rejection_body = "`tool_use` ids were found without `tool_result` blocks"
    try:
        agent = make_agent(server, tmp_path, observer=lambda e, d: events.append((e, d)))
        agent.start("task")
        agent.items.append(orphan_call())
        agent.save_transcript()

        status, reply = agent.run("")

        assert status == "done"
        assert reply == "done"
        assert agent.meta["tool_pair_repairs"] == 1
        assert agent.meta["rollbacks"] == 0
        assert any(e == "repair" and d["reason"] == "api_rejection" and d["added"] == 1 for e, d in events)
        assert any(row["kind"] == "tool_result_repair" for row in agent.journal.read())
        sent = server.requests[1]["messages"]
        assert [m.get("tool_call_id") for m in sent if m.get("role") == "tool"] == ["orphan"]
        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        results = [it for it in saved if it.get("role") == "tool" and it.get("tool_call_id") == "orphan"]
        assert len(results) == 1 and results[0]["content"] == NO_RESULT
    finally:
        server.close()


@pytest.mark.parametrize("status", [400, 422])
def test_orphan_tool_result_rolls_back_edited_transcript(tmp_path, status):
    events: list[Any] = []
    server = FakeModelServer([text_response("done")])
    server.rejection_body = "messages[2].content: missing field `tool_call_id`"
    server.status_for_request = lambda n, payload: status if n == 1 else 200
    try:
        agent = make_agent(server, tmp_path, observer=lambda e, d: events.append((e, d)))
        agent.start("task")
        agent.save_last_good(agent.items)
        last_good = json.loads(agent.last_good_path.read_text(encoding="utf-8"))
        items = list(agent.items) + [{"role": "tool", "content": "result without an id"}]
        agent.transcript_path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")

        status, reply = agent.run("")

        assert status == "done"
        assert reply == "done"
        assert agent.meta["rollbacks"] == 1
        assert agent.meta["tool_pair_repairs"] == 0
        assert any(e == "rollback" for e, _ in events)
        assert any(row["kind"] == "transcript_revert" for row in agent.journal.read())
        assert any("result without an id" in str(m.get("content")) for m in server.requests[0]["messages"])
        assert not any("result without an id" in str(m.get("content")) for m in server.requests[1]["messages"])
        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert not any(it.get("role") == "tool" and not it.get("tool_call_id") for it in saved)
        assert any("[harness]" in str(it.get("content")) and "编辑后的转录" in str(it.get("content")) for it in saved)
        assert saved[:len(last_good)] == last_good
    finally:
        server.close()


def test_edited_transcript_revert_precedes_pairing_repair(tmp_path):
    server = FakeModelServer([text_response("done")])
    server.rejection_body = "`tool_use` ids were found without `tool_result` blocks"
    server.status_for_request = lambda n, payload: 400 if n == 1 else 200
    try:
        agent = make_agent(server, tmp_path)
        agent.start("task")
        agent.save_last_good(agent.items)
        items = list(agent.items) + [orphan_call()]
        agent.transcript_path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")

        status, reply = agent.run("")

        assert status == "done"
        assert reply == "done"
        assert agent.meta["rollbacks"] == 1
        assert agent.meta["tool_pair_repairs"] == 0
        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert not any(it.get("tool_calls") for it in saved)
    finally:
        server.close()


def test_rejects_transcript_edit_classification():
    assert ModelError("HTTP 400", status=400).rejects_transcript_edit()
    assert ModelError(
        "HTTP 422", status=422, body='messages[1]: missing field `tool_call_id`'
    ).rejects_transcript_edit()
    assert not ModelError(
        "HTTP 422", status=422, body='tools[0]: missing field `name`'
    ).rejects_transcript_edit()
    assert ModelError(
        "stream validation", body="no tool call found for function call output"
    ).rejects_transcript_edit()
    assert ModelError(
        "stream validation", status=200, body="No tool output found for function call"
    ).rejects_transcript_edit()
    assert not ModelError("HTTP 429", status=429, body="rate limit exceeded").rejects_transcript_edit()

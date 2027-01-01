"""Offline tests for the minimal agent loop using a scripted local HTTP model server."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from fakes import FakeModelServer, text_response, tool_call_response
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider


@pytest.fixture
def fake_server():
    server = FakeModelServer()
    try:
        yield server
    finally:
        server.close()


def make_agent(fake_server: FakeModelServer, tmp_path: Path, **kwargs) -> Agent:
    provider = ChatCompletionsProvider(fake_server.url, "fake-model")
    return Agent(tmp_path / "session", provider, **kwargs)


def read_transcript(agent: Agent) -> list[dict[str, Any]]:
    return json.loads(agent.transcript_path.read_text(encoding="utf-8"))


def test_bash_roundtrip_and_termination(fake_server, tmp_path):
    fake_server.responses = [tool_call_response("echo hi"), text_response("done")]
    agent = make_agent(fake_server, tmp_path)

    status, reply = agent.run("say hi")

    assert status == "done"
    assert reply == "done"
    assert len(fake_server.requests) == 2
    assert len(fake_server.requests[0]["tools"]) == 1
    assert fake_server.requests[0]["tools"][0]["function"]["name"] == "bash"
    assert str(agent.transcript_path) in fake_server.requests[0]["messages"][0]["content"]
    items = read_transcript(agent)
    assert any(
        item.get("role") == "tool" and "hi" in item["content"] and "[exit 0" in item["content"]
        for item in items
    )
    assert any(item.get("role") == "harness" and item["content"].startswith("[harness] turn") for item in items)
    assert (agent.session / "log" / "result.md").read_text(encoding="utf-8") == "done"
    assert agent.meta["input_tokens"] == 220
    assert agent.meta["cached_tokens"] == 40


def test_external_transcript_edit_is_loaded(fake_server, tmp_path):
    fake_server.responses = [text_response("first"), text_response("second")]
    agent = make_agent(fake_server, tmp_path)

    assert agent.run("first")[0] == "done"
    items = read_transcript(agent)
    items.insert(1, {"role": "user", "content": "EDITED BY HUMAN"})
    agent.transcript_path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")

    status, reply = agent.run("continue")

    assert status == "done"
    assert reply == "second"
    assert agent.meta["transcript_edits"] >= 1
    second_messages = fake_server.requests[1]["messages"]
    assert any("EDITED BY HUMAN" in str(msg.get("content")) for msg in second_messages)
    assert any("continue" in str(msg.get("content")) for msg in second_messages)


def test_tool_bash_output_is_not_duplicated(fake_server, tmp_path):
    agent = make_agent(fake_server, tmp_path)

    result = agent.tool_bash("printf 'hello\\n'", timeout_s=10)

    assert result.startswith("hello\n[exit 0,")
    assert result.count("hello") == 1


def test_bash_timeout_kills_process(tmp_path):
    agent = make_agent(FakeModelServer(), tmp_path)

    started = time.monotonic()
    result = agent.tool_bash("sleep 10", timeout_s=1)
    elapsed = time.monotonic() - started

    assert "[killed after 1s timeout]" in result
    assert elapsed < 8
    assert agent.meta["bash_calls"] == 1


def test_output_truncation_keeps_full_log(tmp_path):
    agent = make_agent(FakeModelServer(), tmp_path, output_max_chars=200)

    result = agent.tool_bash("yes x | head -c 50000", timeout_s=10)

    assert "chars omitted" in result
    assert "[exit 0" in result
    logs = list((agent.session / "log" / "outputs").glob("*.txt"))
    assert len(logs) == 1
    assert len(logs[0].read_bytes()) >= 50000


def test_max_turns_budget_stops(fake_server, tmp_path):
    fake_server.responses = [
        tool_call_response("echo a"),
        tool_call_response("echo b"),
        tool_call_response("echo c"),
    ]
    agent = make_agent(fake_server, tmp_path, max_turns=2)

    status, _ = agent.run("loop forever")

    assert status == "max_turns"
    assert len(fake_server.requests) == 2
    assert agent.meta["bash_calls"] == 2


def test_unknown_tool_returns_error_text(fake_server, tmp_path):
    fake_server.responses = [tool_call_response("echo a", name="other"), text_response("done")]
    agent = make_agent(fake_server, tmp_path)

    status, reply = agent.run("try other tool")

    assert status == "done"
    assert reply == "done"
    assert any("unknown tool" in (item.get("content") or "") for item in read_transcript(agent))

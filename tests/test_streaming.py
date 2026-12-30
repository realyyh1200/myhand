"""Offline tests for SSE streaming, incremental display and transcript integrity."""

from __future__ import annotations

import json
import os
from typing import Any

from fakes import FakeModelServer, sse_chunks, sse_text_chunks, sse_tool_chunks
from myhand.cli import main
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider


def make_agent(server: FakeModelServer, tmp_path: Any, observer: Any = None) -> Agent:
    provider = ChatCompletionsProvider(server.url, "fake-model")
    return Agent(tmp_path / "session", provider, observer=observer)


def test_streamed_text_and_fragmented_tool_call(tmp_path):
    events = []
    server = FakeModelServer(
        [
            sse_tool_chunks("echo hi"),
            sse_text_chunks("done", parts=2, usage={"prompt_tokens": 10, "completion_tokens": 3}),
        ]
    )
    try:
        agent = make_agent(server, tmp_path, observer=lambda event, data: events.append((event, data)))
        status, reply = agent.run("say hi")

        assert status == "done"
        assert reply == "done"
        assert [d["delta"] for e, d in events if e == "text"] == ["do", "ne"]
        assert len([e for e, _ in events if e == "turn"]) == 2
        assert server.requests[0]["stream"] is True
        items = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert any(item.get("role") == "tool" and "hi" in (item.get("content") or "") for item in items)
        assert items[-2]["role"] == "assistant"
        assert items[-2]["content"] == "done"
        assert items[-1]["role"] == "harness"
    finally:
        server.close()


def test_incomplete_stream_never_writes_transcript(tmp_path):
    events = []
    partial_call = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "function": {"name": "bash", "arguments": '{"command":'},
                        }
                    ]
                }
            }
        ]
    }
    server = FakeModelServer([sse_chunks(partial_call, done=False)])
    try:
        agent = make_agent(server, tmp_path, observer=lambda event, data: events.append((event, data)))
        status, _ = agent.run("say hi")

        assert status == "error"
        # Retry notifications are human-facing control signals, never model text.
        assert [event for event, _ in events if event == "text"] == []
        items = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert [item["role"] for item in items] == ["user"]
    finally:
        server.close()


def test_cli_prints_streamed_text_to_stderr(tmp_path, monkeypatch, capsys):
    for name in list(os.environ):
        if name.startswith("MYHAND_"):
            monkeypatch.delenv(name, raising=False)
    server = FakeModelServer([sse_text_chunks("hello", parts=3)])
    try:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")

        rc = main(["-p", "ping", "--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()

        assert rc == 0
        assert captured.out.strip() == "hello"
        assert "hello" in captured.err
        assert "[harness] turn" in captured.err
    finally:
        server.close()

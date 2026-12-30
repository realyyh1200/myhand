"""Offline parity tests: the same scripted scenarios across both providers."""

from __future__ import annotations

import json
from typing import Any

from fakes import FakeModelServer, anthropic_sse, sse_chunks, text_response, tool_call_response
from myhand.runtime.agent import Agent
from myhand.runtime.providers import AnthropicProvider, ChatCompletionsProvider, convert


def chat_provider(server: FakeModelServer) -> ChatCompletionsProvider:
    return ChatCompletionsProvider(server.url, "fake-model", max_retries=0)


def anthropic_provider(server: FakeModelServer) -> AnthropicProvider:
    return AnthropicProvider(server.url, "claude-test", max_retries=0)


def chat_stream(blocks: list[tuple[Any, ...]]) -> Any:
    chunks: list[dict[str, Any]] = []
    tool_index = 0
    for block in blocks:
        if block[0] == "text":
            for piece in block[1]:
                chunks.append({"choices": [{"delta": {"content": piece}}]})
        elif block[0] == "tool":
            _tag, call_id, name, arguments = block
            chunks.append(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": tool_index,
                                        "id": call_id,
                                        "type": "function",
                                        "function": {"name": name, "arguments": ""},
                                    }
                                ]
                            }
                        }
                    ]
                }
            )
            arg_text = json.dumps(arguments)
            step = max(2, len(arg_text) // 2)
            for i in range(0, len(arg_text), step):
                chunks.append(
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {"index": tool_index, "function": {"arguments": arg_text[i:i + step]}}
                                    ]
                                }
                            }
                        ]
                    }
                )
            tool_index += 1
    finish = "tool_calls" if tool_index else "stop"
    chunks.append({"choices": [{"delta": {}, "finish_reason": finish}]})
    return sse_chunks(*chunks)


def anthropic_stream(blocks: list[tuple[Any, ...]]) -> Any:
    events: list[dict[str, Any]] = [{"type": "message_start", "message": {"usage": {"input_tokens": 10}}}]
    for index, block in enumerate(blocks):
        if block[0] == "text":
            events.append(
                {"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}}
            )
            for piece in block[1]:
                events.append(
                    {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": piece}}
                )
        elif block[0] == "thinking":
            events.append(
                {"type": "content_block_start", "index": index, "content_block": {"type": "thinking", "thinking": ""}}
            )
            events.append(
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "thinking_delta", "thinking": block[1]},
                }
            )
            events.append(
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "signature_delta", "signature": "sig"},
                }
            )
        elif block[0] == "tool":
            _tag, call_id, name, arguments = block
            events.append(
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {"type": "tool_use", "id": call_id, "name": name, "input": {}},
                }
            )
            arg_text = json.dumps(arguments)
            step = max(2, len(arg_text) // 2)
            for i in range(0, len(arg_text), step):
                events.append(
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": "input_json_delta", "partial_json": arg_text[i:i + step]},
                    }
                )
        events.append({"type": "content_block_stop", "index": index})
    stop_reason = "tool_use" if any(b[0] == "tool" for b in blocks) else "end_turn"
    events.append({"type": "message_delta", "delta": {"stop_reason": stop_reason}, "usage": {"output_tokens": 5}})
    events.append({"type": "message_stop"})
    return anthropic_sse(events)


def test_empty_reply_consistent_across_providers():
    chat_server = FakeModelServer([chat_stream([("text", [])])])
    anthropic_server = FakeModelServer([anthropic_stream([("text", [])])])
    try:
        for provider, server in (
            (chat_provider(chat_server), chat_server),
            (anthropic_provider(anthropic_server), anthropic_server),
        ):
            result = provider.send("sys", [{"role": "user", "content": "hi"}], [])
            assert result["assistant"]["content"] is None
            assert result["assistant"]["tool_calls"] == []
    finally:
        chat_server.close()
        anthropic_server.close()


def test_multi_block_text_and_interleaved_tool_use_consistent():
    script: list[tuple[Any, ...]] = [
        ("text", ["Hello ", "world"]),
        ("tool", "c1", "bash", {"command": "echo 1"}),
        ("text", [" middle "]),
        ("tool", "c2", "bash", {"command": "echo 2"}),
    ]
    observed = {}
    for name, make, response in (
        ("chat", chat_provider, chat_stream(script)),
        ("anthropic", anthropic_provider, anthropic_stream(script)),
    ):
        server = FakeModelServer([response])
        deltas: list[str] = []
        try:
            result = make(server).send(
                "sys", [{"role": "user", "content": "hi"}], [], listener=lambda kind, data: deltas.append(data)
            )
            assistant = result["assistant"]
            observed[name] = (
                assistant["content"],
                [(call["name"], call["arguments"]) for call in assistant["tool_calls"]],
                "".join(deltas),
            )
        finally:
            server.close()
    assert observed["chat"] == observed["anthropic"]
    assert observed["chat"][0] == "Hello world middle "
    assert observed["chat"][1] == [("bash", {"command": "echo 1"}), ("bash", {"command": "echo 2"})]
    assert observed["chat"][2] == "Hello world middle "


def test_anthropic_thinking_preserved_in_stream_and_conversion():
    server = FakeModelServer([anthropic_stream([("thinking", "先想想"), ("text", ["答案"])])])
    try:
        result = anthropic_provider(server).send("sys", [{"role": "user", "content": "hi"}], [])
    finally:
        server.close()
    assistant = result["assistant"]
    assert assistant["thinking"] == "先想想"
    assert assistant["thinking_signature"] == "sig"
    assert assistant["content"] == "答案"
    canonical = dict(assistant)
    if not canonical.get("tool_calls"):
        canonical.pop("tool_calls", None)
    assert convert([canonical], "internal", "anthropic")[0]["content"][0] == {
        "type": "thinking",
        "thinking": "先想想",
        "signature": "sig",
    }
    assert convert(convert([canonical], "internal", "anthropic"), "anthropic", "internal") == [canonical]


def test_same_echo_hi_scenario_runs_on_both_providers(tmp_path):
    scripts = {
        "chat": [tool_call_response("echo hi"), text_response("done")],
        "anthropic": [
            anthropic_stream([("tool", "toolu_1", "bash", {"command": "echo hi"})]),
            anthropic_stream([("text", ["done"])]),
        ],
    }
    shapes = {}
    for name, make in (("chat", ChatCompletionsProvider), ("anthropic", AnthropicProvider)):
        server = FakeModelServer(scripts[name])
        try:
            agent = Agent(tmp_path / name, make(server.url, "fake-model", max_retries=0))
            status, reply = agent.run("say hi")
            items = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
            shapes[name] = (status, reply, [item["role"] for item in items], agent.meta["tool_calls"])
            assert any(item.get("role") == "tool" and "hi" in (item.get("content") or "") for item in items)
        finally:
            server.close()
    expected = ("done", "done", ["user", "assistant", "tool", "harness", "assistant", "harness"], 1)
    assert shapes["chat"] == shapes["anthropic"] == expected

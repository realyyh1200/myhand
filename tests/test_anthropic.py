"""Offline tests for the Anthropic Messages provider and wire-format conversion."""

from __future__ import annotations

import json
import os
import threading
import urllib.request

import pytest

from fakes import FakeModelServer, SlowSseResponse, SseResponse, anthropic_sse
from myhand.cli import main
from myhand.config import ConfigError, load_config
from myhand.runtime.agent import Agent
from myhand.server import make_server
from myhand.runtime.providers import (
    AnthropicProvider,
    ChatCompletionsProvider,
    StreamCancelled,
    convert,
    from_anthropic,
    get_provider,
    to_anthropic,
    to_chat,
)


def anthropic_text_events(text: str, *, parts: int = 2) -> SseResponse:
    step = max(1, len(text) // parts)
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 50, "cache_read_input_tokens": 10}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    ]
    for i in range(0, len(text), step):
        events.append(
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text[i:i + step]}}
        )
    events.extend(
        [
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 8}},
            {"type": "message_stop"},
        ]
    )
    return anthropic_sse(events)


def anthropic_tool_events(command: str, *, tool_id: str = "toolu_1", pieces: int = 3):
    args = json.dumps({"command": command})
    step = max(1, len(args) // pieces)
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 60}}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "id": tool_id, "name": "bash", "input": {}},
        },
    ]
    for i in range(0, len(args), step):
        events.append(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": args[i:i + step]},
            }
        )
    events.extend(
        [
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 12}},
            {"type": "message_stop"},
        ]
    )
    return anthropic_sse(events)


def make_provider(server: FakeModelServer, **kwargs) -> AnthropicProvider:
    return AnthropicProvider(server.url, "claude-test", api_key="sk-test", max_retries=0, **kwargs)


def test_anthropic_stream_runs_agent_and_sends_messages_api(tmp_path):
    events = []
    server = FakeModelServer([anthropic_tool_events("echo hi"), anthropic_text_events("done")])
    try:
        agent = Agent(tmp_path / "session", make_provider(server), observer=lambda e, d: events.append((e, d)))
        status, reply = agent.run("say hi")

        assert status == "done" and reply == "done"
        assert [d["delta"] for e, d in events if e == "text"] == ["do", "ne"]
        assert server.paths == ["/v1/messages", "/v1/messages"]
        headers = {key.lower(): value for key, value in server.headers_list[0].items()}
        assert headers["x-api-key"] == "sk-test"
        assert headers["anthropic-version"] == "2023-06-01"
        first = server.requests[0]
        assert first["stream"] is True and first["max_tokens"] == 128000
        assert "Tool: bash." in first["system"]
        assert first["tools"][0]["name"] == "bash"
        assert "command" in first["tools"][0]["input_schema"]["properties"]
        assert first["messages"][0]["content"][0]["text"] == "say hi"
        second = server.requests[1]
        assert any(b.get("type") == "tool_use" and b["id"] == "toolu_1" for b in second["messages"][1]["content"])
        assert any(b.get("type") == "tool_result" and "hi" in b["content"] for b in second["messages"][2]["content"])

        items = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert any(item.get("role") == "tool" and "hi" in (item.get("content") or "") for item in items)
        assert items[-2]["content"] == "done"
        assert agent.meta["input_tokens"] == 110
        assert agent.meta["output_tokens"] == 20
        assert agent.meta["cached_tokens"] == 10
    finally:
        server.close()


def test_anthropic_non_stream_json_response(tmp_path):
    response = {
        "type": "message",
        "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 7, "output_tokens": 3, "cache_read_input_tokens": 2},
    }
    server = FakeModelServer([response])
    try:
        agent = Agent(tmp_path / "session", make_provider(server))
        assert agent.run("ping") == ("done", "ok")
        assert server.requests[0]["stream"] is True
        assert agent.meta["input_tokens"] == 7 and agent.meta["cached_tokens"] == 2
    finally:
        server.close()


def test_incomplete_anthropic_stream_never_writes_transcript(tmp_path):
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 5}}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "id": "toolu_1", "name": "bash", "input": {}},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": '{"command":'},
        },
    ]
    observed = []
    server = FakeModelServer([anthropic_sse(events)])
    try:
        agent = Agent(tmp_path / "session", make_provider(server), observer=lambda e, d: observed.append((e, d)))
        assert agent.run("say hi")[0] == "error"
        assert observed == []
        items = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert [item["role"] for item in items] == ["user"]
    finally:
        server.close()


def test_anthropic_shares_watchdog_cancel_and_stall():
    cancelled = threading.Event()
    start_event = json.dumps({"type": "message_start", "message": {"usage": {}}})
    hang = FakeModelServer([SlowSseResponse([start_event], hold=True)])
    try:
        provider = make_provider(hang, stall_s=10.0)
        timer = threading.Timer(0.1, cancelled.set)
        timer.start()
        with pytest.raises(StreamCancelled):
            provider.send("sys", [{"role": "user", "content": "task"}], [], cancel_check=cancelled.is_set)
        timer.cancel()
        assert len(hang.requests) == 1
    finally:
        hang.close()

    stalled = FakeModelServer(
        [
            SlowSseResponse([json.dumps({"type": "message_start", "message": {"usage": {}}})], stall_s=0.4),
            anthropic_text_events("done"),
        ]
    )
    try:
        provider = AnthropicProvider(
            stalled.url, "claude-test", stall_s=0.15, max_retries=1, retry_base_s=0.01
        )
        assert provider.send("sys", [{"role": "user", "content": "task"}], [])["assistant"]["content"] == "done"
        assert len(stalled.requests) == 2
    finally:
        stalled.close()


def test_convert_round_trips_between_all_formats():
    canonical = [
        {"role": "user", "content": "task"},
        {
            "role": "assistant",
            "content": "calling",
            "tool_calls": [{"id": "c1", "name": "bash", "arguments": {"command": "echo hi"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "hi"},
        {"role": "assistant", "content": "done"},
    ]
    chat = convert(canonical, "internal", "chat")
    anthropic = convert(canonical, "internal", "anthropic")

    assert convert(chat, "chat", "internal") == canonical
    assert convert(anthropic, "anthropic", "internal") == canonical
    assert convert(anthropic, "anthropic", "chat") == chat
    assert convert(chat, "chat", "anthropic") == anthropic
    with pytest.raises(ValueError, match="unknown format"):
        convert(canonical, "internal", "unknown")


def test_convert_merges_same_role_and_folds_harness():
    items = [
        {"role": "user", "content": "a"},
        {"role": "harness", "content": "b"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "name": "bash", "arguments": {"command": "echo 1"}},
                {"id": "c2", "name": "bash", "arguments": {"command": "echo 2"}},
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "1"},
        {"role": "tool", "tool_call_id": "c2", "content": "2"},
    ]
    anth = to_anthropic(items)
    assert [m["role"] for m in anth] == ["user", "assistant", "user"]
    assert [b["type"] for b in anth[0]["content"]] == ["text", "text"]
    assert [b["type"] for b in anth[2]["content"]] == ["tool_result", "tool_result"]
    assert convert(anth[2:], "anthropic", "internal") == items[3:]
    assert from_anthropic(anth[:1]) == [{"role": "user", "content": "ab"}]
    assert to_chat([{"role": "harness", "content": "meter"}]) == [{"role": "user", "content": "meter"}]


def test_provider_registry_and_config_selection(tmp_path):
    assert get_provider("chat") is ChatCompletionsProvider
    assert get_provider("anthropic") is AnthropicProvider
    with pytest.raises(ValueError, match="unknown provider"):
        get_provider("nope")

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"provider": "anthropic"}), encoding="utf-8")
    cfg = load_config(cfg_path, environ={"MYHAND_API_KEY": "sk-test"})
    assert cfg.provider == "anthropic" and cfg.base_url == "https://api.anthropic.com"
    env_cfg = load_config(
        None, {}, environ={"MYHAND_PROVIDER": "anthropic", "MYHAND_BASE_URL": "http://127.0.0.1:1"}
    )
    assert env_cfg.provider == "anthropic"
    with pytest.raises(ConfigError, match="provider"):
        load_config(None, {"provider": "bogus"}, environ={})


def test_cli_uses_anthropic_provider(tmp_path, monkeypatch, capsys):
    for name in list(os.environ):
        if name.startswith("MYHAND_"):
            monkeypatch.delenv(name, raising=False)
    response = {"type": "message", "content": [{"type": "text", "text": "claude ok"}], "usage": {}}
    server = FakeModelServer([response])
    try:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "provider": "chat"}), encoding="utf-8")
        rc = main(
            [
                "-p", "ping",
                "--provider", "anthropic",
                "--config", str(cfg_path),
                "--session", str(tmp_path / "sess"),
            ]
        )
        assert rc == 0 and capsys.readouterr().out.strip() == "claude ok"
        assert server.paths == ["/v1/messages"]
    finally:
        server.close()


def test_web_server_uses_selected_provider(tmp_path):
    response = {"type": "message", "content": [{"type": "text", "text": "web ok"}], "usage": {}}
    model = FakeModelServer([response])
    cfg = load_config(None, {"provider": "anthropic", "base_url": model.url, "max_retries": 0}, environ={})
    httpd, token, url = make_server(tmp_path, 0, cfg)
    base = url.split("?")[0]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        listing = urllib.request.urlopen(f"{base}/api/sessions?token={token}", timeout=5).read()
        sid = json.loads(listing)["sessions"][0]["id"]
        body = json.dumps({"session": sid, "text": "ping"}).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/api/send?token={token}", data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        assert urllib.request.urlopen(req, timeout=5).status == 202
        with urllib.request.urlopen(f"{base}/events?session={sid}&token={token}", timeout=10) as resp:
            while True:
                line = resp.readline().decode("utf-8")
                if not line:
                    raise AssertionError("SSE stream closed before finished")
                if line.startswith("data: "):
                    event = json.loads(line[6:])
                    if event.get("type") == "finished":
                        assert event["data"]["status"] == "done" and event["data"]["reply"] == "web ok"
                        break
        assert model.paths == ["/v1/messages"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        model.close()

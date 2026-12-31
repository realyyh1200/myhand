"""Offline tests for request-level reasoning/control fields and progress updates."""

from __future__ import annotations

import json
from typing import Any

import pytest

from fakes import FakeModelServer, sse_chunks, text_response, tool_call_response
from myhand.config import ConfigError, load_config
from myhand.runtime.agent import Agent
from myhand.runtime.images import freeze_image
from myhand.runtime.progress import PROMPT, REMINDER, Reminder
from myhand.runtime.providers import AnthropicProvider, ChatCompletionsProvider, to_chat


def test_config_parses_request_fields_and_validates(tmp_path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "reasoning_effort": "none",
                "reasoning_summary": "concise",
                "service_tier": "priority",
                "max_output_tokens": 4096,
                "parallel_tool_calls": False,
                "keep_reasoning_items": False,
                "send_reasoning": "off",
                "request_extra": {"custom": 1},
                "prompt_cache_key": False,
                "progress_updates": True,
                "image_max_bytes": 1000,
                "context_window": 128000,
                "accounts": {"gw-": "team-a"},
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(cfg_path, environ={}, require_key=False)
    settings = cfg.request_settings()
    assert settings["reasoning_effort"] == "none" and settings["service_tier"] == "priority"
    assert settings["max_output_tokens"] == 4096 and settings["parallel_tool_calls"] is False
    assert settings["keep_reasoning_items"] is False and settings["send_reasoning"] == "off"
    assert settings["request_extra"] == {"custom": 1} and settings["prompt_cache_key"] is False
    assert settings["accounts"] == {"gw-": "team-a"}
    assert cfg.progress_updates is True and cfg.context_window == 128000 and cfg.image_max_bytes == 1000

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"reasoning_effort": "ultra"}), encoding="utf-8")
    with pytest.raises(ConfigError, match="reasoning_effort"):
        load_config(bad, environ={}, require_key=False)
    bad.write_text(json.dumps({"request_extra": "sk-secret-value"}), encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_config(bad, environ={}, require_key=False)
    assert "sk-secret-value" not in str(exc.value)


def _chat_provider(url: str, **settings: Any) -> ChatCompletionsProvider:
    return ChatCompletionsProvider(url, "deepseek-flash", max_retries=0, settings=settings)


def test_chat_payload_effort_limits_cache_and_extra():
    provider = _chat_provider(
        "https://api.deepseek.com",
        reasoning_effort="high",
        max_output_tokens=4096,
        service_tier="priority",
        prompt_cache_key=True,
        request_extra={"custom": "yes"},
        accounts={"gw-": "team-a"},
    )
    body = provider._payload("system", [{"role": "user", "content": "hi"}], [], "session-1")
    assert body["thinking"] == {"type": "enabled"}
    assert body["reasoning_effort"] == "high"
    assert body["max_tokens"] == 4096
    assert body["service_tier"] == "priority"
    assert body["prompt_cache_key"] == "session-1"
    assert body["stream_options"] == {"include_usage": True}
    assert body["custom"] == "yes"

    low = _chat_provider("https://api.deepseek.com", reasoning_effort="none")
    assert low._payload("s", [], [])["thinking"] == {"type": "disabled"}

    routed = ChatCompletionsProvider(
        "https://gateway.local", "gw-gpt-6-astra", settings={"accounts": {"gw-": "team-a"}}
    )
    assert routed._payload("s", [], [])["model"] == "gw/gpt-6-astra@team-a"
    assert routed._payload("s", [], [])["tools"] == []


def test_chat_send_reasoning_toggle_and_status_window(tmp_path):
    server = FakeModelServer([text_response("ok")])
    try:
        items = [{"role": "assistant", "content": "done", "thinking": "PRIVATE"}]
        on = _chat_provider(server.url, send_reasoning="on", keep_reasoning_items=True)
        assert to_chat([]) == []
        assert on._payload("s", items, [])["messages"][1]["reasoning_content"] == "PRIVATE"
        off = _chat_provider(server.url, send_reasoning="off", keep_reasoning_items=False)
        assert "reasoning_content" not in off._payload("s", items, [])["messages"][1]

        agent = Agent(tmp_path / "s", ChatCompletionsProvider(server.url, "fake", max_retries=0),
                      context_window=128000, progress_updates=True)
        assert "/ 128,000" in agent.status_line()
        assert PROMPT.strip() in agent.system_prompt()
    finally:
        server.close()


def test_anthropic_payload_thinking_effort_and_parallel_tools():
    provider = AnthropicProvider(
        "https://api.anthropic.com",
        "claude-sonnet-4-6",
        settings={
            "reasoning_effort": "low",
            "reasoning_summary": "concise",
            "max_output_tokens": 16000,
            "parallel_tool_calls": False,
            "request_extra": {"custom": 2},
        },
    )
    body = provider._payload("s", [{"role": "user", "content": "hi"}], [])
    assert body["max_tokens"] == 16000
    assert body["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert body["output_config"] == {"effort": "low"}
    assert body["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert body["custom"] == 2

    off = AnthropicProvider("https://api.anthropic.com", "claude-sonnet-4-6",
                            settings={"reasoning_effort": "none"})
    assert off._payload("s", [], [])["thinking"] == {"type": "disabled"}
    old = AnthropicProvider("https://api.anthropic.com", "claude-sonnet-4-5",
                            settings={"reasoning_effort": "high"})
    assert "thinking" not in old._payload("s", [], [])


def test_progress_reminder_injects_after_silent_turns(tmp_path):
    clock = [0.0]
    reminder = Reminder(clock=lambda: clock[0])
    for _ in range(4):
        reminder.observe("")
        assert reminder.note() is None
    reminder.observe("")
    assert reminder.note() == REMINDER
    assert reminder.note() is None

    server = FakeModelServer(
        [tool_call_response(f"echo {i}", call_id=f"c{i}") for i in range(5)] + [text_response("done")]
    )
    try:
        agent = Agent(tmp_path / "s", ChatCompletionsProvider(server.url, "fake", max_retries=0),
                      progress_updates=True)
        status, _ = agent.run("task")
        assert status == "done"
        assert any(
            i.get("role") == "harness" and REMINDER in str(i.get("content")) for i in agent.items
        )
        assert any(e["kind"] == "progress_reminder" for e in agent.journal.read())
    finally:
        server.close()


def test_meter_line_shows_context_window_in_transcript(tmp_path):
    server = FakeModelServer([text_response("ok")])
    try:
        agent = Agent(
            tmp_path / "s",
            ChatCompletionsProvider(server.url, "fake", max_retries=0),
            context_window=128000,
        )
        assert agent.run("task")[0] == "done"
        meters = [str(i.get("content")) for i in agent.items if i.get("role") == "harness"]
        assert len(meters) == 1
        assert "context ~" in meters[0] and "/ 128,000" in meters[0]
        plain = Agent(tmp_path / "plain", ChatCompletionsProvider(server.url, "fake", max_retries=0))
        assert "/ 128,000" not in plain.status_line()
    finally:
        server.close()


def test_image_max_bytes_configurable(tmp_path):
    raw = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20
    ref = freeze_image(raw, tmp_path / "s", max_bytes=len(raw))
    assert ref["mime"] == "image/png"
    with pytest.raises(ValueError, match="too large"):
        freeze_image(raw, tmp_path / "s", max_bytes=len(raw) - 1)


def test_chat_digest_keeps_reasoning_content_in_json_and_stream():
    provider = _chat_provider("https://api.deepseek.com")
    raw = json.dumps({
        "choices": [{"message": {"role": "assistant", "content": "ok",
                                 "reasoning_content": "let me check"}}],
        "usage": {"prompt_tokens": 10},
    }).encode()
    assert provider._digest_json(raw, None)["assistant"]["thinking"] == "let me check"

    lines = sse_chunks(
        {"choices": [{"delta": {"reasoning_content": "step "}}]},
        {"choices": [{"delta": {"reasoning_content": "one", "content": "done"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    ).body().splitlines(keepends=True)
    digest = provider._digest_stream(lines, None)
    assert digest["assistant"]["thinking"] == "step one"
    assert digest["assistant"]["content"] == "done"


def test_chat_reasoning_content_survives_round_trip(tmp_path):
    first = tool_call_response("echo hi")
    first["choices"][0]["message"]["reasoning_content"] = "step 1"
    server = FakeModelServer([first, text_response("done")])
    second_request: list[dict[str, Any]] = []
    server.on_request = lambda n, body: second_request.append(body) if n == 2 else None
    try:
        provider = ChatCompletionsProvider(server.url, "deepseek-flash", max_retries=0)
        agent = Agent(tmp_path / "s", provider)
        assert agent.run("task")[0] == "done"
    finally:
        server.close()
    assistants = [m for m in second_request[0]["messages"] if m["role"] == "assistant"]
    assert assistants[0]["reasoning_content"] == "step 1"
    stored = [i for i in agent.items if i.get("role") == "assistant"]
    assert stored[0]["thinking"] == "step 1"

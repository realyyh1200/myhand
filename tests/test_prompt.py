"""Offline tests for the FreeHand-aligned system prompt and `{image_part}` wiring."""

from __future__ import annotations

import json
from typing import Any

from fakes import FakeModelServer, anthropic_sse, text_response
from myhand.runtime.agent import Agent, PROMPT_PATH
from myhand.runtime.images import strip_images
from myhand.runtime.providers import AnthropicProvider, ChatCompletionsProvider

PNG_B64 = "iVBORw0KGgoAAAA="


def anthropic_text_events(text: str) -> Any:
    return anthropic_sse(
        [
            {"type": "message_start", "message": {"usage": {"input_tokens": 20}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
            {"type": "message_stop"},
        ]
    )


def test_prompt_aligned_with_freehand_and_has_both_placeholders():
    text = PROMPT_PATH.read_text(encoding="utf-8")
    assert "{transcript_path}" in text and "{image_part}" in text
    assert "Tool: bash." in text
    assert "Nothing else is decided for you." in text
    assert "Good context management" in text
    assert "To view an image" in text
    assert "When the task is done, reply without calling a tool" in text
    assert 800 <= len(text) <= 1600


def test_system_prompt_replaces_placeholders_and_follows_provider(tmp_path):
    chat = FakeModelServer()
    anthropic = FakeModelServer()
    try:
        agent = Agent(tmp_path / "session", ChatCompletionsProvider(chat.url, "chat-a", max_retries=0))
        prompt = agent.system_prompt()
        assert "{transcript_path}" not in prompt and "{image_part}" not in prompt
        assert str(agent.transcript_path) in prompt
        assert "add it as an image_url part" in prompt

        agent.switch_model("claude-x", provider="anthropic", base_url=anthropic.url)
        assert "add it as an image block" in agent.system_prompt()
    finally:
        chat.close()
        anthropic.close()


def test_model_pastes_image_part_into_transcript_and_next_call_sends_it(tmp_path):
    server = FakeModelServer([text_response("看到了")])
    try:
        agent = Agent(tmp_path / "session", ChatCompletionsProvider(server.url, "chat-a", max_retries=0))
        agent.session.mkdir(parents=True, exist_ok=True)
        transcript = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看图"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG_B64}"}},
                ],
            }
        ]
        agent.transcript_path.write_text(json.dumps(transcript), encoding="utf-8")

        assert agent.run("")[0] == "done"
        sent = server.requests[0]["messages"][-1]["content"]
        assert sent[0] == {"type": "text", "text": "看图"}
        assert sent[1]["image_url"]["url"] == f"data:image/png;base64,{PNG_B64}"
    finally:
        server.close()


def test_anthropic_provider_accepts_chat_style_image_part_from_transcript(tmp_path):
    server = FakeModelServer([anthropic_text_events("看到了")])
    try:
        provider = AnthropicProvider(server.url, "claude-a", api_key="sk-test", max_retries=0)
        agent = Agent(tmp_path / "session", provider)
        agent.session.mkdir(parents=True, exist_ok=True)
        transcript = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看图"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG_B64}"}},
                ],
            }
        ]
        agent.transcript_path.write_text(json.dumps(transcript), encoding="utf-8")

        assert agent.run("")[0] == "done"
        sent = server.requests[0]["messages"][-1]["content"]
        assert sent[1] == {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": PNG_B64},
        }
    finally:
        server.close()


def test_strip_images_removes_inline_content_parts():
    items = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看图"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG_B64}"}},
            ],
        }
    ]
    cleaned, removed = strip_images(items)
    assert removed == 1
    assert cleaned == [{"role": "user", "content": "看图"}]

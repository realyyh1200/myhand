"""Offline tests for image freezing, format conversion and image fallback."""

from __future__ import annotations

import base64
import json
from typing import Any

from fakes import FakeModelServer, anthropic_sse, text_response
from myhand.runtime.agent import Agent
from myhand.runtime.images import freeze_image, inline_images
from myhand.runtime.providers import AnthropicProvider, ChatCompletionsProvider, convert

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
B64 = base64.b64encode(PNG).decode("ascii")


def make_agent(server: FakeModelServer, tmp_path: Any, **kwargs) -> Agent:
    provider = ChatCompletionsProvider(server.url, "fake-model", max_retries=0, **kwargs)
    return Agent(tmp_path / "session", provider)


def test_freeze_image_dedupes_and_validates(tmp_path):
    ref = freeze_image(PNG, tmp_path / "session")
    again = freeze_image(PNG, tmp_path / "session")

    assert ref == again
    assert ref["mime"] == "image/png"
    assert (tmp_path / "session" / ref["blob"]).read_bytes() == PNG
    assert len(list((tmp_path / "session" / "image-blobs").iterdir())) == 1

    for raw, mime in [(b"", None), (b"not an image", None), (PNG, "image/jpeg"), (PNG, "image/tiff")]:
        try:
            freeze_image(raw, tmp_path / "session", mime=mime)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for raw={raw!r}, mime={mime!r}")


def test_image_roundtrip_between_chat_and_anthropic():
    canonical = [{"role": "user", "content": "看图", "images": [{"mime": "image/png", "data": B64}]}]

    chat = convert(canonical, "internal", "chat")
    assert chat[0]["content"][1] == {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{B64}"}}
    assert convert(chat, "chat", "internal") == canonical

    anthropic = convert(canonical, "internal", "anthropic")
    assert anthropic[0]["content"][1] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": B64},
    }
    assert convert(anthropic, "anthropic", "internal") == canonical
    assert convert(chat, "chat", "anthropic") == anthropic


def test_agent_inlines_image_for_model_but_transcript_keeps_blob_ref(tmp_path):
    server = FakeModelServer([text_response("看到了")])
    try:
        agent = make_agent(server, tmp_path)
        agent.start("")
        ref = freeze_image(PNG, agent.session)
        agent.items.append({"role": "user", "content": "看图", "images": [ref]})
        agent.save_transcript()

        assert agent.run("")[0] == "done"
        content = server.requests[0]["messages"][-1]["content"]
        assert content[0] == {"type": "text", "text": "看图"}
        assert content[1]["image_url"]["url"] == f"data:image/png;base64,{B64}"
        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert saved[1]["images"] == [ref]
        assert all("data" not in image for image in saved[1]["images"])
    finally:
        server.close()


def _has_image_part(payload: dict[str, Any]) -> bool:
    return any(
        isinstance(message.get("content"), list)
        and any(isinstance(part, dict) and part.get("type") == "image_url" for part in message["content"])
        for message in payload.get("messages", [])
    )


def test_image_rejection_strips_images_and_retries(tmp_path):
    events: list[tuple[str, dict[str, Any]]] = []
    server = FakeModelServer([text_response("text only")])
    server.rejection_body = "images are not supported by this model"
    server.status_for_request = lambda n, payload: 400 if _has_image_part(payload) else 200
    try:
        agent = make_agent(server, tmp_path)
        agent.observer = lambda event, data: events.append((event, data))
        agent.start("")
        agent.items.append({"role": "user", "content": "看图", "images": [freeze_image(PNG, agent.session)]})
        agent.save_transcript()

        status, reply = agent.run("")

        assert status == "done" and reply == "text only"
        assert len(server.requests) == 2
        assert not _has_image_part(server.requests[1])
        assert agent.meta["images_stripped"] == 1
        assert any(event == "images_stripped" for event, _ in events)
        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert all("images" not in item for item in saved)
    finally:
        server.close()


def test_anthropic_provider_sends_image_blocks(tmp_path):
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 50}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "看到了"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    server = FakeModelServer([anthropic_sse(events)])
    try:
        provider = AnthropicProvider(server.url, "claude-test", api_key="sk-test", max_retries=0)
        agent = Agent(tmp_path / "session", provider)
        agent.session.mkdir(parents=True, exist_ok=True)
        ref = freeze_image(PNG, agent.session)
        agent.transcript_path.write_text(
            json.dumps([{"role": "user", "content": "看图", "images": [ref]}]), encoding="utf-8"
        )

        assert agent.run("")[0] == "done"
        last = server.requests[0]["messages"][-1]["content"]
        assert last[1] == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": B64}}
    finally:
        server.close()


def test_inline_images_ignores_missing_blob(tmp_path):
    items = [{"role": "user", "content": "hi", "images": [{"mime": "image/png", "blob": "image-blobs/missing.png"}]}]
    assert inline_images(tmp_path, items) == [{"role": "user", "content": "hi"}]

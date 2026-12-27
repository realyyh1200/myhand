"""Offline tests for cancelling in-flight model streams and stall timeouts."""

from __future__ import annotations

import json
import threading
import time

import pytest

from fakes import FakeModelServer, SlowSseResponse, sse_text_chunks
from myhand.control import Controller
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider, StreamCancelled


def make_provider(model, *, stall_s: float = 0.15, max_retries: int = 1) -> ChatCompletionsProvider:
    return ChatCompletionsProvider(
        model.url,
        "fake-model",
        timeout_s=10.0,
        stall_s=stall_s,
        max_retries=max_retries,
        retry_base_s=0.01,
    )


def partial_chunk() -> str:
    return json.dumps({"choices": [{"delta": {"content": "partial text"}}]})


def test_interrupt_cancels_inflight_stream_without_retry(tmp_path):
    text_seen = threading.Event()
    model = FakeModelServer([SlowSseResponse([partial_chunk()], hold=True)])
    agent = Agent(tmp_path, make_provider(model, stall_s=10.0, max_retries=2))
    agent.observer = lambda kind, data: text_seen.set() if kind == "text" else None
    controller = Controller(agent)

    started = time.monotonic()
    thread = controller.send_async("task")
    assert text_seen.wait(timeout=3)
    controller.interrupt()
    thread.join(timeout=3)

    assert not thread.is_alive()
    assert controller.last_result == ("interrupted", "")
    assert time.monotonic() - started < 3
    assert len(model.requests) == 1
    items = json.loads((tmp_path / "transcript.json").read_text(encoding="utf-8"))
    assert [item.get("role") for item in items] == ["user"]
    model.close()


def test_stall_retries_and_discards_partial_text(tmp_path):
    model = FakeModelServer(
        [SlowSseResponse([partial_chunk()], stall_s=0.4), sse_text_chunks("done")]
    )
    agent = Agent(tmp_path, make_provider(model, stall_s=0.15, max_retries=1))

    status, reply = agent.run("task")

    assert status == "done" and reply == "done"
    assert len(model.requests) == 2
    items = json.loads((tmp_path / "transcript.json").read_text(encoding="utf-8"))
    assistants = [item for item in items if item.get("role") == "assistant"]
    assert len(assistants) == 1
    assert assistants[0]["content"] == "done"
    model.close()


def test_stall_exhausts_retries_with_retryable_error(tmp_path):
    model = FakeModelServer([SlowSseResponse([partial_chunk()], hold=True) for _ in range(2)])
    agent = Agent(tmp_path, make_provider(model, stall_s=0.15, max_retries=1))

    status, reply = agent.run("task")

    assert status == "error" and "stalled" in reply
    assert len(model.requests) == 2
    model.close()


def test_provider_cancel_raises_stream_cancelled_directly():
    model = FakeModelServer([SlowSseResponse([partial_chunk()], hold=True)])
    provider = make_provider(model, stall_s=10.0, max_retries=2)
    cancelled = threading.Event()

    def listener(kind: str, data: str) -> None:
        if kind == "text":
            cancelled.set()

    with pytest.raises(StreamCancelled):
        provider.send(
            "system",
            [{"role": "user", "content": "task"}],
            [],
            listener=listener,
            cancel_check=cancelled.is_set,
        )

    assert len(model.requests) == 1
    model.close()

"""Offline tests for Controller: send, interrupt, steer and rewind."""

from __future__ import annotations

import json
import re
import threading
from typing import Any

from fakes import FakeModelServer, text_response, tool_call_response
from myhand.control import Controller
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider


def make_controller(server: FakeModelServer, tmp_path: Any) -> Controller:
    provider = ChatCompletionsProvider(server.url, "fake-model", max_retries=0)
    return Controller(Agent(tmp_path / "session", provider))


def read_transcript(ctrl: Controller) -> list[dict[str, Any]]:
    return json.loads(ctrl.agent.transcript_path.read_text(encoding="utf-8"))


def test_send_and_rewind(tmp_path):
    server = FakeModelServer(
        [tool_call_response("echo one"), text_response("first done"), text_response("after rewind")]
    )
    try:
        ctrl = make_controller(server, tmp_path)
        assert ctrl.send("task")[0] == "done"
        assert len(read_transcript(ctrl)) == 6
        assert ctrl.agent.meta["turn"] == 2

        removed = ctrl.rewind(1)

        assert removed == 2
        assert ctrl.agent.meta["turn"] == 1
        assert len(read_transcript(ctrl)) == 4
        assert ctrl.send("again")[0] == "done"
        assert len(server.requests) == 3
        assert all("first done" not in str(m.get("content")) for m in server.requests[2]["messages"])
        assert any("again" in str(m.get("content")) for m in server.requests[2]["messages"])
    finally:
        server.close()


def test_rewind_before_drops_the_selected_prompt(tmp_path):
    """Codex-style message rewind: cut before the prompt of the chosen turn."""
    server = FakeModelServer(
        [tool_call_response("echo one"), text_response("first done"), text_response("second done")]
    )
    try:
        ctrl = make_controller(server, tmp_path)
        assert ctrl.send("task")[0] == "done"
        assert ctrl.send("task 2")[0] == "done"
        items = read_transcript(ctrl)
        assert ctrl.agent.meta["turn"] == 3

        removed = ctrl.rewind(2, "conversation", before=True)

        assert ctrl.agent.meta["turn"] == 1
        assert len(read_transcript(ctrl)) == len(items) - removed
        kept = read_transcript(ctrl)
        assert kept[-1]["role"] == "harness" and kept[-1]["content"].startswith("[harness] turn 1 |")
        assert not any(item.get("content") == "task 2" for item in kept)

        assert ctrl.rewind(1, "conversation", before=True) == len(kept)
        final = read_transcript(ctrl)
        assert final == []
        assert ctrl.agent.meta["turn"] == 0
    finally:
        server.close()


def test_steer_injects_message_before_next_model_call(tmp_path):
    server = FakeModelServer([tool_call_response("echo one"), text_response("ack")])
    try:
        ctrl = make_controller(server, tmp_path)
        server.on_request = lambda n, payload: ctrl.steer("换个方向") if n == 1 else None

        status, reply = ctrl.send("task")

        assert status == "done"
        assert reply == "ack"
        assert len(server.requests) == 2
        assert any("换个方向" in str(m.get("content")) for m in server.requests[1]["messages"])
    finally:
        server.close()


def test_interrupt_kills_active_bash_and_stops_loop(tmp_path):
    server = FakeModelServer([tool_call_response("sleep 10", timeout_s=60), text_response("should not run")])
    try:
        ctrl = make_controller(server, tmp_path)
        tool_started = threading.Event()

        def observer(event: str, data: dict[str, Any]) -> None:
            if event == "tool_start":
                tool_started.set()

        ctrl.agent.observer = observer
        thread = ctrl.send_async("task")
        assert tool_started.wait(timeout=5)
        ctrl.interrupt()
        thread.join(timeout=8)

        assert not thread.is_alive()
        assert ctrl.last_result == ("interrupted", "")
        assert len(server.requests) == 1
        items = read_transcript(ctrl)
        assert any("[interrupted]" in (item.get("content") or "") for item in items)
    finally:
        server.close()


def test_rewind_is_conversation_only_and_does_not_restore_files(tmp_path):
    marker = tmp_path / "marker.txt"
    command = f"echo dirty > '{marker.as_posix()}'"
    server = FakeModelServer([tool_call_response(command), text_response("done")])
    try:
        ctrl = make_controller(server, tmp_path)
        assert ctrl.send("task")[0] == "done"
        assert marker.read_text(encoding="utf-8").strip() == "dirty"

        ctrl.rewind(1)

        assert marker.exists()
        assert marker.read_text(encoding="utf-8").strip() == "dirty"
    finally:
        server.close()


def stable_history(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize cumulative counters, wall-clock timings and bash exit durations."""
    out: list[dict[str, Any]] = []
    for item in items:
        copied = dict(item)
        content = str(copied.get("content", ""))
        if copied.get("role") == "harness":
            # rewind() only resets turn; cumulative token counters and elapsed keep growing.
            content = re.sub(r" \| total in .*$", "", content)
        copied["content"] = re.sub(r"\[exit (\d+), \d+\.\d+s\]", r"[exit \1, Xs]", content)
        out.append(copied)
    return out


def test_rewind_then_rerun_produces_consistent_history(tmp_path):
    server = FakeModelServer(
        [tool_call_response("echo one"), text_response("first done"), text_response("first done")]
    )
    try:
        ctrl = make_controller(server, tmp_path)
        assert ctrl.send("task")[0] == "done"
        before = read_transcript(ctrl)
        assert ctrl.rewind(1) == 2

        # Re-running the same turn from the rewound point with the same reply
        # reproduces turn 2's transcript exactly (modulo wall-clock timings).
        assert ctrl.send("")[0] == "done"
        after = read_transcript(ctrl)

        assert stable_history(after) == stable_history(before)
        assert ctrl.agent.meta["turn"] == 2
        assert len(server.requests) == 3
        assert server.requests[2] == server.requests[1]
    finally:
        server.close()


def test_rewind_unknown_turn_raises(tmp_path):
    server = FakeModelServer([text_response("done")])
    try:
        ctrl = make_controller(server, tmp_path)
        assert ctrl.send("task")[0] == "done"
        try:
            ctrl.rewind(99)
        except ValueError:
            pass
        else:
            raise AssertionError("expected ValueError for unknown turn")
    finally:
        server.close()

"""Offline tests for 400 input repair, harness notes, and empty-reply retries."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fakes import FakeModelServer, text_response
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider, Provider


def make_agent(server: FakeModelServer, tmp_path: Any, **kwargs: Any) -> Agent:
    provider = ChatCompletionsProvider(
        server.url, "fake-model", max_retries=kwargs.pop("max_retries", 0), retry_base_s=0.01
    )
    return Agent(tmp_path / "session", provider, **kwargs)


def seed(session: Path, items: list[dict[str, Any]]) -> None:
    session.mkdir(parents=True, exist_ok=True)
    (session / "transcript.json").write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")


def test_effort_400_does_not_rewrite_context(tmp_path):
    server = FakeModelServer([text_response("unused")])
    server.status_for_request = lambda n, payload: 400
    server.rejection_body = "unsupported value for reasoning_effort"
    try:
        agent = make_agent(server, tmp_path)
        seed(
            agent.session,
            [{"role": "assistant", "content": "hi", "thinking": "secret", "thinking_signature": "sig"}],
        )
        status, reply = agent.run("ping")

        assert status == "error"
        assert "HTTP 400" in reply
        assert agent.meta["reasoning_strips"] == 0
        assert len(server.requests) == 1
        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert any(it.get("thinking") == "secret" for it in saved)
        assert not any("[harness]" in str(it.get("content")) for it in saved)
        assert not agent.journal.read()
    finally:
        server.close()


def test_reasoning_400_strips_and_explains_in_harness_note(tmp_path):
    server = FakeModelServer([text_response("ok")])
    server.status_for_request = lambda n, payload: 400 if n == 1 else 200
    server.rejection_body = "invalid encrypted reasoning signature"
    try:
        agent = make_agent(server, tmp_path)
        seed(
            agent.session,
            [
                {"role": "user", "content": "earlier"},
                {"role": "assistant", "content": "hi", "thinking": "secret", "thinking_signature": "sig"},
                {"type": "reasoning", "id": "rs_1", "summary": "hidden"},
            ],
        )
        events: list[str] = []
        agent.observer = lambda kind, data: events.append(kind)
        status, reply = agent.run("ping")

        assert status == "done"
        assert reply == "ok"
        assert len(server.requests) == 2
        assert agent.meta["reasoning_strips"] >= 3
        assert "reasoning_stripped" in events
        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert not any("thinking" in it or it.get("type") == "reasoning" for it in saved)
        assert any("[harness]" in str(it.get("content")) and "推理" in str(it.get("content")) for it in saved)
        assert any(row["kind"] == "reasoning_strip" for row in agent.journal.read())
    finally:
        server.close()


def test_empty_reply_retries_without_blank_assistant_turn(tmp_path):
    blank = text_response("")
    server = FakeModelServer([blank, blank, text_response("final")])
    try:
        agent = make_agent(server, tmp_path)
        retries: list[dict[str, Any]] = []
        agent.observer = lambda kind, data: retries.append(data) if kind == "retry" else None
        status, reply = agent.run("ping")

        assert status == "done"
        assert reply == "final"
        assert len(server.requests) == 3
        assert agent.meta["model_calls"] == 3
        assert len(retries) == 2
        assert len(agent.trace.read()) == 3
        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assistants = [it for it in saved if it.get("role") == "assistant"]
        assert len(assistants) == 1 and assistants[0]["content"] == "final"
    finally:
        server.close()


def test_three_empty_replies_stop_without_blank_assistant_turn(tmp_path):
    server = FakeModelServer([text_response(""), text_response(""), text_response("")])
    try:
        agent = make_agent(server, tmp_path)
        status, reply = agent.run("ping")

        assert status == "error"
        assert "空回复" in reply
        assert agent.meta["model_calls"] == 3
        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert not any(it.get("role") == "assistant" for it in saved)
    finally:
        server.close()


def test_input_transformations_logged_and_pruned(tmp_path):
    response = text_response("ok")
    response["input_transformations"] = [{"type": "reasoning", "id": "rs_old", "action": "removed"}]
    server = FakeModelServer([response])
    try:
        agent = make_agent(server, tmp_path)
        seed(
            agent.session,
            [
                {"role": "user", "content": "earlier"},
                {"type": "reasoning", "id": "rs_old"},
                {"type": "reasoning", "id": "rs_new"},
            ],
        )
        status, reply = agent.run("ping")

        assert status == "done"
        assert reply == "ok"
        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert not any(it.get("id") == "rs_old" for it in saved)
        assert any(it.get("id") == "rs_new" for it in saved)
        assert any(row["kind"] == "input_transformations" for row in agent.journal.read())
    finally:
        server.close()


def test_prune_transformations_respects_new_ids():
    items = [
        {"type": "reasoning", "id": "rs_old"},
        {"type": "reasoning", "id": "rs_new"},
    ]
    entries = [
        {"type": "reasoning", "id": "rs_old", "action": "removed"},
        {"type": "reasoning", "id": "rs_new", "action": "removed"},
    ]
    assert Provider.prune_transformations(items, entries, {"rs_new"}) == 1
    assert [it["id"] for it in items] == ["rs_new"]

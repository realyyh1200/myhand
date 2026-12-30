"""Offline tests for fallback compaction on context overflow."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fakes import FakeModelServer, text_response
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider


def make_agent(server: FakeModelServer, tmp_path: Any, observer: Any = None, session: Path | None = None) -> Agent:
    provider = ChatCompletionsProvider(server.url, "fake-model", max_retries=0)
    return Agent(session or tmp_path / "session", provider, observer=observer)


def bootstrap(tmp_path: Any, session: Path | None = None) -> None:
    server = FakeModelServer([text_response("a long earlier reply " * 100)])
    try:
        assert make_agent(server, tmp_path, session=session).run("first task")[0] == "done"
    finally:
        server.close()


def test_context_overflow_triggers_fallback_compaction(tmp_path):
    events: list[Any] = []
    bootstrap(tmp_path)
    server = FakeModelServer([text_response("SUMMARY OF EARLIER WORK"), text_response("done")])
    server.rejection_body = "This model's maximum context length is 8192 tokens; reduce the length"
    server.status_for_request = lambda n, payload: 400 if n == 1 else 200
    try:
        agent = make_agent(server, tmp_path, observer=lambda e, d: events.append((e, d)))
        status, reply = agent.run("next task")

        assert status == "done"
        assert reply == "done"
        assert agent.meta["compactions"] == 1
        assert agent.meta["rollbacks"] == 0
        assert any(e == "compaction" for e, _ in events)
        assert len(server.requests) == 3
        assert server.requests[1]["tools"] == []
        final_messages = server.requests[2]["messages"]
        assert any("SUMMARY OF EARLIER WORK" in str(m.get("content")) for m in final_messages)
        assert all("a long earlier reply" not in str(m.get("content")) for m in final_messages)
    finally:
        server.close()


def test_compaction_archives_full_history(tmp_path):
    events: list[Any] = []
    bootstrap(tmp_path)
    server = FakeModelServer([text_response("SUMMARY OF EARLIER WORK"), text_response("done")])
    server.rejection_body = "This model's maximum context length is 8192 tokens; reduce the length"
    server.status_for_request = lambda n, payload: 400 if n == 1 else 200
    try:
        agent = make_agent(server, tmp_path, observer=lambda e, d: events.append((e, d)))
        agent.start("next task")
        before = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert agent.run(None)[0] == "done"

        compaction = [d for e, d in events if e == "compaction"]
        assert len(compaction) == 1
        archive = Path(compaction[0]["archive"])
        assert archive.parent == agent.session / "log" / "outputs"
        assert archive.name.startswith("compaction-") and archive.suffix == ".json"
        assert json.loads(archive.read_text(encoding="utf-8")) == {"items": before}
        assert any("a long earlier reply" in str(item.get("content")) for item in before)
        assert not list(archive.parent.glob("*.tmp"))
    finally:
        server.close()


def test_compaction_journal_and_out_of_tree_content_trace(tmp_path, monkeypatch, capsys):
    from myhand.cli import main
    from myhand.runtime.calltrace import blob_hash

    home = Path(os.environ["MYHAND_HOME"])
    sessions = home / "sessions"
    monkeypatch.setenv("MYHAND_SESSION_DIR", str(sessions))
    session = sessions / "20260101-120000"
    bootstrap(tmp_path, session)
    server = FakeModelServer([text_response("SUMMARY OF EARLIER WORK"), text_response("done")])
    server.rejection_body = "maximum context length exceeded"
    server.status_for_request = lambda n, payload: 400 if n == 1 else 200
    try:
        agent = make_agent(server, tmp_path, session=session)
        agent.start("next task")
        before = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert agent.run(None)[0] == "done"

        assert agent.content_trace.dir == home / "trace" / session.name
        assert agent.session not in agent.content_trace.dir.parents
        journal = agent.journal.read()
        assert [e["kind"] for e in journal] == ["compaction_start", "compaction"]
        comp = journal[-1]
        archive = Path(comp["archive"])
        assert json.loads(archive.read_text(encoding="utf-8")) == {"items": before}
        compacted = json.loads(agent.transcript_path.read_text(encoding="utf-8"))[:comp["new_items"]]
        assert comp["old_items"] == len(before) and comp["new_items"] == 3
        assert comp["saved_tokens"] == comp["tokens_before"] - comp["tokens_after"]
        assert comp["tokens_before"] > comp["tokens_after"]

        edits = agent.content_trace.read_edits()
        blobs = agent.content_trace.read_blobs()
        assert len(edits) == 1 and edits[0]["when"] == "compaction"
        assert all(blob_hash(v) == h for h, v in blobs.items())
        assert [blobs[h] for h in edits[0]["removed"]] == before[:-2]
        assert [blobs[h] for h in edits[0]["after"]] == compacted
        assert "compaction-" not in agent.transcript_path.read_text(encoding="utf-8")

        cfg = tmp_path / "config.json"
        cfg.write_text("{}", encoding="utf-8")
        assert main(["trace", session.name, "--compactions", "--config", str(cfg)]) == 0
        assert comp["archive"] in capsys.readouterr().out

        assert main(["trace", session.name, "--show", edits[0]["removed"][0][:12], "--config", str(cfg)]) == 0
        assert "first task" in capsys.readouterr().out

        assert main(["trace", session.name, "--verify", "--config", str(cfg)]) == 0
        assert "0 bad hashes, 0 missing refs" in capsys.readouterr().out
    finally:
        server.close()


def test_non_overflow_400_does_not_compact(tmp_path):
    server = FakeModelServer([text_response("unused")])
    server.rejection_body = "invalid tool parameters"
    server.status_for_request = lambda n, payload: 400
    try:
        agent = make_agent(server, tmp_path)
        status, _ = agent.run("first task")

        assert status == "error"
        assert agent.meta["compactions"] == 0
        assert len(server.requests) == 1
    finally:
        server.close()


def test_compaction_failure_returns_error(tmp_path):
    bootstrap(tmp_path)
    server = FakeModelServer([text_response("unused")])
    server.rejection_body = "maximum context length exceeded"
    server.status_for_request = lambda n, payload: 400
    try:
        agent = make_agent(server, tmp_path)
        status, _ = agent.run("next task")

        assert status == "error"
        assert agent.meta["compactions"] == 0
        assert len(server.requests) == 2
    finally:
        server.close()


def test_compaction_then_still_overflowing_returns_error_without_loop(tmp_path):
    """Compaction succeeds but the next request still gets 400: stop, do not compact again."""
    events: list[Any] = []
    bootstrap(tmp_path)
    server = FakeModelServer([text_response("SUMMARY OF EARLIER WORK"), text_response("unused")])
    server.rejection_body = "This model's maximum context length is 8192 tokens; reduce the length"
    server.status_for_request = lambda n, payload: 400 if n in (1, 3) else 200
    try:
        agent = make_agent(server, tmp_path, observer=lambda e, d: events.append((e, d)))
        status, reply = agent.run("next task")

        assert status == "error"
        assert reply
        assert agent.meta["compactions"] == 1
        assert agent.meta["rollbacks"] == 0
        assert len(server.requests) == 3
        assert server.requests[1]["tools"] == []
        assert sum(1 for e, _ in events if e == "compaction") == 1
        # The compacted history was accepted by the API and stays on disk as-is.
        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert any("SUMMARY OF EARLIER WORK" in str(m.get("content")) for m in saved)
        assert all("a long earlier reply" not in str(m.get("content")) for m in saved)
    finally:
        server.close()


def test_compacted_history_is_reused_on_next_run(tmp_path):
    bootstrap(tmp_path)
    server = FakeModelServer([text_response("SUMMARY OF EARLIER WORK")])
    server.rejection_body = "maximum context length exceeded"
    server.status_for_request = lambda n, payload: 400 if n == 1 else 200
    try:
        agent = make_agent(server, tmp_path)
        assert agent.run("next task")[0] == "error"
    finally:
        server.close()

    followup = FakeModelServer([text_response("done")])
    try:
        agent2 = make_agent(followup, tmp_path)
        assert agent2.run("try again")[0] == "done"
        messages = followup.requests[0]["messages"]
        assert any("SUMMARY OF EARLIER WORK" in str(m.get("content")) for m in messages)
        assert all("a long earlier reply" not in str(m.get("content")) for m in messages)
    finally:
        followup.close()

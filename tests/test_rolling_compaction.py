"""Offline tests for opt-in rolling summaries and compaction settings."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fakes import FakeModelServer, text_response
from myhand.config import ConfigError, load_config
from myhand.runtime import compaction
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider


def make_agent(
    server: FakeModelServer,
    tmp_path: Any,
    *,
    compaction_cfg: dict[str, Any] | None = None,
    context_window: int | None = None,
    session: Path | None = None,
) -> Agent:
    provider = ChatCompletionsProvider(server.url, "fake-model", max_retries=0)
    return Agent(
        session or tmp_path / "session",
        provider,
        compaction_cfg=compaction_cfg,
        context_window=context_window,
    )


def seed(session: Path, items: list[dict[str, Any]]) -> None:
    session.mkdir(parents=True, exist_ok=True)
    (session / "transcript.json").write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")


def long_history() -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": "early task " + "x" * 1000},
        {"role": "assistant", "content": "early reply " + "y" * 1000},
        {"role": "harness", "content": "[harness] turn 2 | context ~500 tokens"},
        {"role": "user", "content": "recent task " + "z" * 600},
        {"role": "assistant", "content": "recent reply " + "w" * 600},
    ]


def test_compaction_validate_and_settings():
    assert compaction.validate(None) == {}
    assert compaction.settings(None)["enabled"] is False
    with pytest.raises(ValueError, match="unknown compaction setting"):
        compaction.validate({"unknown": 1})
    with pytest.raises(ValueError, match="enabled"):
        compaction.validate({"enabled": "yes"})
    with pytest.raises(ValueError, match="positive safe integer"):
        compaction.validate({"threshold_tokens": 0})
    with pytest.raises(ValueError, match="model_overrides"):
        compaction.validate({"model_overrides": {"bad-key": {"reserve_tokens": 1}}})
    with pytest.raises(ValueError, match="only accept token budgets"):
        compaction.validate({"model_overrides": {"chat/fake": {"enabled": True}}})

    raw = {
        "enabled": True,
        "threshold_tokens": 5000,
        "model_overrides": {"chat/fake-model": {"threshold_tokens": 1000, "reserve_tokens": 500}},
    }
    resolved = compaction.settings(raw, "chat", "fake-model")
    assert resolved["enabled"] is True and resolved["threshold_tokens"] == 1000
    assert resolved["reserve_tokens"] == 500 and resolved["keep_recent_tokens"] == 20000
    assert compaction.threshold(resolved, 20000) == 1000
    assert compaction.threshold({**compaction.DEFAULTS, "threshold_tokens": None}, 20000) == 3616


def test_config_parses_compaction(tmp_path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"compaction": {"enabled": True, "threshold_tokens": 2000}}), encoding="utf-8")
    cfg = load_config(cfg_file, require_key=False)
    assert cfg.compaction["enabled"] is True and cfg.compaction["threshold_tokens"] == 2000

    cfg_file.write_text(json.dumps({"compaction": {"enabled": "yes"}}), encoding="utf-8")
    with pytest.raises(ConfigError, match="compaction"):
        load_config(cfg_file, require_key=False)


def test_prepare_respects_tool_pairs_and_recent_budget():
    items = [
        {"role": "user", "content": "older task " + "a" * 400},
        {"role": "assistant", "content": "older reply " + "b" * 400},
        {"role": "user", "content": "current task"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c1", "name": "bash", "arguments": {"command": "echo hi"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "hi"},
    ]
    prepared = compaction.prepare(items, 10)
    assert prepared is not None
    assert prepared["cut"] == 2
    assert prepared["history"] == items[:2]
    assert prepared["kept"] == items[2:]

    unpaired = [*items[:-1]]
    assert compaction.prepare(unpaired, 10) is None


def test_prompt_uses_structured_template_and_serializes_tools():
    items = [
        {"role": "user", "content": "do the thing"},
        {
            "role": "assistant",
            "content": "working",
            "thinking": "PRIVATE",
            "tool_calls": [{"id": "c1", "name": "bash", "arguments": {"command": "echo hi"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "hi"},
    ]
    body = compaction.prompt(items, previous="OLD SUMMARY", split=True)
    assert "<conversation>" in body and "</conversation>" in body
    assert "<previous-summary>\nOLD SUMMARY\n</previous-summary>" in body
    assert "[助手工具调用]: bash" in body and "[工具结果]: hi" in body
    assert "PRIVATE" not in body
    assert "原始请求" in body and "继续所需上下文" in body
    assert compaction.FORMAT.splitlines()[1] == "## 目标"


def test_rolling_summary_replaces_old_history_and_keeps_recent_native_items(tmp_path):
    history = long_history()
    server = FakeModelServer([text_response("STRUCTURED SUMMARY"), text_response("final")])
    try:
        agent = make_agent(
            server,
            tmp_path,
            compaction_cfg={"enabled": True, "threshold_tokens": 100, "keep_recent_tokens": 200},
        )
        seed(agent.session, history)
        status, reply = agent.run("continue")
        assert status == "done" and reply == "final"
        assert agent.meta["compactions"] == 1
        assert len(server.requests) == 2  # rolling compaction runs before the main call
        assert server.requests[0]["tools"] == []
        assert "max_tokens" in server.requests[0]

        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert compaction.PREFIX in saved[0]["content"] and "STRUCTURED SUMMARY" in saved[0]["content"]
        assert "early reply" not in json.dumps(saved, ensure_ascii=False)
        assert any("recent reply" in str(it.get("content")) for it in saved)
        journal = agent.journal.read()
        assert [e["kind"] for e in journal] == ["compaction_start", "compaction"]
        assert journal[0]["reason"] == "threshold"
        archive = Path(journal[1]["archive"])
        assert json.loads(archive.read_text(encoding="utf-8"))["items"] == [
            *history,
            {"role": "user", "content": "continue", "origin": "user"},
        ]
    finally:
        server.close()


def test_compaction_disabled_does_not_summarize_ordinary_history(tmp_path):
    server = FakeModelServer([text_response("ok")])
    try:
        agent = make_agent(server, tmp_path)
        seed(agent.session, long_history())
        status, reply = agent.run("continue")
        assert status == "done" and reply == "ok"
        assert len(server.requests) == 1
        assert agent.meta["compactions"] == 0
        assert not agent.journal.read()
    finally:
        server.close()


def test_split_summary_summarizes_current_turn_prefix(tmp_path):
    items = [
        {"role": "user", "content": "old " + "a" * 800},
        {"role": "assistant", "content": "old reply " + "b" * 800},
        {"role": "user", "content": "new task " + "c" * 800},
        {"role": "assistant", "content": "working " + "d" * 800},
        {"role": "tool", "tool_call_id": "c1", "content": "output " + "e" * 800},
    ]
    # Make the cut land on the assistant turn inside the recent task.
    previous_summary = compaction.PREFIX + "prev" + compaction.SUFFIX
    server = FakeModelServer([text_response("history summary"), text_response("prefix summary"), text_response("done")])
    try:
        agent = make_agent(
            server,
            tmp_path,
            compaction_cfg={"enabled": True, "threshold_tokens": 100, "keep_recent_tokens": 400},
        )
        seed(agent.session, [{"role": "user", "content": previous_summary}, *items])
        assert agent.run("go")[0] == "done"
        assert agent.meta["compactions"] == 1
        prompts = [
            r["messages"][1]["content"] for r in server.requests
            if r["messages"][0]["content"].startswith("你是对话摘要助手")
        ]
        assert len(prompts) == 2
        assert any("原始请求" in p for p in prompts)
        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert "## 当前任务（早期消息）" in saved[0]["content"]
    finally:
        server.close()


def test_failed_summary_keeps_original_history(tmp_path):
    history = long_history()
    server = FakeModelServer([text_response(""), text_response("ok")])
    try:
        agent = make_agent(
            server,
            tmp_path,
            compaction_cfg={"enabled": True, "threshold_tokens": 100, "keep_recent_tokens": 200},
        )
        seed(agent.session, history)
        status, reply = agent.run("continue")
        assert status == "done" and reply == "ok"
        assert agent.meta["compactions"] == 0
        assert any(e["kind"] == "compaction_failed" for e in agent.journal.read())
        saved = json.loads(agent.transcript_path.read_text(encoding="utf-8"))
        assert any("early reply" in str(it.get("content")) for it in saved)
    finally:
        server.close()


def test_status_line_uses_usage_checkpoint(tmp_path):
    server = FakeModelServer([text_response("ok")])
    try:
        agent = make_agent(server, tmp_path)
        assert agent.run("ping")[0] == "done"
        baseline = agent.meta["compaction_usage"]
        assert baseline["tokens"] == 120 and baseline["count"] == 1
        before = compaction.context_tokens(agent)
        agent.items.append({"role": "user", "content": "a" * 40})
        assert compaction.context_tokens(agent) > before
        assert "/ 128,000" not in agent.status_line()
    finally:
        server.close()

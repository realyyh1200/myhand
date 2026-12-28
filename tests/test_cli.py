"""Offline tests for the headless CLI against a scripted local model server."""

from __future__ import annotations

import io
import json
import sys

import pytest

from fakes import FakeModelServer, text_response, tool_call_response
from myhand.cli import main
from myhand.config import CONFIG_ENV

ENV_NAMES = (
    CONFIG_ENV,
    "MYHAND_BASE_URL",
    "MYHAND_MODEL",
    "MYHAND_API_KEY",
    "MYHAND_API_KEY_ENV",
    "MYHAND_MAX_TURNS",
    "MYHAND_MAX_COST_USD",
    "MYHAND_SESSION_DIR",
)


@pytest.fixture
def clean_env(monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def test_headless_run_uses_config_and_prints_progress(tmp_path, clean_env, capsys):
    server = FakeModelServer([tool_call_response("echo hi"), text_response("done")])
    try:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")

        rc = main(["-p", "say hi", "--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()

        assert rc == 0
        assert captured.out.strip() == "done"
        assert "$ echo hi" in captured.err
        assert "[harness] turn" in captured.err
        assert len(server.requests) == 2
        assert server.requests[0]["model"] == "fake-model"
        assert (tmp_path / "sess" / "transcript.json").exists()
    finally:
        server.close()


def test_auth_header_sent_but_never_printed(tmp_path, clean_env, monkeypatch, capsys):
    server = FakeModelServer([text_response("ok")])
    try:
        monkeypatch.setenv("MYHAND_API_KEY", "sk-never-log-this")
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")

        rc = main(["-p", "ping", "--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()

        assert rc == 0
        assert server.authorizations == ["Bearer sk-never-log-this"]
        assert "sk-never-log-this" not in captured.out
        assert "sk-never-log-this" not in captured.err
    finally:
        server.close()


def test_missing_key_returns_config_error(tmp_path, clean_env, capsys):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"base_url": "https://api.deepseek.com"}), encoding="utf-8")

    rc = main(["-p", "ping", "--config", str(cfg_path)])

    assert rc == 2
    assert "config error" in capsys.readouterr().err


def test_interactive_repl_runs_multiple_tasks_and_commands(tmp_path, clean_env, monkeypatch, capsys):
    server = FakeModelServer([tool_call_response("echo hi"), text_response("first done"), text_response("second done")])
    try:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
        monkeypatch.setattr(sys, "stdin", io.StringIO("/help\n/steer 插话内容\nfirst task\nsecond task\n/exit\n"))

        rc = main(["--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()

        assert rc == 0
        assert captured.out.splitlines() == ["first done", "second done"]
        assert "交互模式" in captured.err and "myhand> " in captured.err
        assert "$ echo hi" in captured.err and "已排队插话" in captured.err
        assert "插话内容" in str(server.requests[0]["messages"])
    finally:
        server.close()


def test_interactive_repl_rewind_and_eof(tmp_path, clean_env, monkeypatch, capsys):
    server = FakeModelServer([text_response("one"), text_response("two")])
    try:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
        monkeypatch.setattr(sys, "stdin", io.StringIO("first\n/rewind 1\nsecond\n"))

        rc = main(["--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()

        assert rc == 0
        assert "已仅对话回退" in captured.err and "文件未恢复" in captured.err
        assert captured.out.splitlines() == ["one", "two"]
    finally:
        server.close()

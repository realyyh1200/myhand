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
        assert captured.err.count("[harness] turn") == 1
        assert "[harness] turn 2" in captured.err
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


def test_interactive_requires_terminal(tmp_path, clean_env, capsys):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({"base_url": "https://api.deepseek.com", "api_key": "test-key"}), encoding="utf-8"
    )

    rc = main(["--config", str(cfg_path)])

    assert rc == 2
    assert "交互会话需要终端" in capsys.readouterr().err


def test_interactive_repl_runs_multiple_tasks_and_commands(
    tmp_path, clean_env, monkeypatch, capsys, scripted_repl
):
    server = FakeModelServer([tool_call_response("echo hi"), text_response("first done"), text_response("second done")])
    try:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
        monkeypatch.setattr(sys, "stdin", io.StringIO("/help\n/steer 插话内容\nfirst task\nsecond task\n/exit\n"))

        rc = scripted_repl(["--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()

        assert rc == 0
        assert captured.out == ""
        assert captured.err.count("first done") == 1 and captured.err.count("second done") == 1
        assert "交互模式" in captured.err and "myhand> " in captured.err
        assert "$ echo hi" in captured.err and "已排队插话" in captured.err
        assert "插话内容" in str(server.requests[0]["messages"])
    finally:
        server.close()


def test_interactive_repl_image_command(tmp_path, clean_env, monkeypatch, capsys, scripted_repl):
    server = FakeModelServer([text_response("收到图片")])
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    image = tmp_path / "dot.png"
    image.write_bytes(png)
    try:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
        stdin = f"/image {image.as_posix()} 看看这张图\n/exit\n"
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))

        rc = scripted_repl(["--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()

        assert rc == 0
        assert captured.out == "" and captured.err.count("收到图片") == 1
        assert "data:image/png;base64," in json.dumps(server.requests[0])
        blobs = list((tmp_path / "sess" / "image-blobs").iterdir())
        assert len(blobs) == 1 and blobs[0].read_bytes() == png
    finally:
        server.close()


def test_interactive_repl_rewind_both_restores_files(
    tmp_path, clean_env, monkeypatch, capsys, scripted_repl
):
    work = tmp_path / "work"
    work.mkdir()
    target = work / "a.txt"
    target.write_text("v1", encoding="utf-8")
    cmd = f"echo dirty > '{target.as_posix()}'"
    server = FakeModelServer([tool_call_response("echo hi"), tool_call_response(cmd), text_response("done")])
    try:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
        monkeypatch.setattr(sys, "stdin", io.StringIO("task\n/rewind 1 both\n/exit\n"))

        rc = scripted_repl(
            [
                "--config", str(cfg_path),
                "--session", str(tmp_path / "sess"),
                "--workdir", str(work),
            ]
        )
        captured = capsys.readouterr()

        assert rc == 0
        assert "已回退对话与文件" in captured.err
        assert target.read_text(encoding="utf-8") == "v1"
    finally:
        server.close()


def test_interactive_repl_rewind_and_eof(tmp_path, clean_env, monkeypatch, capsys, scripted_repl):
    server = FakeModelServer([text_response("one"), text_response("two")])
    try:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
        monkeypatch.setattr(sys, "stdin", io.StringIO("first\n/rewind 1\nsecond\n"))

        rc = scripted_repl(["--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()

        assert rc == 0
        assert "已仅对话回退" in captured.err and "文件未恢复" in captured.err
        assert captured.out == ""
        assert captured.err.count("one") == 1 and captured.err.count("two") == 1
    finally:
        server.close()


def test_interactive_repl_streams_reply_once_without_stdout_stderr_split(
    tmp_path, clean_env, monkeypatch, capsys, scripted_repl
):
    server = FakeModelServer([tool_call_response("echo hi"), text_response("TURN1_DONE")])
    try:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
        monkeypatch.setattr(sys, "stdin", io.StringIO("task\n/exit\n"))

        rc = scripted_repl(["--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()

        assert rc == 0
        assert captured.out == ""
        assert captured.err.count("TURN1_DONE") == 1
        assert captured.err.count("[harness] turn") == 1
        assert "[harness] turn 2" in captured.err
        assert "[harness] turn 1" not in captured.err
        assert "$ echo hi" in captured.err
    finally:
        server.close()


def test_interactive_repl_shows_error_reason(tmp_path, clean_env, monkeypatch, capsys, scripted_repl):
    server = FakeModelServer([text_response("unused")])
    server.status_for_request = lambda n, payload: 401
    try:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
        monkeypatch.setattr(sys, "stdin", io.StringIO("task\n/exit\n"))

        rc = scripted_repl(["--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()

        assert rc == 0
        assert captured.out == ""
        assert "stopped (error):" in captured.err and "401" in captured.err
    finally:
        server.close()


def test_mcp_subcommand_routes_to_mcp_cli(capsys):
    assert main(["mcp"]) == 0
    assert "no MCP servers configured" in capsys.readouterr().out


def test_interactive_trust_prompt_loads_project_instructions(
    tmp_path, clean_env, monkeypatch, capsys, scripted_repl
):
    (tmp_path / "AGENTS.md").write_text("PROJECT_ONLY_RULE", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    server = FakeModelServer([text_response("ok")])
    try:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
        monkeypatch.setattr(sys, "stdin", io.StringIO("y\ntask\n/exit\n"))

        rc = scripted_repl(["--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()

        assert rc == 0
        assert "是否信任" in captured.err
        assert "PROJECT_ONLY_RULE" in json.dumps(server.requests[0]["messages"])
    finally:
        server.close()


def test_headless_untrusted_folder_warns_and_omits_instructions(tmp_path, clean_env, monkeypatch, capsys):
    (tmp_path / "AGENTS.md").write_text("PROJECT_ONLY_RULE", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    server = FakeModelServer([text_response("ok")])
    try:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")

        rc = main(["-p", "task", "--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()

        assert rc == 0 and captured.out.strip() == "ok"
        assert "目录未受信任" in captured.err
        assert "PROJECT_ONLY_RULE" not in str(server.requests[0]["messages"][0]["content"])
    finally:
        server.close()

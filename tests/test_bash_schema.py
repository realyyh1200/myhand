"""Offline tests for the FreeHand-aligned bash tool schema."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fakes import FakeModelServer, text_response
from myhand.cli import main
from myhand.config import CONFIG_ENV
from myhand.runtime.agent import Agent, tool_specs
from myhand.runtime.providers import AnthropicProvider, ChatCompletionsProvider


@pytest.fixture
def clean_env(monkeypatch):
    for name in (CONFIG_ENV, "MYHAND_BASE_URL", "MYHAND_MODEL", "MYHAND_API_KEY", "MYHAND_API_KEY_ENV"):
        monkeypatch.delenv(name, raising=False)


def test_interactive_schema_requires_description_and_forbids_extra_fields():
    spec = tool_specs("tester", interactive=True)[0]
    fn = spec["function"]
    params = fn["parameters"]

    assert fn["name"] == "bash"
    assert "bash -lc" in fn["description"] and "tester" in fn["description"] and "nohup CMD > LOG 2>&1 &" in fn["description"]
    assert set(params["required"]) == {"command", "description"}
    assert params["additionalProperties"] is False
    assert params["properties"]["timeout_s"]["description"]
    hint = params["properties"]["description"]["description"]
    assert "主动语态" in hint and "不要复述命令文本" in hint and "列出当前目录文件" in hint


def test_headless_schema_only_requires_command():
    params = tool_specs(interactive=False)[0]["function"]["parameters"]
    assert params["required"] == ["command"]
    assert params["additionalProperties"] is False
    assert "description" not in params["properties"]


def test_anthropic_payload_preserves_schema_constraints(tmp_path):
    server = FakeModelServer()
    try:
        provider = AnthropicProvider(server.url, "claude-a", api_key="sk-test", max_retries=0)
        payload = provider._payload("system", [{"role": "user", "content": "hi"}], tool_specs())
        tool = payload["tools"][0]
        assert tool["name"] == "bash" and "input_schema" in tool
        assert set(tool["input_schema"]["required"]) == {"command", "description"}
        assert tool["input_schema"]["additionalProperties"] is False
    finally:
        server.close()


def test_agent_run_can_switch_between_headless_and_interactive(tmp_path):
    server = FakeModelServer([text_response("one"), text_response("two")])
    try:
        agent = Agent(tmp_path / "session", ChatCompletionsProvider(server.url, "fake", max_retries=0),
                      interactive=False)
        assert agent.run("first")[0] == "done"
        assert server.requests[0]["tools"][0]["function"]["parameters"]["required"] == ["command"]

        assert agent.run("second", interactive=True)[0] == "done"
        assert set(server.requests[1]["tools"][0]["function"]["parameters"]["required"]) == {"command", "description"}
    finally:
        server.close()


def test_cli_headless_uses_headless_schema_and_repl_uses_interactive(
    tmp_path, clean_env, monkeypatch, capsys, scripted_repl
):
    monkeypatch.chdir(tmp_path)
    server = FakeModelServer([text_response("headless"), text_response("repl")])
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
    try:
        assert main(["-p", "task", "--config", str(cfg), "--session", str(tmp_path / "s1")]) == 0
        capsys.readouterr()
        assert server.requests[0]["tools"][0]["function"]["parameters"]["required"] == ["command"]

        monkeypatch.setattr(sys, "stdin", io.StringIO("task\n/exit\n"))
        assert scripted_repl(["--config", str(cfg), "--session", str(tmp_path / "s2")]) == 0
        capsys.readouterr()
        assert set(server.requests[1]["tools"][0]["function"]["parameters"]["required"]) == {"command", "description"}
    finally:
        server.close()


def test_find_bash_rejects_wsl_launcher_and_honors_override(monkeypatch, tmp_path):
    from myhand.runtime import osutil

    monkeypatch.setattr(osutil, "WINDOWS", True)
    fake = tmp_path / "bash.exe"
    fake.write_bytes(b"")
    monkeypatch.setenv(osutil.BASH_ENV, str(fake))
    assert osutil.find_bash() == str(fake)

    monkeypatch.setenv(osutil.BASH_ENV, r"C:\Windows\System32\bash.exe")
    assert osutil.find_bash() is None

    monkeypatch.setenv(osutil.BASH_ENV, str(tmp_path / "missing.exe"))
    assert osutil.find_bash() is None


def test_bash_env_and_argv_guard_windows_quirks(monkeypatch):
    from myhand.runtime import osutil

    monkeypatch.setattr(osutil, "WINDOWS", True)
    assert osutil.bash_env({})["CHERE_INVOKING"] == "1"
    env = osutil.bash_env({})
    argv = osutil.bash_argv("bash.exe", "echo ok", env)
    assert argv == ["bash.exe", "-lc", osutil._EVAL]
    assert env[osutil.COMMAND_ENV] == "echo ok"

    long_env = osutil.bash_env({})
    command = "echo " + "a" * 31000
    argv = osutil.bash_argv("bash.exe", command, long_env)
    assert argv[:2] == ["bash.exe", "-lc"]
    path = Path(long_env[osutil.COMMAND_ENV + "_FILE"])
    try:
        assert path.read_text(encoding="utf-8") == command
    finally:
        path.unlink(missing_ok=True)

    monkeypatch.setattr(osutil, "WINDOWS", False)
    assert osutil.bash_env({}) == {}
    assert osutil.bash_argv("bash", "echo ok", {}) == ["bash", "-lc", "echo ok"]


@pytest.mark.skipif(os.name != "nt", reason="Git Bash is only available on Windows")
def test_windows_git_bash_preserves_backslashes_and_cwd(tmp_path):
    from myhand.runtime import osutil

    shell = osutil.find_bash()
    assert shell, osutil.NO_BASH
    env = osutil.bash_env(dict(os.environ))
    argv = osutil.bash_argv(shell, "printf '%s|%s\\n' \"$(pwd -W)\" 'a\\\\b'", env)
    done = subprocess.run(argv, cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    cwd, literal = done.stdout.strip().split("|")
    assert Path(cwd).resolve() == tmp_path.resolve()
    assert literal == r"a\\b"

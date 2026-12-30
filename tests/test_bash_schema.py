"""Offline tests for the FreeHand-aligned bash tool schema."""

from __future__ import annotations

import io
import json
import sys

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

"""Offline tests for user-level pre_bash / post_bash hooks."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fakes import FakeModelServer, text_response, tool_call_response
from myhand import hooks
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider
from myhand.settings import write_settings


def posix(path: Path) -> str:
    return path.as_posix()


def test_pre_bash_refusal_reaches_model_and_command_never_runs(tmp_path):
    write_settings({"hooks": {"pre_bash": [{"command": "echo POLICY_DENIED >&2; exit 1", "timeout_s": 5}]}})
    marker = tmp_path / "pushed.txt"
    command = f"echo pushed > '{posix(marker)}'"
    server = FakeModelServer([tool_call_response(command), text_response("blocked")])
    try:
        agent = Agent(tmp_path / "sess", ChatCompletionsProvider(server.url, "fake-model", max_retries=0))
        hooks.attach(agent, tmp_path)
        status, _ = agent.run("try the command")
        assert status == "done"
        assert not marker.exists()
        items = json.loads((tmp_path / "sess" / "transcript.json").read_text(encoding="utf-8"))
        tool = next(i for i in items if i["role"] == "tool")
        assert "[pre_bash refused] POLICY_DENIED" in tool["content"]
    finally:
        server.close()


def test_hooks_receive_json_event_on_stdin(tmp_path):
    event_file = tmp_path / "event.json"
    write_settings({"hooks": {"post_bash": [f"cat > '{posix(event_file)}'; exit 7"]}})
    server = FakeModelServer([tool_call_response("echo hi"), text_response("done")])
    try:
        agent = Agent(tmp_path / "sess", ChatCompletionsProvider(server.url, "fake-model", max_retries=0))
        hooks.attach(agent, tmp_path)
        assert agent.run("go")[0] == "done"
        event = json.loads(event_file.read_text(encoding="utf-8"))
        assert event["event"] == "post_bash"
        assert event["command"] == "echo hi"
        assert event["exit_code"] == 0
        assert event["duration_s"] >= 0
    finally:
        server.close()


def test_pre_bash_condition_uses_event_json(tmp_path):
    code = "import json,sys; d=json.load(sys.stdin); sys.exit(1 if 'git push' in d['command'] else 0)"
    py = sys.executable.replace("\\", "/")
    write_settings({"hooks": {"pre_bash": [f"'{py}' -c \"{code}\""]}})
    marker = tmp_path / "local.txt"
    command = f"echo local > '{posix(marker)}'"
    server = FakeModelServer([tool_call_response("git push origin main"), tool_call_response(command),
                              text_response("done")])
    try:
        agent = Agent(tmp_path / "sess", ChatCompletionsProvider(server.url, "fake-model", max_retries=0))
        hooks.attach(agent, tmp_path)
        assert agent.run("push then write")[0] == "done"
        assert marker.read_text(encoding="utf-8").strip() == "local"
        items = json.loads((tmp_path / "sess" / "transcript.json").read_text(encoding="utf-8"))
        first_tool = next(i for i in items if i["role"] == "tool")
        assert "[pre_bash refused]" in first_tool["content"]
    finally:
        server.close()


def test_blocking_hook_timeout_refuses_command(tmp_path):
    write_settings({"hooks": {"pre_bash": [{"command": "sleep 3", "timeout_s": 1}]}})
    reason = hooks.run_event("pre_bash", {"command": "echo hi"}, cwd=tmp_path, blocking=True)
    assert reason == "hook timed out after 1s"


def test_repository_config_cannot_add_hooks(tmp_path):
    (tmp_path / "config.json").write_text(
        json.dumps({"hooks": {"pre_bash": ["exit 1"]}}), encoding="utf-8"
    )
    write_settings({})
    assert hooks.configured("pre_bash") == []

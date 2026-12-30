"""Offline tests for in-session model/protocol switching (`/model`)."""

from __future__ import annotations

import io
import json
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fakes import FakeModelServer, SlowSseResponse, anthropic_sse, text_response
from myhand.config import CONFIG_ENV, load_config
from myhand.control import Controller
from myhand.runtime.agent import Agent
from myhand.runtime.providers import AnthropicProvider, ChatCompletionsProvider, convert
from myhand.server import make_server
from myhand.settings import settings_path


@pytest.fixture
def clean_env(monkeypatch):
    for name in (CONFIG_ENV, "MYHAND_BASE_URL", "MYHAND_MODEL", "MYHAND_API_KEY", "MYHAND_API_KEY_ENV"):
        monkeypatch.delenv(name, raising=False)


def anthropic_thinking_events(reasoning: str) -> Any:
    return anthropic_sse(
        [
            {"type": "message_start", "message": {"usage": {"input_tokens": 20}}},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""},
            },
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": reasoning}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig-abc"}},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "text", "text": ""},
            },
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "ANSWER"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 8}},
            {"type": "message_stop"},
        ]
    )


def anthropic_text_events(text: str) -> Any:
    return anthropic_sse(
        [
            {"type": "message_start", "message": {"usage": {"input_tokens": 20}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 8}},
            {"type": "message_stop"},
        ]
    )


def read_transcript(agent: Agent) -> list[dict[str, Any]]:
    return json.loads(agent.transcript_path.read_text(encoding="utf-8"))


def test_switch_model_in_place_does_not_write_global_config(tmp_path, clean_env, isolated_myhand_home):
    first = FakeModelServer([text_response("first")])
    second = FakeModelServer([text_response("second")])
    try:
        agent = Agent(tmp_path / "session", ChatCompletionsProvider(first.url, "chat-a", max_retries=0))
        assert agent.run("hello")[0] == "done"

        state = agent.switch_model("chat-b", base_url=second.url)

        assert state == {"provider": "chat", "model": "chat-b", "base_url": second.url}
        assert agent.provider.model == "chat-b"
        assert agent.provider.base_url == second.url
        items = read_transcript(agent)
        assert any("switched the model to chat-b (chat)" in str(i.get("content")) for i in items)
        journal = agent.journal.read()
        assert journal[-1]["kind"] == "model_switch"
        assert journal[-1]["model_before"] == "chat-a" and journal[-1]["model_after"] == "chat-b"
        assert "api_key" not in json.dumps(journal[-1])
        assert not (Path(isolated_myhand_home) / "config.json").exists()

        assert agent.run("again")[0] == "done"
        assert len(first.requests) == 1 and len(second.requests) == 1
        assert second.requests[0]["model"] == "chat-b"
        assert any("again" in str(m.get("content")) for m in second.requests[0]["messages"])
    finally:
        first.close()
        second.close()


def test_switch_protocol_clears_thinking_and_keeps_canonical_transcript(tmp_path, clean_env):
    anthropic_server = FakeModelServer([anthropic_thinking_events("PRIVATE REASONING")])
    chat_server = FakeModelServer([text_response("after switch")])
    try:
        provider = AnthropicProvider(anthropic_server.url, "claude-a", max_retries=0)
        agent = Agent(tmp_path / "session", provider)
        assert agent.run("think first")[0] == "done"
        before = read_transcript(agent)
        assert any(i.get("thinking") == "PRIVATE REASONING" and i.get("thinking_signature") == "sig-abc"
                   for i in before)

        state = agent.switch_model("chat-b", provider="chat", base_url=chat_server.url)

        assert state["provider"] == "chat" and state["model"] == "chat-b"
        after = read_transcript(agent)
        assert all("thinking" not in i and "thinking_signature" not in i for i in after)
        assert any("cleared 1 reasoning field(s)" in str(i.get("content")) for i in after)
        assert agent.journal.read()[-1]["cleared"] == 1
        assert agent.journal.read()[-1]["provider_before"] == "anthropic"
        edits = [e for e in agent.content_trace.read_edits() if e["when"] == "model_switch"]
        assert edits and edits[-1]["removed"]
        blobs = agent.content_trace.read_blobs()
        assert any("PRIVATE REASONING" in str(blobs[h]) for h in edits[-1]["removed"])

        # Transcript stays canonical; convert() still yields valid wire messages for both APIs.
        assert convert(after, "internal", "anthropic")[0]["role"] == "user"
        assert agent.run("next")[0] == "done"
        assert "PRIVATE REASONING" not in json.dumps(chat_server.requests[0])
        assert "sig-abc" not in json.dumps(chat_server.requests[0])
    finally:
        anthropic_server.close()
        chat_server.close()


def test_switch_requires_credentials_and_preserves_state_on_failure(tmp_path, clean_env, monkeypatch):
    server = FakeModelServer([text_response("ok")])
    try:
        agent = Agent(tmp_path / "session", ChatCompletionsProvider(server.url, "chat-a", max_retries=0))
        assert agent.run("hello")[0] == "done"
        previous_provider = agent.provider
        previous_len = len(read_transcript(agent))

        with pytest.raises(ValueError, match="MYHAND_API_KEY"):
            agent.switch_model("claude-x", provider="anthropic")

        assert agent.provider is previous_provider
        assert len(read_transcript(agent)) == previous_len
        assert not [e for e in agent.journal.read() if e["kind"] == "model_switch"]

        monkeypatch.setenv("MYHAND_API_KEY", "sk-not-real")
        state = agent.switch_model("claude-x", provider="anthropic")
        assert state["provider"] == "anthropic"
        assert agent.provider.api_key == "sk-not-real"
    finally:
        server.close()


def test_switch_rejects_unknown_provider_and_while_running(tmp_path, clean_env):
    server = FakeModelServer([SlowSseResponse(['data: {"choices": []}'], hold=True)])
    try:
        ctrl = Controller(Agent(tmp_path / "session", ChatCompletionsProvider(server.url, "chat-a", max_retries=0)))
        with pytest.raises(ValueError, match="unknown provider"):
            ctrl.switch_model("x", provider="responses")

        thread = ctrl.send_async("task")
        try:
            with pytest.raises(RuntimeError, match="controller is busy"):
                ctrl.switch_model("chat-b")
        finally:
            ctrl.interrupt()
            server.stop_hold.set()
            thread.join(timeout=8)
        assert not thread.is_alive()
    finally:
        server.close()


def test_cli_repl_model_command(tmp_path, clean_env, monkeypatch, capsys, scripted_repl):
    monkeypatch.chdir(tmp_path)
    chat_server = FakeModelServer()
    anthropic_server = FakeModelServer([anthropic_text_events("switched ok")])
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"base_url": chat_server.url, "model": "chat-a"}), encoding="utf-8")
    session = tmp_path / "s1"
    try:
        lines = "\n".join(
            [
                "/model",
                "/model claude-x --provider nope",
                f"/model claude-x --provider anthropic --base-url {anthropic_server.url}",
                "say hi",
                "/exit",
                "",
            ]
        )
        monkeypatch.setattr(sys, "stdin", io.StringIO(lines))
        assert scripted_repl(["--config", str(cfg_path), "--session", str(session)]) == 0

        err = capsys.readouterr().err
        assert "当前模型：chat-a (chat)" in err
        assert "切换失败：provider 必须是 chat 或 anthropic" in err
        assert "已切换模型：anthropic / claude-x" in err
        assert "switched ok" in err
        assert not chat_server.requests
        assert len(anthropic_server.requests) == 1
        assert anthropic_server.requests[0]["model"] == "claude-x"
        assert anthropic_server.paths[0] == "/v1/messages"
        assert not settings_path().exists()
    finally:
        chat_server.close()
        anthropic_server.close()


def test_web_model_endpoint_switches_session(tmp_path, clean_env, isolated_myhand_home):
    chat_server = FakeModelServer()
    anthropic_server = FakeModelServer([anthropic_text_events("web ok")])
    cfg = load_config(
        None,
        {"base_url": chat_server.url, "model": "chat-a", "max_retries": 0},
        environ={},
    )
    httpd, token, url = make_server(tmp_path, 0, cfg)
    base = f"http://127.0.0.1:{httpd.server_port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def request(path: str, method: str = "GET", body: Any = None) -> tuple[int, dict[str, Any]]:
        full = f"{base}{path}{'&' if '?' in path else '?'}token={token}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            full, data=data, headers={"Content-Type": "application/json"} if data else {}, method=method
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    try:
        sid = request("/api/sessions")[1]["sessions"][0]["id"]
        status, info = request(f"/api/model?session={sid}")
        assert status == 200 and info["provider"] == "chat" and info["model"] == "chat-a"

        status, switched = request(
            "/api/model",
            "POST",
            {
                "session": sid,
                "model": "claude-x",
                "provider": "anthropic",
                "base_url": anthropic_server.url,
            },
        )
        assert status == 200 and switched["ok"] is True
        assert switched["provider"] == "anthropic" and switched["model"] == "claude-x"
        assert request(f"/api/model?session={sid}")[1]["model"] == "claude-x"

        state = request(f"/api/state?session={sid}")[1]
        assert any("switched the model to claude-x (anthropic)" in str(i.get("content")) for i in state["items"])
        assert request("/api/send", "POST", {"session": sid, "text": "/model"} )[0] == 202
        with urllib.request.urlopen(f"{base}/events?session={sid}&token={token}", timeout=15) as resp:
            while True:
                line = resp.readline().decode("utf-8")
                if not line:
                    break
                if line.startswith("data: "):
                    event = json.loads(line[6:])
                    if event["type"] == "finished":
                        assert event["data"]["status"] == "error"
                        assert "no command /model" in event["data"]["reply"]
                        break
        assert not chat_server.requests
        assert not anthropic_server.requests
        assert not (Path(isolated_myhand_home) / "config.json").exists()
        app_js = (Path(__file__).resolve().parents[1] / "src" / "myhand" / "web" / "app.js").read_text(
            encoding="utf-8"
        )
        assert "/api/model" in app_js and "'model_switch'" in app_js
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        chat_server.close()
        anthropic_server.close()

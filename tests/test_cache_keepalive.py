"""Offline tests for FreeHand-aligned Anthropic prompt-cache keepalive."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fakes import FakeModelServer, SseResponse, anthropic_sse
from myhand.config import ConfigError, load_config
from myhand.runtime.agent import Agent, now
from myhand.runtime.providers import AnthropicProvider


def anthropic_tool_call(command: str, *, cached: int = 1000, written: int = 0) -> SseResponse:
    args = json.dumps({"command": command})
    events = [
        {
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": cached,
                    "cache_creation_input_tokens": written,
                }
            },
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "id": "toolu_1", "name": "bash", "input": {}},
        },
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": args}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 10}},
        {"type": "message_stop"},
    ]
    return anthropic_sse(events)


def anthropic_text(text: str) -> SseResponse:
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 50}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    return anthropic_sse(events)


def make_agent(
    server: FakeModelServer,
    tmp_path: Path,
    *,
    interval: float = 0.05,
    cap: int | None = 1,
    pricing: dict[str, float] | None = None,
) -> Agent:
    provider = AnthropicProvider(server.url, "claude-test", cache_keepalive_s=interval, max_retries=0)
    return Agent(
        tmp_path / "session",
        provider,
        cache_keepalive_s=interval,
        cache_keepalive_max=cap,
        pricing=pricing if pricing is not None else {"input": 3.0, "cached": 0.5, "output": 15.0},
    )


def test_config_cache_keepalive_defaults_and_env(tmp_path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text("{}", encoding="utf-8")
    cfg = load_config(cfg_file, require_key=False)
    assert cfg.cache_keepalive_s == 240.0 and cfg.cache_keepalive_max is None

    cfg = load_config(
        cfg_file,
        require_key=False,
        environ={"MYHAND_CACHE_KEEPALIVE_S": "60", "MYHAND_CACHE_KEEPALIVE_MAX": "3"},
    )
    assert cfg.cache_keepalive_s == 60.0 and cfg.cache_keepalive_max == 3

    cfg_file.write_text(json.dumps({"cache_keepalive_max": -1}), encoding="utf-8")
    try:
        load_config(cfg_file, require_key=False)
        raise AssertionError("expected ConfigError")
    except ConfigError as exc:
        assert "cache_keepalive_max" in str(exc)


def test_keepalive_reuses_exact_cached_wire_prefix(tmp_path):
    ping = {"type": "message", "content": [], "usage": {"input_tokens": 100, "cache_read_input_tokens": 1000}}
    server = FakeModelServer([anthropic_tool_call("sleep 0.2"), ping, anthropic_text("ok")])
    try:
        agent = make_agent(server, tmp_path)
        assert agent.run("ping")[0] == "done"
        first, refresh, final = server.requests
        assert refresh["max_tokens"] == 0 and refresh["stream"] is False
        assert {k: v for k, v in refresh.items() if k not in ("max_tokens", "stream")} == {
            k: v for k, v in first.items() if k not in ("max_tokens", "stream")
        }
        assert agent.meta["cache_keepalive_cost_usd"] > 0
    finally:
        server.close()


def test_keepalive_disabled_after_schema_rejection(tmp_path):
    server = FakeModelServer([anthropic_tool_call("sleep 0.2"), anthropic_text("ok")])
    server.status_for_request = lambda n, payload: 400 if n == 2 else 200
    server.rejection_body = "invalid cached prefix"
    try:
        agent = make_agent(server, tmp_path)
        assert agent.run("ping")[0] == "done"
        assert agent._keepalive_off is True
        assert agent.meta["cache_keepalives"] == 0
        assert any(
            row["kind"] == "cache_keepalive" and row["ok"] is False and row["status"] == 400
            for row in agent.journal.read()
        )
    finally:
        server.close()


def test_keepalive_skips_expired_cache(tmp_path):
    server = FakeModelServer([anthropic_tool_call("sleep 0.2"), anthropic_text("ok")])
    try:
        agent = make_agent(server, tmp_path)
        arm = agent._arm_keepalive

        def arm_expired(resp: Any) -> None:
            arm(resp)
            agent._cache_t0 = now() - 301

        agent._arm_keepalive = arm_expired
        assert agent.run("ping")[0] == "done"
        assert len(server.requests) == 2
        assert agent._last_wire is None
    finally:
        server.close()


def test_keepalive_partial_rewrite_disables_further_refresh(tmp_path):
    ping = {
        "type": "message",
        "content": [],
        "usage": {"input_tokens": 100, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 300},
    }
    server = FakeModelServer([anthropic_tool_call("sleep 0.2"), ping, anthropic_text("ok")])
    try:
        agent = make_agent(server, tmp_path, cap=5)
        assert agent.run("ping")[0] == "done"
        assert len(server.requests) == 3  # exactly one refresh, then disabled
        assert agent._last_wire is None
        assert any(
            row["kind"] == "cache_keepalive" and row["ok"] and not row["hit"]
            for row in agent.journal.read()
        )
    finally:
        server.close()

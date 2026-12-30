"""Offline tests for FreeHand-aligned default budgets and layered retries."""

from __future__ import annotations

import json
import urllib.error

import pytest

from fakes import FakeModelServer, sse_chunks, text_response
from myhand.config import ConfigError, load_config
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider


def test_default_budget_and_retry_settings(tmp_path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text("{}", encoding="utf-8")
    cfg = load_config(cfg_file, require_key=False)
    assert cfg.max_turns == 1000
    assert cfg.retry_base_s == 0.2
    assert cfg.max_retries is None
    assert cfg.request_max_retries == 4
    assert cfg.stream_max_retries == 5
    assert cfg.stream_idle_timeout_ms == 300000
    assert cfg.stall_timeout_s == 300.0
    assert cfg.retry_budget_s is None
    assert cfg.unbounded_connection_retries is True
    assert cfg.transport_settings()["stream_max_retries"] == 5

    env = {
        "MYHAND_REQUEST_MAX_RETRIES": "2",
        "MYHAND_STREAM_MAX_RETRIES": "3",
        "MYHAND_STREAM_IDLE_TIMEOUT_MS": "60000",
        "MYHAND_RETRY_BUDGET_S": "10",
        "MYHAND_UNBOUNDED_CONNECTION_RETRIES": "false",
        "MYHAND_MAX_TURNS": "50",
    }
    cfg = load_config(cfg_file, require_key=False, environ=env)
    assert cfg.request_max_retries == 2 and cfg.stream_max_retries == 3
    assert cfg.stall_timeout_s == 60.0 and cfg.retry_budget_s == 10.0
    assert cfg.unbounded_connection_retries is False and cfg.max_turns == 50

    cfg_file.write_text(json.dumps({"request_max_retries": 101}), encoding="utf-8")
    with pytest.raises(ConfigError, match="request_max_retries"):
        load_config(cfg_file, require_key=False)


def test_stall_timeout_derives_from_stream_idle_timeout_ms():
    provider = ChatCompletionsProvider("http://127.0.0.1:9", "m", stream_idle_timeout_ms=150)
    assert provider.stall_s == 0.15


def test_request_max_retries_caps_http_retries(tmp_path):
    server = FakeModelServer([text_response("unused")])
    server.status_for_request = lambda n, payload: 503
    try:
        provider = ChatCompletionsProvider(
            server.url, "m", request_max_retries=2, stream_max_retries=5, retry_base_s=0.01
        )
        status, reply = Agent(tmp_path / "s", provider).run("ping")
        assert status == "error" and "503" in reply
        assert len(server.requests) == 3  # 1 + 2 request retries, not stream retries
    finally:
        server.close()


def test_stream_max_retries_caps_stream_reconnects(tmp_path):
    partial = sse_chunks({"choices": [{"delta": {"content": "half"}}]}, done=False)
    server = FakeModelServer([partial, partial, partial, text_response("unused")])
    try:
        provider = ChatCompletionsProvider(
            server.url, "m", request_max_retries=0, stream_max_retries=2, retry_base_s=0.01
        )
        status, reply = Agent(tmp_path / "s", provider).run("ping")
        assert status == "error" and "stream ended" in reply
        assert len(server.requests) == 3  # 1 + 2 stream reconnects
    finally:
        server.close()


def test_retry_budget_s_stops_retries(tmp_path):
    server = FakeModelServer([text_response("unused")])
    server.status_for_request = lambda n, payload: 429
    try:
        provider = ChatCompletionsProvider(
            server.url, "m", request_max_retries=10, retry_budget_s=0.05, retry_base_s=0.03
        )
        status, reply = Agent(tmp_path / "s", provider).run("ping")
        assert status == "error" and "retry budget" in reply
        assert len(server.requests) < 5
    finally:
        server.close()


def test_retry_after_header_parsing():
    err = urllib.error.HTTPError("http://x", 429, "Too Many Requests", {"Retry-After": "2.5"}, None)
    assert ChatCompletionsProvider._retry_after(err) == 2.5
    err.headers = {}
    assert ChatCompletionsProvider._retry_after(err) is None


def test_connection_failure_classification():
    assert ChatCompletionsProvider._is_connection_failure(urllib.error.URLError(ConnectionRefusedError()))
    assert not ChatCompletionsProvider._is_connection_failure(urllib.error.URLError("timed out"))


def test_connection_failures_respect_retry_budget(tmp_path):
    server = FakeModelServer()
    url = server.url
    server.close()
    provider = ChatCompletionsProvider(
        url, "m", unbounded_connection_retries=True, retry_budget_s=0.05, retry_base_s=0.03, timeout_s=0.2
    )
    status, reply = Agent(tmp_path / "s", provider).run("ping")
    assert status == "error" and "retry budget" in reply

"""Offline tests for GUI-first configuration endpoints."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fakes import FakeModelServer, text_response
from myhand.config import load_config
from myhand.server import make_server
from myhand.settings import read_settings, settings_path


@pytest.fixture
def server(tmp_path):
    model = FakeModelServer([text_response("pong")])
    cfg = load_config(None, {"base_url": "https://api.deepseek.com", "model": "fake-model", "max_retries": 0},
                      environ={}, require_key=False)
    httpd, token, base = make_server(tmp_path, 0, cfg)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield model, httpd, token, f"http://127.0.0.1:{httpd.server_port}", tmp_path
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        model.close()


def request(base: str, token: str, path: str, method: str = "GET", body: Any = None) -> tuple[int, dict[str, Any]]:
    url = f"{base}{path}{'&' if '?' in path else '?'}token={token}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def expect_error(base: str, token: str, path: str, body: Any) -> int:
    with pytest.raises(urllib.error.HTTPError) as exc:
        request(base, token, path, "POST", body)
    return exc.value.code


def test_config_overview_is_safe_and_unconfigured(server):
    _model, _httpd, token, base, _tmp = server
    status, data = request(base, token, "/api/config")
    assert status == 200
    assert data["ready"] is False and data["api_key_set"] is False
    assert "api_key" not in data
    assert any(p["id"] == "deepseek" for p in data["presets"])
    assert "bash" in data["prerequisites"] and "install_git_hint" in data["prerequisites"]
    assert Path(data["config_path"]) == settings_path()


def test_config_save_reloads_live_session_and_hides_key(server):
    model, httpd, token, base, _tmp = server
    secret = "sk-gui-secret"
    status, data = request(base, token, "/api/config", "POST", {
        "provider": "chat", "base_url": model.url, "model": "gui-model",
        "api_key": secret, "max_turns": 42,
    })
    assert status == 200
    assert data["ready"] is True and data["api_key_set"] is True
    assert data["model"] == "gui-model" and data["max_turns"] == 42
    assert secret not in json.dumps(data)
    assert read_settings()["api_key"] == secret

    # Hub and the already-open session both pick up the new settings.
    sid = request(base, token, "/api/sessions")[1]["sessions"][0]["id"]
    assert sid
    status, model_info = request(base, token, f"/api/model?session={sid}")
    assert status == 200 and model_info["model"] == "gui-model"


def test_config_rejects_unknown_and_invalid_fields(server):
    _model, _httpd, token, base, _tmp = server
    assert expect_error(base, token, "/api/config", {"unknown": 1}) == 400
    assert expect_error(base, token, "/api/config", {"provider": "invalid"}) == 400
    assert expect_error(base, token, "/api/config", {"base_url": "ftp://example.com"}) == 400
    assert expect_error(base, token, "/api/config", {"api_key_env": "not a var"}) == 400
    assert expect_error(base, token, "/api/config", {"max_cost_usd": -1}) == 400
    assert expect_error(base, token, "/api/config", {"reasoning_effort": "invalid"}) == 400


def test_config_check_reports_success_and_failure(server):
    model, _httpd, token, base, _tmp = server
    status, data = request(base, token, "/api/config/check", "POST", {
        "base_url": model.url, "model": "fake-model", "api_key": "sk-check",
    })
    assert status == 200 and data["ok"] is True
    assert len(model.requests) == 1

    model.status_for_request = lambda _n, _p: 401
    status, data = request(base, token, "/api/config/check", "POST", {
        "base_url": model.url, "model": "fake-model", "api_key": "sk-check",
    })
    assert status == 200 and data["ok"] is False
    assert "sk-check" not in data["message"]


def test_reload_config_refuses_while_running(tmp_path):
    from types import SimpleNamespace

    from myhand.config import Config
    from myhand.server import Hub

    hub = Hub(tmp_path, Config())
    hub.sessions["s1"] = SimpleNamespace(controller=SimpleNamespace(running=True))
    with pytest.raises(RuntimeError, match="stop the running task"):
        hub.reload_config(Config(model="new"))


def test_frozen_build_id_uses_executable(monkeypatch):
    from myhand import daemon

    monkeypatch.setattr(daemon.sys, "frozen", True, raising=False)
    build = daemon.build_id()
    assert len(build) == 12 and all(c in "0123456789abcdef" for c in build)


def test_bootstrap_js_is_public(server):
    _model, _httpd, _token, base, _tmp = server
    with urllib.request.urlopen(f"{base}/api/workbench/bootstrap.js", timeout=5) as resp:
        assert resp.status == 200
        assert resp.read().decode("utf-8").startswith("window.myhandSavedState=")


def test_ui_hides_context_block_while_model_receives_it(server):
    model, _httpd, token, base, tmp = server
    request(base, token, "/api/config", "POST", {
        "provider": "chat", "base_url": model.url, "model": "fake-model",
        "api_key": "sk-ui", "request_timeout_s": 30,
    })
    sid = request(base, token, "/api/sessions")[1]["sessions"][0]["id"]
    request(base, token, "/api/send", "POST", {"session": sid, "text": "当前在哪个目录下"})

    deadline = time.time() + 10
    while not model.requests and time.time() < deadline:
        time.sleep(0.02)
    assert model.requests
    wire = next(m["content"] for m in model.requests[0]["messages"] if m["role"] == "user")
    assert "<context>\n<environment>" in wire
    assert wire.endswith("当前在哪个目录下")

    status, state = request(base, token, f"/api/state?session={sid}")
    assert status == 200
    assert state["items"][0]["content"] == "当前在哪个目录下"

    transcript = json.loads((tmp / ".myhand" / "sessions" / sid / "transcript.json").read_text(encoding="utf-8"))
    assert transcript[0]["content"] == wire


def test_display_items_strips_legacy_context_prefix():
    from myhand.server import display_items

    legacy = "<context>\n<environment>\ncwd: C:\\Users\\yyh\n</environment>\n</context>\n\n当前在哪个目录下"
    items = [{"role": "user", "content": legacy}, {"role": "assistant", "content": "ok"}]
    shown = display_items(items, context_prefix="<context>current</context>\n\n")
    assert shown[0]["content"] == "当前在哪个目录下"
    assert shown[1] is items[1]
    assert items[0]["content"] == legacy


def test_session_title_rules():
    from myhand.server import NEW_SESSION_TITLE, session_title

    assert session_title([]) == NEW_SESSION_TITLE
    assert session_title([{"role": "assistant", "content": "hi"}]) == NEW_SESSION_TITLE
    context = "<context>\n<environment>\ncwd: C:\\Users\\yyh\n</environment>\n</context>\n\n"
    items = [{"role": "user", "content": context + "当前在哪个目录下\n第二行"}, {"role": "assistant", "content": "ok"}]
    assert session_title(items) == "当前在哪个目录下"
    assert "context" not in session_title(items)
    assert session_title(items, explicit="我命名的会话") == "我命名的会话"
    assert session_title([{"role": "user", "content": "word " * 40}]) .endswith("…")


def test_api_sessions_show_human_titles(server):
    model, _httpd, token, base, _tmp = server
    request(base, token, "/api/config", "POST", {
        "provider": "chat", "base_url": model.url, "model": "fake-model",
        "api_key": "sk-title", "request_timeout_s": 30,
    })
    sessions = request(base, token, "/api/sessions")[1]["sessions"]
    sid = sessions[0]["id"]
    assert sessions[0]["title"] == "新建会话"

    request(base, token, "/api/send", "POST", {"session": sid, "text": "当前在哪个目录下"})
    deadline = time.time() + 10
    while not model.requests and time.time() < deadline:
        time.sleep(0.02)
    assert model.requests
    sessions = request(base, token, "/api/sessions")[1]["sessions"]
    titles = [s["title"] for s in sessions]
    assert "当前在哪个目录下" in titles
    assert all("<context>" not in t and sid not in t for t in titles)


def test_model_picker_catalog(server):
    from myhand.config_api import suggested_models

    model, _httpd, token, base, _tmp = server
    request(base, token, "/api/config", "POST", {
        "provider": "chat", "base_url": "https://api.deepseek.com", "model": "deepseek-flash",
        "api_key": "sk-picker", "request_timeout_s": 30,
    })
    sid = request(base, token, "/api/sessions")[1]["sessions"][0]["id"]
    status, info = request(base, token, f"/api/model?session={sid}")
    assert status == 200
    assert info["model"] == "deepseek-flash"
    assert info["models"][0] == "deepseek-flash"
    assert "deepseek-v4-pro" in info["models"]
    assert info["running"] is False
    assert suggested_models("chat", "https://example.com/v1", "custom-model") == ["custom-model"]

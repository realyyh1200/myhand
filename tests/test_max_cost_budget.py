"""Configurable max_cost_usd: config, CLI, Agent enforcement, Web and REPL settings."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

from fakes import FakeModelServer, text_response
from myhand.cli import main
from myhand.config import ConfigError, load_config
from myhand.control import Controller
from myhand.repl import COMMANDS
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider
from myhand.server import make_server
from myhand.settings import read_settings

PRICING = {"input": 10.0, "cached": 5.0, "output": 20.0}


def req(base, token, path, method="GET", body=None):
    url = f"{base}{path}{'&' if '?' in path else '?'}token={token}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


@pytest.fixture
def web(tmp_path):
    model = FakeModelServer([text_response("ok")])
    cfg = load_config(None, {"base_url": model.url, "model": "fake-model", "max_retries": 0,
                             "pricing": PRICING}, environ={})
    httpd, token, _ = make_server(tmp_path, 0, cfg)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield model, token, f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        model.close()


def test_config_default_and_validation(tmp_path, monkeypatch):
    cfg = load_config(None, {"model": "m", "base_url": "http://127.0.0.1:1"}, environ={})
    assert cfg.max_cost_usd is None
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"model": "m", "base_url": "http://127.0.0.1:1", "max_cost_usd": 1.5}), encoding="utf-8")
    assert load_config(path, {}, environ={}).max_cost_usd == 1.5
    monkeypatch.setenv("MYHAND_MAX_COST_USD", "2.25")
    assert load_config(path, {}).max_cost_usd == 2.25
    assert load_config(path, {"max_cost_usd": 0.75}, environ={}).max_cost_usd == 0.75
    for bad in (0, -1, "abc", True):
        with pytest.raises(ConfigError):
            load_config(None, {"model": "m", "max_cost_usd": bad}, environ={})


def test_cli_max_cost_flag(tmp_path, monkeypatch, capsys):
    server = FakeModelServer([text_response("ok")])
    try:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
        assert main(["status", "--config", str(cfg_path), "--max-cost", "0.5"]) == 0
        assert "max_cost_usd: 0.5" in capsys.readouterr().out
    finally:
        server.close()


def test_agent_stops_on_cost_limit_and_reports_reason(web, tmp_path):
    model, _token, _base = web
    model.responses = [text_response("reply")]
    agent = Agent(tmp_path / "s", ChatCompletionsProvider(model.url, "fake-model"),
                  max_cost_usd=0.0001, pricing=PRICING)
    status, reply = agent.run("hi")
    assert status == "max_cost"
    assert "max_cost_usd=0.0001 reached" in reply
    assert "cost_known" in agent.meta and agent.meta["cost_known"] is True
    assert "max $" in agent.status_line()


def test_agent_refuses_unknown_pricing_when_limit_set(web, tmp_path):
    model, _token, _base = web
    model.responses = [text_response("reply")]
    agent = Agent(tmp_path / "s", ChatCompletionsProvider(model.url, "fake-model"), max_cost_usd=1.0)
    status, reply = agent.run("hi")
    assert status == "max_cost"
    assert "Cannot enforce max_cost_usd=1.0" in reply
    assert "cost unknown" in agent.status_line()


def test_controller_set_max_cost(web, tmp_path):
    model, _token, _base = web
    agent = Agent(tmp_path / "s", ChatCompletionsProvider(model.url, "fake-model"))
    ctrl = Controller(agent)
    assert ctrl.set_max_cost_usd(None) is None
    assert ctrl.set_max_cost_usd(0.25) == 0.25
    assert agent.max_cost_usd == 0.25
    with pytest.raises(ValueError):
        ctrl.set_max_cost_usd(-1)
    assert ctrl.set_max_cost_usd(None) is None


def test_web_settings_set_and_clear_cost_limit(web, tmp_path):
    _model, token, base = web
    assert req(base, token, "/api/workbench/settings")[1]["max_cost_usd"] is None
    sid = req(base, token, "/api/sessions", "POST", {})[1]["id"]
    ctx = req(base, token, f"/api/sessions/{sid}/context")[1]
    assert ctx["max_cost_usd"] is None and ctx["cost_known"] is True

    data = req(base, token, "/api/workbench/settings", "POST", {"max_cost_usd": 0.5})[1]
    assert data["max_cost_usd"] == 0.5
    assert read_settings()["max_cost_usd"] == 0.5
    assert req(base, token, f"/api/sessions/{sid}/context")[1]["max_cost_usd"] == 0.5
    # A new session inherits the updated default.
    sid2 = req(base, token, "/api/sessions", "POST", {})[1]["id"]
    assert req(base, token, f"/api/sessions/{sid2}/context")[1]["max_cost_usd"] == 0.5
    # Clear = unlimited.
    assert req(base, token, "/api/workbench/settings", "POST", {"max_cost_usd": None})[1]["max_cost_usd"] is None
    assert "max_cost_usd" in read_settings() and read_settings()["max_cost_usd"] is None
    with pytest.raises(urllib.error.HTTPError) as exc:
        req(base, token, "/api/workbench/settings", "POST", {"max_cost_usd": -2})
    assert exc.value.code == 400


def test_repl_budget_command(tmp_path, web, capsys):
    model, _token, _base = web
    from myhand.repl import Repl
    from myhand.config import load_config

    cfg = load_config(None, {"base_url": model.url, "model": "fake-model", "pricing": PRICING}, environ={})
    agent = Agent(tmp_path / "s", ChatCompletionsProvider(model.url, "fake-model"), pricing=PRICING)
    ctrl = Controller(agent)
    repl = Repl(ctrl, cfg=cfg, cwd=tmp_path, project=True, session=tmp_path / "s",
                image_max_bytes=4000000, spawn=lambda _p: ctrl)
    assert "budget" in COMMANDS
    assert repl.run_line("/budget") is None
    assert "不设置" in capsys.readouterr().err
    assert repl.run_line("/budget 0.75") is None
    assert "$0.75" in capsys.readouterr().err
    assert agent.max_cost_usd == 0.75 and read_settings()["max_cost_usd"] == 0.75
    assert repl.run_line("/budget off") is None
    assert agent.max_cost_usd is None and read_settings()["max_cost_usd"] is None

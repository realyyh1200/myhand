"""Offline tests for shell_environment_policy (bash subprocess environment filtering)."""

from __future__ import annotations

import json
import threading
import urllib.request

import pytest

from fakes import FakeModelServer, text_response, tool_call_response
from myhand.runtime import shellenv as shellenv_module
from myhand.cli import main
from myhand.config import CONFIG_ENV, ConfigError, load_config
from myhand.runtime.shellenv import filter_env
from myhand.server import make_server


@pytest.fixture
def clean_env(monkeypatch):
    for name in (CONFIG_ENV, "MYHAND_BASE_URL", "MYHAND_MODEL", "MYHAND_API_KEY",
                 "MYHAND_API_KEY_ENV", "MYHAND_SHELL_ENV_POLICY", "MYHAND_SESSION_DIR"):
        monkeypatch.delenv(name, raising=False)


def test_filter_env_default_and_opt_in_excludes():
    env = {
        "PATH": "/usr/bin",
        "HOME": "/home/tester",
        "MYHAND_API_KEY": "sk-secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "GH_TOKEN": "gh-secret",
        "CUSTOM_TOKEN": "custom-secret",
        "KEEP_ME": "yes",
    }
    # FreeHand semantics: no policy or empty policy inherits everything.
    assert filter_env(env) == env
    assert filter_env(env, {}) == env
    assert filter_env(env, {"ignore_default_excludes": True}) == env
    assert filter_env(env, None) is not env

    filtered = filter_env(env, {"ignore_default_excludes": False})
    assert filtered == {"PATH": "/usr/bin", "HOME": "/home/tester", "KEEP_ME": "yes"}


def test_filter_env_inherit_exclude_include_only_and_set(monkeypatch):
    env = {
        "PATH": "/usr/bin",
        "HOME": "/home/tester",
        "APPDATA": "C:/AppData",
        "SystemRoot": "C:/Windows",
        "MY_KEY": "hidden",
        "APP_MODE": "dev",
    }
    assert filter_env(env, {"inherit": "none"}) == {}
    assert filter_env(env, {"inherit": "core", "exclude": ["HOME"]})["PATH"] == "/usr/bin"
    assert "MY_KEY" not in filter_env(env, {"inherit": "core"})

    monkeypatch.setattr(shellenv_module, "WINDOWS", True)
    core = filter_env(env, {"inherit": "core"})
    assert core["APPDATA"] == "C:/AppData"
    assert core["SystemRoot"] == "C:/Windows"

    only = filter_env(env, {"include_only": ["APP_*", "path"]})
    assert only == {"PATH": "/usr/bin", "APP_MODE": "dev"}

    explicit = filter_env(env, {"inherit": "none", "set": {"MY_KEY": "injected"}})
    assert explicit == {"MY_KEY": "injected"}
    # set is applied last and wins over excludes.
    assert filter_env(env, {"ignore_default_excludes": False, "set": {"MY_KEY": "injected"}})["MY_KEY"] == "injected"


def test_config_parses_policy_and_never_echoes_secret(tmp_path, monkeypatch):
    monkeypatch.delenv(CONFIG_ENV, raising=False)
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({
        "base_url": "https://api.example.com",
        "shell_environment_policy": {"ignore_default_excludes": False, "exclude": ["MY_*"]},
    }), encoding="utf-8")
    cfg = load_config(cfg_path, environ={}, require_key=False)
    assert cfg.shell_environment_policy["ignore_default_excludes"] is False
    assert cfg.shell_environment_policy["exclude"] == ["MY_*"]

    cfg = load_config(cfg_path, environ={"MYHAND_SHELL_ENV_POLICY": json.dumps({"inherit": "core"})},
                      require_key=False)
    assert cfg.shell_environment_policy == {"inherit": "core"}

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"base_url": "https://api.example.com",
                               "shell_environment_policy": "sk-should-not-appear"}), encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_config(bad, environ={}, require_key=False)
    assert "sk-should-not-appear" not in str(exc.value)

    with pytest.raises(ConfigError):
        load_config(bad, {"shell_environment_policy": "{bad json"}, environ={}, require_key=False)


def test_cli_filters_bash_env_when_opted_in(tmp_path, clean_env, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MYHAND_API_KEY", "sk-not-in-shell")
    monkeypatch.setenv("CUSTOM_SECRET_VALUE", "secret-value")
    monkeypatch.setenv("GITHUB_TOKEN", "gh-not-in-shell")
    monkeypatch.setenv("KEEP_ME", "yes")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({
        "base_url": "https://api.example.com",
        "shell_environment_policy": {"ignore_default_excludes": False},
    }), encoding="utf-8")

    server = FakeModelServer([tool_call_response("env"), text_response("done")])
    try:
        cfg_path.write_text(json.dumps({
            "base_url": server.url,
            "model": "fake-model",
            "shell_environment_policy": {"ignore_default_excludes": False},
        }), encoding="utf-8")
        rc = main(["-p", "print env", "--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()
        requests = json.dumps(server.requests)

        assert rc == 0 and captured.out.strip() == "done"
        assert "KEEP_ME=yes" in requests
        for secret in ("sk-not-in-shell", "secret-value", "gh-not-in-shell"):
            assert secret not in requests and secret not in captured.out and secret not in captured.err
        outputs = (tmp_path / "sess" / "log" / "outputs" / "1.txt").read_text(encoding="utf-8")
        assert "KEEP_ME=yes" in outputs and "sk-not-in-shell" not in outputs
    finally:
        server.close()


def test_cli_inherits_env_by_default(tmp_path, clean_env, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MYHAND_API_KEY", "sk-default-inherited")
    cfg_path = tmp_path / "config.json"
    server = FakeModelServer([tool_call_response("env"), text_response("done")])
    try:
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
        rc = main(["-p", "print env", "--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        assert rc == 0
        assert "sk-default-inherited" in json.dumps(server.requests)
    finally:
        server.close()


def test_web_uses_same_shell_env_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("MYHAND_API_KEY", "sk-web-secret")
    monkeypatch.setenv("KEEP_ME", "yes")
    model = FakeModelServer([tool_call_response("env"), text_response("done")])
    cfg = load_config(
        None,
        {"base_url": model.url, "model": "fake-model", "max_retries": 0,
         "shell_environment_policy": {"ignore_default_excludes": False}},
        environ={},
    )
    httpd, token, _url = make_server(tmp_path, 0, cfg)
    base = f"http://127.0.0.1:{httpd.server_port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def request(path: str, method: str = "GET", body=None):
        url = f"{base}{path}{'&' if '?' in path else '?'}token={token}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data,
                                     headers={"Content-Type": "application/json"} if data else {},
                                     method=method)
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read().decode("utf-8")

    try:
        sid = json.loads(request("/api/sessions"))["sessions"][0]["id"]
        assert request("/api/send", "POST", {"session": sid, "text": "print env"})
        events = []
        with urllib.request.urlopen(f"{base}/events?session={sid}&token={token}", timeout=15) as resp:
            while True:
                line = resp.readline().decode("utf-8")
                if not line:
                    break
                if line.startswith("data: "):
                    event = json.loads(line[6:])
                    events.append(event)
                    if event.get("type") == "finished":
                        break
        dumped = json.dumps(events) + json.dumps(model.requests)
        assert "KEEP_ME=yes" in dumped
        assert "sk-web-secret" not in dumped
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        model.close()

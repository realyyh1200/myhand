"""Offline tests for configuration loading and secret handling."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from myhand.config import ConfigError, load_config

EXAMPLE_CONFIG = Path(__file__).resolve().parent.parent / "config.example.json"


def test_example_config_reads_key_from_env():
    cfg = load_config(EXAMPLE_CONFIG, environ={"MYHAND_API_KEY": "sk-secret-value"})

    assert cfg.base_url == "https://api.deepseek.com"
    assert cfg.model == "deepseek-flash"
    assert cfg.api_key == "sk-secret-value"
    assert "sk-secret-value" not in repr(cfg)


def test_reasoning_effort_defaults_to_high(tmp_path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"model": "deepseek-flash"}), encoding="utf-8")

    assert load_config(cfg_path, environ={}, require_key=False).reasoning_effort == "high"
    assert load_config(cfg_path, {"reasoning_effort": "none"}, environ={}, require_key=False).reasoning_effort == "none"
    assert load_config(cfg_path, environ={"MYHAND_REASONING_EFFORT": "low"}, require_key=False).reasoning_effort == "low"
    assert load_config(cfg_path, environ={"MYHAND_REASONING_EFFORT": ""}, require_key=False).reasoning_effort is None


def test_missing_remote_key_fails_clearly():
    with pytest.raises(ConfigError, match="MYHAND_API_KEY"):
        load_config(EXAMPLE_CONFIG, environ={})


def test_env_and_cli_override_file(tmp_path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"model": "file-model", "max_turns": 7}), encoding="utf-8")
    env = {"MYHAND_BASE_URL": "http://127.0.0.1:8000", "MYHAND_MODEL": "env-model"}

    assert load_config(cfg_path, environ=env).model == "env-model"
    assert load_config(cfg_path, {"model": "cli-model"}, environ=env).model == "cli-model"
    assert load_config(cfg_path, {"model": "cli-model"}, environ=env).max_turns == 7


def test_custom_api_key_env(tmp_path):
    data = json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    data["api_key_env"] = "DEEPSEEK_API_KEY"
    custom = tmp_path / "custom.json"
    custom.write_text(json.dumps(data), encoding="utf-8")

    cfg = load_config(custom, environ={"DEEPSEEK_API_KEY": "sk-deepseek"})
    assert cfg.api_key == "sk-deepseek"
    with pytest.raises(ConfigError, match="DEEPSEEK_API_KEY"):
        load_config(custom, environ={"MYHAND_API_KEY": "sk-other"})


def test_secret_in_api_key_env_is_rejected_without_echo(tmp_path):
    cfg_path = tmp_path / "bad.json"
    cfg_path.write_text(json.dumps({"api_key_env": "sk-not-an-env-name"}), encoding="utf-8")

    with pytest.raises(ConfigError) as exc:
        load_config(cfg_path, environ={})

    assert "sk-not-an-env-name" not in str(exc.value)
    assert "api_key_env" in str(exc.value)


def test_local_endpoint_needs_no_key(tmp_path):
    cfg_path = tmp_path / "local.json"
    cfg_path.write_text(json.dumps({"base_url": "http://127.0.0.1:8000"}), encoding="utf-8")

    cfg = load_config(cfg_path, environ={})

    assert cfg.api_key == ""
    assert cfg.request_timeout_s == 120.0
    assert cfg.stall_timeout_s == 300.0


def test_stall_timeout_env_and_cli_override(tmp_path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({"base_url": "http://127.0.0.1:8000", "stall_timeout_s": 12.5}), encoding="utf-8"
    )

    assert load_config(cfg_path, environ={}).stall_timeout_s == 12.5
    assert load_config(cfg_path, environ={"MYHAND_STALL_TIMEOUT_S": "5"}).stall_timeout_s == 5.0
    assert load_config(cfg_path, {"stall_timeout_s": 2.5}, environ={}).stall_timeout_s == 2.5


def test_cache_keepalive_env_and_cli_override(tmp_path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({"base_url": "http://127.0.0.1:8000", "cache_keepalive_s": 180}), encoding="utf-8"
    )

    assert load_config(cfg_path, environ={}).cache_keepalive_s == 180.0
    assert load_config(cfg_path, environ={"MYHAND_CACHE_KEEPALIVE_S": "60"}).cache_keepalive_s == 60.0
    assert load_config(cfg_path, {"cache_keepalive_s": 30}, environ={}).cache_keepalive_s == 30.0
    assert load_config(cfg_path, {"cache_keepalive_s": -1}, environ={}).cache_keepalive_s == 0.0

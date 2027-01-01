"""GUI-facing configuration: safe overview, validation and connectivity checks.

The web workbench (and therefore the Windows desktop app) uses this module to
let people configure model service and agent settings entirely in the UI.
Secrets are written to the user-level config file but never echoed back.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import Config, ConfigError, load_config
from .runtime.agent import find_bash
from .runtime.providers import ModelError, get_provider
from .settings import home_dir, read_settings, settings_path, write_settings

PRESETS = [
    {"id": "deepseek", "name": "DeepSeek", "provider": "chat",
     "base_url": "https://api.deepseek.com", "model": "deepseek-flash"},
    {"id": "openai", "name": "OpenAI", "provider": "chat",
     "base_url": "https://api.openai.com/v1", "model": "gpt-5.6"},
    {"id": "anthropic", "name": "Anthropic", "provider": "anthropic",
     "base_url": "https://api.anthropic.com", "model": "claude-sonnet-5-6"},
    {"id": "qwen", "name": "通义千问", "provider": "chat",
     "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "qwen3.7-plus"},
    {"id": "ollama", "name": "Ollama（本地）", "provider": "chat",
     "base_url": "http://127.0.0.1:11434/v1", "model": "qwen4"},
    {"id": "custom", "name": "自定义 OpenAI 兼容服务", "provider": "chat",
     "base_url": "", "model": ""},
]

# Models commonly offered by each configured service, shown in the model picker.
MODEL_CATALOG = {
    "api.deepseek.com": ["deepseek-flash", "deepseek-v4-pro"],
    "api.openai.com": ["gpt-6-astra", "gpt-5.6", "gpt-5.6-terra", "gpt-5.6-luna"],
    "api.anthropic.com": ["claude-fable-5-2", "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5"],
    "dashscope.aliyuncs.com": ["qwen4-max", "qwen3.8-max", "qwen3.7-plus", "qwen3.8-flash", "qwen3-coder-flash"],
    "127.0.0.1:11434": ["qwen4", "qwen3.6", "gpt-oss", "llama3.1"],
    "localhost:11434": ["qwen4", "qwen3.6", "gpt-oss", "llama3.1"],
}


def suggested_models(provider: str, base_url: str, current: str = "") -> list[str]:
    """Models likely available on the configured service, with the current model first."""
    parsed = urlparse(base_url)
    host = (parsed.hostname or "").lower()
    key = f"{host}:{parsed.port}" if parsed.port else host
    candidates = MODEL_CATALOG.get(key, [])
    if not candidates and provider == "anthropic":
        candidates = MODEL_CATALOG["api.anthropic.com"]
    models: list[str] = []
    for name in [current, *candidates]:
        if name and name not in models:
            models.append(name)
    return models

STR_FIELDS = {
    "provider", "base_url", "model", "api_key", "api_key_env",
    "reasoning_effort", "reasoning_summary", "service_tier",
}
NUM_FIELDS = {
    "max_cost_usd", "max_turns", "bash_timeout_s", "request_timeout_s",
    "stall_timeout_s", "output_max_chars", "cache_keepalive_s",
    "cache_keepalive_max", "context_window", "image_max_bytes", "max_output_tokens",
}
BOOL_FIELDS = {"progress_updates", "next_question", "parallel_tool_calls"}
OBJ_FIELDS = {"pricing", "request_extra", "compaction"}
ALLOWED = STR_FIELDS | NUM_FIELDS | BOOL_FIELDS | OBJ_FIELDS


def prerequisites() -> dict[str, Any]:
    """Report the local runtime requirements for running bash commands."""
    bash = find_bash()
    return {
        "bash": bool(bash),
        "bash_path": bash,
        "git": bool(shutil.which("git")),
        "python": sys.version_info >= (3, 13),
        "windows": os.name == "nt",
        "install_git_hint": "winget install --id Git.Git -e",
    }


def overview(cfg: Config | None = None) -> dict[str, Any]:
    """Return everything the setup UI needs, with secrets reduced to a boolean."""
    if cfg is None:
        cfg = load_config(None, {}, require_key=False)
    settings = read_settings()
    local = urlparse(cfg.base_url).hostname in {"127.0.0.1", "localhost", "::1"}
    return {
        "provider": cfg.provider,
        "base_url": cfg.base_url,
        "model": cfg.model,
        "api_key_env": cfg.api_key_env,
        "api_key_set": bool(cfg.api_key),
        "ready": bool(cfg.api_key) or local,
        "pricing": cfg.pricing,
        "max_cost_usd": cfg.max_cost_usd,
        "max_turns": cfg.max_turns,
        "reasoning_effort": cfg.reasoning_effort,
        "context_window": cfg.context_window,
        "bash_timeout_s": cfg.bash_timeout_s,
        "request_timeout_s": cfg.request_timeout_s,
        "stall_timeout_s": cfg.stall_timeout_s,
        "output_max_chars": cfg.output_max_chars,
        "progress_updates": cfg.progress_updates,
        "theme": settings.get("theme", "auto"),
        "next_question": settings.get("next_question"),
        "presets": PRESETS,
        "prerequisites": prerequisites(),
        "config_path": str(settings_path()),
        "home": str(home_dir()),
    }


def _validate_changes(changes: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, value in changes.items():
        if key not in ALLOWED:
            raise ValueError(f"不支持的设置: {key}")
        if key in STR_FIELDS:
            if value is None or value == "":
                if key == "api_key":
                    clean[key] = ""
                continue
            if not isinstance(value, str) or len(value) > 4096:
                raise ValueError(f"{key} 必须是字符串")
            if key == "provider" and value not in {"chat", "anthropic"}:
                raise ValueError("provider 必须是 chat 或 anthropic")
            if key == "base_url":
                parsed = urlparse(value)
                if parsed.scheme not in {"http", "https"} or not parsed.netloc or any(c.isspace() for c in value):
                    raise ValueError("base_url 必须是合法的 http(s) 地址")
            if key == "api_key_env" and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
                raise ValueError("api_key_env 必须是环境变量名（如 MYHAND_API_KEY）")
            if key == "model" and len(value) > 200:
                raise ValueError("model 名称过长")
            clean[key] = value
        elif key in NUM_FIELDS:
            if value is None or value == "":
                if key in {"max_cost_usd", "max_turns", "context_window", "cache_keepalive_max", "max_output_tokens"}:
                    clean[key] = None
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{key} 必须是数字")
            if key in {"max_turns", "output_max_chars", "cache_keepalive_max", "image_max_bytes", "max_output_tokens"}:
                if not float(value).is_integer():
                    raise ValueError(f"{key} 必须是整数")
            clean[key] = value
        elif key in BOOL_FIELDS:
            if not isinstance(value, bool):
                raise ValueError(f"{key} 必须是布尔值")
            clean[key] = value
        elif key in OBJ_FIELDS:
            if value is not None and not isinstance(value, dict):
                raise ValueError(f"{key} 必须是对象")
            clean[key] = value
    return clean


def validate_merged(changes: dict[str, Any]) -> tuple[dict[str, Any], Config]:
    """Validate *changes* merged into the user settings without writing anything."""
    clean = _validate_changes(changes)
    settings = read_settings()
    settings.update(clean)
    if not clean.get("api_key", settings.get("api_key")):
        settings.pop("api_key", None)
    # Reuse config.load_config's full validation on a temporary isolated file so
    # MYHAND_CONFIG or other env overrides cannot shadow the GUI's values.
    fd, tmp = tempfile.mkstemp(prefix="myhand-config-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(settings, fh, ensure_ascii=False)
        cfg = load_config(tmp, {}, environ={}, require_key=False)
    except ConfigError as exc:
        raise ValueError(str(exc)) from None
    finally:
        try:
            Path(tmp).unlink()
        except OSError:
            pass
    return settings, cfg


def commit(settings: dict[str, Any], cfg: Config) -> Config:
    """Persist a previously validated settings dict; return the effective Config."""
    write_settings(settings)
    return cfg


def apply(changes: dict[str, Any]) -> Config:
    """Validate and persist GUI changes to the user-level config file."""
    settings, cfg = validate_merged(changes)
    return commit(settings, cfg)


def check(cfg: Config) -> dict[str, Any]:
    """Try one minimal model request with *cfg* and report success without leaking keys."""
    provider = get_provider(cfg.provider)(
        cfg.base_url,
        cfg.model,
        api_key=cfg.api_key,
        **cfg.transport_settings(),
    )
    try:
        provider.send("ping", [{"role": "user", "content": "ping"}], [])
    except (ModelError, OSError, ValueError) as exc:
        message = str(exc)
        if cfg.api_key and cfg.api_key in message:
            message = message.replace(cfg.api_key, "***")
        return {"ok": False, "message": message}
    return {"ok": True, "message": f"连接成功：{cfg.provider} / {cfg.model} @ {cfg.base_url}"}

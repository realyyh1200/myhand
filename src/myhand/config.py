"""Human-facing configuration; API keys come from env vars and never enter logs."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_API_KEY_ENV = "MYHAND_API_KEY"
CONFIG_ENV = "MYHAND_CONFIG"


class ConfigError(Exception):
    """Configuration is missing or invalid."""


@dataclass
class Config:
    provider: str = "chat"
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    api_key: str = ""
    api_key_env: str = DEFAULT_API_KEY_ENV
    bash_timeout_s: int = 120
    request_timeout_s: float = 120.0
    stall_timeout_s: float = 30.0
    max_retries: int = 2
    retry_base_s: float = 1.0
    max_turns: int = 20
    max_cost_usd: float | None = None
    output_max_chars: int = 40000
    session_dir: str | None = None
    pricing: dict[str, float] = field(default_factory=dict)

    def __repr__(self) -> str:
        # Keep secrets out of tracebacks, logs and test output.
        return f"Config(base_url={self.base_url!r}, model={self.model!r}, api_key_set={bool(self.api_key)})"


def _number(value: Any, name: str, *, integer: bool = False) -> Any:
    try:
        return int(value) if integer else float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be a number, got {value!r}") from exc


def _is_local_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"config {path} must be a JSON object")
    return data


def load_config(
    path: str | Path | None = None,
    overrides: dict[str, Any] | None = None,
    *,
    environ: dict[str, str] | None = None,
) -> Config:
    """Merge global config, project config, env vars and CLI overrides (lowest to highest)."""
    env = os.environ if environ is None else environ
    explicit = path or env.get(CONFIG_ENV)
    if explicit:
        data = _read_json(Path(explicit).expanduser())
    else:
        data = _read_json(Path.home() / ".myhand" / "config.json")
        data.update(_read_json(Path.cwd() / "myhand.json"))

    env_fields = {
        "MYHAND_PROVIDER": "provider",
        "MYHAND_BASE_URL": "base_url",
        "MYHAND_MODEL": "model",
        "MYHAND_API_KEY_ENV": "api_key_env",
        "MYHAND_BASH_TIMEOUT_S": "bash_timeout_s",
        "MYHAND_REQUEST_TIMEOUT_S": "request_timeout_s",
        "MYHAND_STALL_TIMEOUT_S": "stall_timeout_s",
        "MYHAND_MAX_RETRIES": "max_retries",
        "MYHAND_RETRY_BASE_S": "retry_base_s",
        "MYHAND_MAX_TURNS": "max_turns",
        "MYHAND_MAX_COST_USD": "max_cost_usd",
        "MYHAND_OUTPUT_MAX_CHARS": "output_max_chars",
        "MYHAND_SESSION_DIR": "session_dir",
    }
    for env_name, field_name in env_fields.items():
        if env.get(env_name) is not None:
            data[field_name] = env[env_name]
    if overrides:
        data.update({k: v for k, v in overrides.items() if v is not None})

    api_key_env = str(data.get("api_key_env") or DEFAULT_API_KEY_ENV)
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", api_key_env):
        # Never echo this field: users sometimes paste a secret here by mistake.
        raise ConfigError("api_key_env 必须是环境变量名（如 MYHAND_API_KEY），不能填写 API key 本身")
    if data.get("api_key"):
        api_key = str(data["api_key"])
    else:
        api_key = env.get(api_key_env, "")

    provider = str(data.get("provider") or "chat")
    if provider not in {"chat", "anthropic"}:
        raise ConfigError("provider 必须是 chat 或 anthropic")
    default_base = "https://api.anthropic.com" if provider == "anthropic" else DEFAULT_BASE_URL
    base_url = str(data.get("base_url") or default_base).rstrip("/")
    if not api_key and not _is_local_url(base_url):
        raise ConfigError(
            f"缺少 API key：请设置环境变量 {api_key_env}，或在配置 JSON 中填写 api_key / api_key_env"
        )

    max_cost = data.get("max_cost_usd")
    pricing = data.get("pricing") or {}
    if not isinstance(pricing, dict):
        raise ConfigError("pricing must be an object mapping rate names to numbers")

    return Config(
        provider=provider,
        base_url=base_url,
        model=str(data.get("model") or DEFAULT_MODEL),
        api_key=api_key,
        api_key_env=api_key_env,
        bash_timeout_s=_number(data.get("bash_timeout_s", 120), "bash_timeout_s", integer=True),
        request_timeout_s=_number(data.get("request_timeout_s", 120.0), "request_timeout_s"),
        stall_timeout_s=_number(data.get("stall_timeout_s", 30.0), "stall_timeout_s"),
        max_retries=_number(data.get("max_retries", 2), "max_retries", integer=True),
        retry_base_s=_number(data.get("retry_base_s", 1.0), "retry_base_s"),
        max_turns=_number(data.get("max_turns", 20), "max_turns", integer=True),
        max_cost_usd=None if max_cost is None else _number(max_cost, "max_cost_usd"),
        output_max_chars=_number(data.get("output_max_chars", 40000), "output_max_chars", integer=True),
        session_dir=str(data["session_dir"]) if data.get("session_dir") else None,
        pricing={str(k): _number(v, f"pricing.{k}") for k, v in pricing.items()},
    )

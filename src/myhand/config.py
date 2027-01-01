"""Human-facing configuration; API keys come from env vars and never enter logs."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .runtime.compaction import validate as validate_compaction
from .runtime.providers import DEFAULT_BASE_URLS
from .settings import settings_path

DEFAULT_BASE_URL = DEFAULT_BASE_URLS["chat"]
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
    stall_timeout_s: float = 300.0
    cache_keepalive_s: float = 240.0
    cache_keepalive_max: int | None = None
    max_retries: int | None = None
    retry_base_s: float = 0.2
    request_max_retries: int = 4
    stream_max_retries: int = 5
    stream_idle_timeout_ms: int = 300000
    retry_budget_s: float | None = None
    unbounded_connection_retries: bool = True
    max_turns: int | None = 1000
    max_cost_usd: float | None = None
    output_max_chars: int = 40000
    session_dir: str | None = None
    workdir: str | None = None
    pricing: dict[str, float] = field(default_factory=dict)
    shell_environment_policy: dict[str, Any] = field(default_factory=dict)
    # Request-level controls sent to the model API (aligned with FreeHand's DEFAULT_CONFIG).
    reasoning_effort: str | None = "high"
    reasoning_summary: str | None = None
    service_tier: str | None = None
    max_output_tokens: int | None = None
    parallel_tool_calls: bool = True
    keep_reasoning_items: bool = True
    send_reasoning: str = "auto"
    request_extra: dict[str, Any] = field(default_factory=dict)
    prompt_cache_key: bool = True
    progress_updates: bool = False
    image_max_bytes: int = 4_000_000
    context_window: int | None = None
    accounts: dict[str, str] = field(default_factory=dict)
    compaction: dict[str, Any] = field(default_factory=dict)

    def __repr__(self) -> str:
        # Keep secrets out of tracebacks, logs and test output.
        return f"Config(base_url={self.base_url!r}, model={self.model!r}, api_key_set={bool(self.api_key)})"

    def transport_settings(self) -> dict[str, Any]:
        """Transport-level provider arguments: budgets, retries and idle timeout."""
        return {
            "timeout_s": self.request_timeout_s,
            "stall_s": self.stall_timeout_s,
            "max_retries": self.max_retries,
            "retry_base_s": self.retry_base_s,
            "request_max_retries": self.request_max_retries,
            "stream_max_retries": self.stream_max_retries,
            "retry_budget_s": self.retry_budget_s,
            "unbounded_connection_retries": self.unbounded_connection_retries,
            "cache_keepalive_s": self.cache_keepalive_s,
        }

    def request_settings(self) -> dict[str, Any]:
        """All request-level fields shared by providers and `switch_model`."""
        return {
            "reasoning_effort": self.reasoning_effort,
            "reasoning_summary": self.reasoning_summary,
            "service_tier": self.service_tier,
            "max_output_tokens": self.max_output_tokens,
            "parallel_tool_calls": self.parallel_tool_calls,
            "keep_reasoning_items": self.keep_reasoning_items,
            "send_reasoning": self.send_reasoning,
            "request_extra": dict(self.request_extra),
            "prompt_cache_key": self.prompt_cache_key,
            "accounts": dict(self.accounts),
        }


def _number(value: Any, name: str, *, integer: bool = False) -> Any:
    try:
        return int(value) if integer else float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be a number, got {value!r}") from exc


def _json_object(value: Any, name: str) -> dict[str, Any]:
    if value is None or value == "":
        return {}
    if isinstance(value, dict):
        return dict(value)
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError) as exc:
        # Never echo the value: request_extra may carry a credential.
        raise ConfigError(f"{name} must be a JSON object") from exc
    if not isinstance(parsed, dict):
        raise ConfigError(f"{name} must be a JSON object")
    return parsed


def _bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in {"true", "1", "yes", "on"}:
        return True
    if isinstance(value, str) and value.lower() in {"false", "0", "no", "off"}:
        return False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ConfigError(f"{name} must be a boolean")


def _optional_int(value: Any, name: str) -> int | None:
    return None if value is None or value == "" else _number(value, name, integer=True)


def _optional_str(value: Any, name: str) -> str | None:
    return None if value is None or value == "" else str(value)


def _policy(value: Any) -> dict[str, Any]:
    if value is None or value == "":
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            # Never echo the value: a policy's "set" may carry a credential.
            raise ConfigError("shell_environment_policy must be valid JSON") from exc
    if not isinstance(value, dict):
        raise ConfigError("shell_environment_policy must be a JSON object")
    if value.get("set") is not None and not isinstance(value["set"], dict):
        raise ConfigError("shell_environment_policy.set must be an object")
    return value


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
    require_key: bool = True,
) -> Config:
    """Merge global config, project config, env vars and CLI overrides (lowest to highest)."""
    env = os.environ if environ is None else environ
    explicit = path or env.get(CONFIG_ENV)
    if explicit:
        data = _read_json(Path(explicit).expanduser())
    else:
        data = _read_json(settings_path())
        data.update(_read_json(Path.cwd() / "myhand.json"))

    env_fields = {
        "MYHAND_PROVIDER": "provider",
        "MYHAND_BASE_URL": "base_url",
        "MYHAND_MODEL": "model",
        "MYHAND_API_KEY_ENV": "api_key_env",
        "MYHAND_BASH_TIMEOUT_S": "bash_timeout_s",
        "MYHAND_REQUEST_TIMEOUT_S": "request_timeout_s",
        "MYHAND_STALL_TIMEOUT_S": "stall_timeout_s",
        "MYHAND_CACHE_KEEPALIVE_S": "cache_keepalive_s",
        "MYHAND_CACHE_KEEPALIVE_MAX": "cache_keepalive_max",
        "MYHAND_MAX_RETRIES": "max_retries",
        "MYHAND_RETRY_BASE_S": "retry_base_s",
        "MYHAND_REQUEST_MAX_RETRIES": "request_max_retries",
        "MYHAND_STREAM_MAX_RETRIES": "stream_max_retries",
        "MYHAND_STREAM_IDLE_TIMEOUT_MS": "stream_idle_timeout_ms",
        "MYHAND_RETRY_BUDGET_S": "retry_budget_s",
        "MYHAND_UNBOUNDED_CONNECTION_RETRIES": "unbounded_connection_retries",
        "MYHAND_MAX_TURNS": "max_turns",
        "MYHAND_MAX_COST_USD": "max_cost_usd",
        "MYHAND_OUTPUT_MAX_CHARS": "output_max_chars",
        "MYHAND_SESSION_DIR": "session_dir",
        "MYHAND_WORKDIR": "workdir",
        "MYHAND_SHELL_ENV_POLICY": "shell_environment_policy",
        "MYHAND_REASONING_EFFORT": "reasoning_effort",
        "MYHAND_REASONING_SUMMARY": "reasoning_summary",
        "MYHAND_SERVICE_TIER": "service_tier",
        "MYHAND_MAX_OUTPUT_TOKENS": "max_output_tokens",
        "MYHAND_PARALLEL_TOOL_CALLS": "parallel_tool_calls",
        "MYHAND_KEEP_REASONING_ITEMS": "keep_reasoning_items",
        "MYHAND_SEND_REASONING": "send_reasoning",
        "MYHAND_REQUEST_EXTRA": "request_extra",
        "MYHAND_PROMPT_CACHE_KEY": "prompt_cache_key",
        "MYHAND_PROGRESS_UPDATES": "progress_updates",
        "MYHAND_IMAGE_MAX_BYTES": "image_max_bytes",
        "MYHAND_CONTEXT_WINDOW": "context_window",
        "MYHAND_ACCOUNTS": "accounts",
        "MYHAND_COMPACTION": "compaction",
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
    default_base = DEFAULT_BASE_URLS[provider]
    base_url = str(data.get("base_url") or default_base).rstrip("/")
    if require_key and not api_key and not _is_local_url(base_url):
        raise ConfigError(
            f"缺少 API key：请设置环境变量 {api_key_env}，或在配置 JSON 中填写 api_key / api_key_env"
        )

    max_cost = data.get("max_cost_usd")
    if isinstance(max_cost, bool):
        raise ConfigError("max_cost_usd must be a positive number or null")
    max_cost_value = None if max_cost is None else _number(max_cost, "max_cost_usd")
    if max_cost_value is not None and max_cost_value <= 0:
        raise ConfigError("max_cost_usd must be a positive number or null")
    pricing = data.get("pricing") or {}
    if not isinstance(pricing, dict):
        raise ConfigError("pricing must be an object mapping rate names to numbers")

    effort = _optional_str(
        data.get("reasoning_effort", Config.reasoning_effort), "reasoning_effort"
    )
    if effort is not None and effort not in {"none", "off", "low", "medium", "high", "xhigh", "max"}:
        raise ConfigError("reasoning_effort must be one of none/off/low/medium/high/xhigh/max")
    send_reasoning = str(data.get("send_reasoning", "auto")).lower()
    if send_reasoning not in {"auto", "on", "true", "always", "off", "false", "never"}:
        raise ConfigError("send_reasoning must be auto or a boolean")
    cache_keepalive_max = _optional_int(data.get("cache_keepalive_max"), "cache_keepalive_max")
    if cache_keepalive_max is not None and cache_keepalive_max < 0:
        raise ConfigError("cache_keepalive_max must be a non-negative integer")

    def retry_count(value: Any, name: str, default: int) -> int:
        n = _number(default if value is None or value == "" else value, name, integer=True)
        if not 0 <= n <= 100:
            raise ConfigError(f"{name} must be between 0 and 100")
        return n

    legacy_retries = _optional_int(data.get("max_retries"), "max_retries")
    if legacy_retries is not None and not 0 <= legacy_retries <= 100:
        raise ConfigError("max_retries must be between 0 and 100")
    request_max_retries = retry_count(data.get("request_max_retries"), "request_max_retries", 4)
    stream_max_retries = retry_count(data.get("stream_max_retries"), "stream_max_retries", 5)
    stream_idle_timeout_ms = _number(data.get("stream_idle_timeout_ms", 300000), "stream_idle_timeout_ms", integer=True)
    if stream_idle_timeout_ms < 1:
        raise ConfigError("stream_idle_timeout_ms must be a positive integer")
    retry_budget_s = None if data.get("retry_budget_s") in (None, "") else max(
        0.0, _number(data["retry_budget_s"], "retry_budget_s")
    )
    unbounded_connection_retries = _bool(
        data.get("unbounded_connection_retries", True), "unbounded_connection_retries"
    )
    max_turns = _optional_int(data.get("max_turns", 1000), "max_turns")

    compaction = _json_object(data.get("compaction"), "compaction")
    try:
        compaction = validate_compaction(compaction)
    except ValueError as exc:
        raise ConfigError(f"compaction: {exc}") from exc

    return Config(
        provider=provider,
        base_url=base_url,
        model=str(data.get("model") or DEFAULT_MODEL),
        api_key=api_key,
        api_key_env=api_key_env,
        bash_timeout_s=_number(data.get("bash_timeout_s", 120), "bash_timeout_s", integer=True),
        request_timeout_s=_number(data.get("request_timeout_s", 120.0), "request_timeout_s"),
        stall_timeout_s=_number(
            data["stall_timeout_s"] if data.get("stall_timeout_s") is not None else stream_idle_timeout_ms / 1000,
            "stall_timeout_s",
        ),
        cache_keepalive_s=max(0.0, _number(data.get("cache_keepalive_s", 240.0), "cache_keepalive_s")),
        cache_keepalive_max=cache_keepalive_max,
        max_retries=legacy_retries,
        retry_base_s=_number(data.get("retry_base_s", 0.2), "retry_base_s"),
        request_max_retries=request_max_retries,
        stream_max_retries=stream_max_retries,
        stream_idle_timeout_ms=stream_idle_timeout_ms,
        retry_budget_s=retry_budget_s,
        unbounded_connection_retries=unbounded_connection_retries,
        max_turns=max_turns,
        max_cost_usd=max_cost_value,
        output_max_chars=_number(data.get("output_max_chars", 40000), "output_max_chars", integer=True),
        session_dir=str(data["session_dir"]) if data.get("session_dir") else None,
        workdir=str(data["workdir"]) if data.get("workdir") else None,
        pricing={str(k): _number(v, f"pricing.{k}") for k, v in pricing.items()},
        shell_environment_policy=_policy(data.get("shell_environment_policy")),
        reasoning_effort=effort,
        reasoning_summary=_optional_str(data.get("reasoning_summary"), "reasoning_summary"),
        service_tier=_optional_str(data.get("service_tier"), "service_tier"),
        max_output_tokens=_optional_int(data.get("max_output_tokens"), "max_output_tokens"),
        parallel_tool_calls=_bool(data.get("parallel_tool_calls", True), "parallel_tool_calls"),
        keep_reasoning_items=_bool(data.get("keep_reasoning_items", True), "keep_reasoning_items"),
        send_reasoning=send_reasoning,
        request_extra=_json_object(data.get("request_extra"), "request_extra"),
        prompt_cache_key=_bool(data.get("prompt_cache_key", True), "prompt_cache_key"),
        progress_updates=_bool(data.get("progress_updates", False), "progress_updates"),
        image_max_bytes=_number(data.get("image_max_bytes", 4_000_000), "image_max_bytes", integer=True),
        context_window=_optional_int(data.get("context_window"), "context_window"),
        accounts={
            str(k): str(v)
            for k, v in _json_object(data.get("accounts"), "accounts").items()
        },
        compaction=compaction,
    )

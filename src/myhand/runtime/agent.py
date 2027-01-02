"""Minimal agent loop: one bash tool, an editable transcript, and a per-turn meter."""

from __future__ import annotations

import copy
import getpass
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

try:
    from . import compaction
    from .calltrace import CallTrace, ContentTrace, Journal, RequestTrace, trace_dir
    from .images import inline_images, strip_images
    from .osutil import NO_BASH, SessionLock, bash_argv, bash_env, find_bash, popen
    from .progress import PROMPT as PROGRESS_PROMPT
    from .progress import Reminder
    from .providers import (
        DEFAULT_BASE_URLS,
        UNPAIRED,
        AnthropicProvider,
        ModelError,
        Provider,
        StreamCancelled,
        get_provider,
    )
    from .shellenv import filter_env
    from .snapshots import SnapshotStore
except ImportError:
    # Task containers copy runtime/*.py flat, with no parent package.
    import compaction
    from calltrace import CallTrace, ContentTrace, Journal, RequestTrace, trace_dir
    from images import inline_images, strip_images
    from osutil import NO_BASH, SessionLock, bash_argv, bash_env, find_bash, popen
    from progress import PROMPT as PROGRESS_PROMPT
    from progress import Reminder
    from providers import (
        DEFAULT_BASE_URLS,
        UNPAIRED,
        AnthropicProvider,
        ModelError,
        Provider,
        StreamCancelled,
        get_provider,
    )
    from shellenv import filter_env
    from snapshots import SnapshotStore

DEFAULT_TIMEOUT_S = 120
DEFAULT_OUTPUT_MAX_CHARS = 40000
DEFAULT_API_KEY_ENV = "MYHAND_API_KEY"
EMPTY_REPLY_DELAY_S = 0.2
PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompt.md"
NO_RESULT = "[harness] 该工具调用没有结果：agent 进程在返回前已停止"


def now() -> float:
    return time.monotonic()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def kill_tree(proc: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass


def _current_user() -> str:
    try:
        return getpass.getuser() or "当前用户"
    except (OSError, KeyError, ValueError):
        return "当前用户"


def tool_specs(user: str | None = None, *, interactive: bool = True) -> list[dict[str, Any]]:
    """The one tool, bash. Interactive sessions require a plain-language description."""
    name = user or _current_user()
    specs: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "bash",
                "description": (
                    f"以 {name} 用户身份在配置的工作目录执行 bash 命令（bash -lc）。返回合并后的 stdout/stderr 与退出码；"
                    "超过 timeout_s 秒会杀掉整个进程组（默认值见配置）。"
                    "需要持续运行的任务请后台启动并把输出写到日志：nohup CMD > LOG 2>&1 & 之后再看 LOG。"
                    + ("在 Windows 上命令在 Git Bash 中运行，请使用 bash/POSIX 语法与路径；需要原生 Windows 工具时显式调用 powershell.exe 或 cmd.exe。"
                       if os.name == "nt" else "")
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "timeout_s": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 86400,
                            "description": "超时秒数，超过后杀掉整个进程组",
                        },
                    },
                    "required": ["command"],
                    "additionalProperties": False,
                },
            },
        }
    ]
    if interactive:
        params = specs[0]["function"]["parameters"]
        params["properties"]["description"] = {
            "type": "string",
            "description": (
                "必填：用主动语态、简洁清楚地说明这条命令做什么，使用用户的语言。"
                "不要用「复杂」「有风险」这类含糊词，也不要复述命令文本、参数或文件路径："
                "人通常只看到这句说明而看不到命令本身。"
                "简单命令（git、npm、常见 CLI）保持简短（约 5–10 个词）；"
                "管道或冷门参数等不易一眼看懂的命令，补充足够上下文说明它做了什么。"
                "例如 ls →「列出当前目录文件」；git status →「查看工作区状态」；"
                "npm install →「安装项目依赖」；"
                "find . -name '*.tmp' -delete →「递归查找并删除临时文件」。"
            ),
        }
        params["required"].append("description")
    return specs


def truncate_output(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    omitted = len(text) - head - tail
    return text[:head] + f"\n... [{omitted} chars omitted] ...\n" + text[-tail:]


def normalize_usage(usage: dict[str, Any]) -> dict[str, int]:
    cached = usage.get("cached_tokens")
    if cached is None:
        details = usage.get("prompt_tokens_details") or {}
        cached = details.get("cached_tokens", 0) if isinstance(details, dict) else 0
    return {
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "cached_tokens": int(cached or 0),
        "cache_write_tokens": int(usage.get("cache_write_tokens") or 0),
    }


def estimate_tokens(items: list[dict[str, Any]]) -> int:
    return sum(len(json.dumps(item, ensure_ascii=False)) for item in items) // 4


def is_context_overflow(exc: ModelError) -> bool:
    return compaction.overflow(exc)


def is_local_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


class Agent:
    """Owns the transcript and drives one model call -> tool execution cycle at a time."""

    def __init__(
        self,
        session: str | Path,
        provider: Provider,
        *,
        max_turns: int | None = 1000,
        max_cost_usd: float | None = None,
        default_timeout_s: int = DEFAULT_TIMEOUT_S,
        output_max_chars: int = DEFAULT_OUTPUT_MAX_CHARS,
        pricing: dict[str, float] | None = None,
        prompt_path: str | Path | None = None,
        observer: Callable[[str, dict[str, Any]], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        drain_messages: Callable[[], list[str]] | None = None,
        workdir: str | Path | None = None,
        context_prefix: str = "",
        pre_bash_hook: Callable[[str], str | None] | None = None,
        post_bash_hook: Callable[[str, int, float], None] | None = None,
        shell_env_policy: dict[str, Any] | None = None,
        api_key_env: str = DEFAULT_API_KEY_ENV,
        interactive: bool = True,
        progress_updates: bool = False,
        context_window: int | None = None,
        compaction_cfg: dict[str, Any] | None = None,
        provider_name: str = "",
        cache_keepalive_s: float = 240.0,
        cache_keepalive_max: int | None = None,
    ) -> None:
        self.session = Path(session)
        self.transcript_path = self.session / "transcript.json"
        self.last_good_path = self.session / "transcript.last_good.json"
        self.meta_path = self.session / ".state" / "meta.json"
        self.trace = CallTrace(self.session / "log" / "trace.jsonl")
        self.journal = Journal(self.session / "log" / "journal.jsonl")
        self.content_trace = ContentTrace(trace_dir(self.session))
        self.request_trace = RequestTrace(trace_dir(self.session))
        self.workdir = Path(workdir).resolve() if workdir is not None else None
        self.snapshots = SnapshotStore(self.workdir, self.session / ".state") if self.workdir else None
        self.tools_gate: threading.Event | None = None
        self._last_snap: threading.Event | None = None
        self._snapshot_commit: str | None = None
        self.lock = SessionLock(self.session / ".state" / "session.lock")
        self.provider = provider
        self.max_turns = max_turns
        self.max_cost_usd = max_cost_usd
        self.default_timeout_s = default_timeout_s
        self.output_max_chars = output_max_chars
        # Per-million-token rates: input, cached, output.
        self.pricing = pricing
        self.prompt_template = Path(prompt_path or PROMPT_PATH).read_text(encoding="utf-8")
        self.interactive = interactive
        self.tools = tool_specs(interactive=interactive)
        # Human-facing events only; the observer never feeds anything back into the transcript.
        self.observer = observer
        self.cancel_check = cancel_check
        self.drain_messages = drain_messages
        self.context_prefix = context_prefix
        self.pre_bash_hook = pre_bash_hook
        self.post_bash_hook = post_bash_hook
        self.shell_env_policy = shell_env_policy
        self.api_key_env = api_key_env
        self.progress_updates = progress_updates
        self.context_window = context_window
        self.compaction = compaction.validate(compaction_cfg) if compaction_cfg else {}
        self.provider_name = provider_name
        self.cache_keepalive_s = cache_keepalive_s
        self.cache_keepalive_max = cache_keepalive_max
        self._last_wire: dict[str, Any] | None = None
        self._cache_t0 = 0.0
        self._last_cache_tokens = 0
        self._keepalive_off = False
        self._keepalive_refreshes = 0
        self._proc: subprocess.Popen[bytes] | None = None

        self.items: list[dict[str, Any]] = []
        self.meta: dict[str, Any] = {
            "turn": 0,
            "model_calls": 0,
            "tool_calls": 0,
            "bash_calls": 0,
            "input_tokens": 0,
            "cached_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
            "cost_known": bool(pricing),
            "transcript_edits": 0,
            "rollbacks": 0,
            "tool_pair_repairs": 0,
            "crashes": 0,
            "compactions": 0,
            "images_stripped": 0,
            "reasoning_strips": 0,
            "cache_keepalives": 0,
            "cache_keepalive_cost_usd": 0.0,
            "elapsed_s": 0.0,
        }
        self._started_at = now()
        self._transcript_sha = ""
        self.edited_pending = False
        self._consecutive_rollbacks = 0
        self._started = False

    def start(self, task: str) -> None:
        self.session.mkdir(parents=True, exist_ok=True)
        saved_meta = self._read_meta()
        if saved_meta:
            self.meta.update(saved_meta)
        self._started_at = now()
        resumed = False
        if self.transcript_path.exists():
            resumed = True
            raw = self.transcript_path.read_bytes()
            try:
                items = json.loads(raw.decode("utf-8"))
                if not isinstance(items, list):
                    raise ValueError("transcript must be a JSON array")
            except (ValueError, UnicodeDecodeError):
                if not self._restore_last_good():
                    raise
                self._record_crash("invalid transcript.json; restored last_good")
            else:
                self.items = items
                self._transcript_sha = sha(raw)
                self._repair_in_place("startup")
        elif self.last_good_path.exists():
            resumed = True
            if self._restore_last_good():
                self._record_crash("missing transcript.json; restored last_good")
        else:
            if self.context_prefix:
                task = self.context_prefix + task
            self.items = [{"role": "user", "content": task, "origin": "user"}]
            self.save_transcript()
            self.save_meta()
        if resumed and task:
            self.items.append({"role": "user", "content": task, "origin": "user"})
            self.save_transcript()
        self._started = True

    def _record_crash(self, reason: str) -> None:
        self.meta["crashes"] = self.meta.get("crashes", 0) + 1
        self.save_meta()
        # Keep only a short recovery reason here; never write credentials or stack traces.
        crash_path = self.session / ".state" / "last_error.txt"
        crash_path.parent.mkdir(parents=True, exist_ok=True)
        crash_path.write_text(f"recovered: {reason}\n", encoding="utf-8")
        if self.observer:
            self.observer("crash_recovery", {"reason": reason})

    def _read_meta(self) -> dict[str, Any]:
        try:
            loaded = json.loads(self.meta_path.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_meta(self) -> None:
        self.meta_path.parent.mkdir(parents=True, exist_ok=True)
        self.meta_path.write_text(json.dumps(self.meta, ensure_ascii=False, indent=2), encoding="utf-8")

    def save_transcript(self) -> None:
        data = json.dumps(self.items, ensure_ascii=False, indent=2).encode("utf-8")
        self.transcript_path.parent.mkdir(parents=True, exist_ok=True)
        self.transcript_path.write_bytes(data)
        self._transcript_sha = sha(data)

    def save_last_good(self, items: list[dict[str, Any]]) -> None:
        data = json.dumps(items, ensure_ascii=False, indent=2).encode("utf-8")
        self.last_good_path.parent.mkdir(parents=True, exist_ok=True)
        self.last_good_path.write_bytes(data)

    def _repair_in_place(self, reason: str) -> int:
        """Give tool calls without a result an explicit error result and tell the model."""
        pair_calls = getattr(self.provider, "pair_calls", Provider.pair_calls)
        added = pair_calls(self.items, NO_RESULT)
        if not added:
            return 0
        self.items.append(
            {
                "role": "harness",
                "content": (
                    f"[harness] {added} 个工具调用没有结果，因为 agent 进程在返回前停止；"
                    "已各自补一条错误结果。若仍需要请重新执行。"
                ),
            }
        )
        self.save_transcript()
        self.meta["tool_pair_repairs"] = self.meta.get("tool_pair_repairs", 0) + added
        self.save_meta()
        self.journal.record("tool_result_repair", self.meta["turn"], added=added, reason=reason)
        if self.observer:
            self.observer("repair", {"reason": reason, "added": added})
        return added

    def _strip_images_in_place(self, reason: str) -> int:
        repaired, removed = strip_images(self.items)
        if not removed:
            return 0
        self.items = repaired
        self.save_transcript()
        self.meta["images_stripped"] = self.meta.get("images_stripped", 0) + removed
        self.save_meta()
        if self.observer:
            self.observer("images_stripped", {"reason": reason, "removed": removed})
        return removed

    def _strip_reasoning_in_place(self, reason: str) -> int:
        strip = getattr(self.provider, "strip_reasoning", None)
        if strip is None:
            return 0
        removed = strip(self.items)
        if not removed:
            return 0
        self.save_transcript()
        self.meta["reasoning_strips"] = self.meta.get("reasoning_strips", 0) + removed
        self.save_meta()
        if self.observer:
            self.observer("reasoning_stripped", {"reason": reason, "removed": removed})
        return removed

    def _compaction_event(self, kind: str, **fields: Any) -> None:
        self.journal.record(kind, self.meta["turn"], **fields)
        if self.observer:
            self.observer(kind, fields)

    def compact_context(self, *, force: bool = False) -> bool:
        """Opt-in rolling summary; also the last resort when the API rejects an oversized context."""
        opts = compaction.settings(
            self.compaction,
            getattr(self, "provider_name", "") or type(self.provider).__name__,
            getattr(self.provider, "model", ""),
        )
        before = compaction.context_tokens(self)
        limit = compaction.threshold(opts, self.context_window)
        if not force and (not opts["enabled"] or limit is None or before <= limit):
            return False
        prepared = compaction.prepare(self.items, opts["keep_recent_tokens"])
        if prepared is None:
            if not force or len(self.items) < 3:
                return False
            # On overflow, even a short transcript may be too large for the API; keep the last two native items.
            prepared = {
                "cut": len(self.items) - 2,
                "previous": "",
                "history": self.items[:-2],
                "prefix": [],
                "kept": self.items[-2:],
            }
        if self.cancel_check and self.cancel_check():
            return False
        original = self.items
        original_sha = self._transcript_sha
        reason = "overflow" if force else "threshold"
        self._compaction_event("compaction_start", tokens_before=before, reason=reason)
        summary = ""
        try:
            tasks = [(prepared["history"], prepared["previous"], False)]
            if prepared["prefix"]:
                tasks.append((prepared["prefix"], "", True))
            base_settings = dict(getattr(self.provider, "settings", {}) or {})
            summary_provider = copy.copy(self.provider)
            summary_settings = dict(base_settings)
            summary_settings["send_reasoning"] = "off"
            summary_settings["reasoning_effort"] = "none"
            extra = {
                k: v for k, v in dict(summary_settings.get("request_extra") or {}).items()
                if k not in {
                    "tools", "tool_choice", "parallel_tool_calls", "messages", "input", "system",
                    "instructions", "max_tokens", "max_completion_tokens", "max_output_tokens",
                    "response_format", "text",
                }
            }
            summary_settings["request_extra"] = extra
            summary_provider.settings = summary_settings
            parts: list[str] = []
            for messages, previous, split in tasks:
                if not messages and not previous:
                    continue
                content = compaction.prompt(messages, previous, split)
                cap = int(base_settings.get("max_output_tokens") or 16384)
                if self.context_window:
                    cap = min(
                        cap,
                        int(self.context_window)
                        - compaction.estimate([{"role": "user", "content": content}])
                        - compaction.estimate(compaction.SYSTEM)
                        - 1024,
                    )
                if cap < 256:
                    raise ValueError("no context space left to generate a summary")
                summary_settings["max_output_tokens"] = cap
                resp = summary_provider.send(
                    compaction.SYSTEM,
                    [{"role": "user", "content": content}],
                    [],
                    listener=None,
                    cancel_check=self.cancel_check,
                )
                self._account(resp.get("usage") or {})
                assistant = resp.get("assistant") or {}
                calls = assistant.get("tool_calls") or []
                reply = str(assistant.get("content") or "")
                if calls or not reply.strip():
                    raise ValueError("摘要为空、包含工具调用或请求未完成")
                parts.append(("## 当前任务（早期消息）\n" if split else "") + reply.strip())
            summary = "\n\n".join(parts)
        except StreamCancelled:
            return False
        except (ModelError, ValueError, OSError) as exc:
            # Keep the failure out of model context; the original history stays authoritative.
            self._compaction_event("compaction_failed", error=str(exc))
            return False

        kept = prepared["kept"]
        if type(self.provider).__name__ == "AnthropicProvider":
            # Thinking is bound to the old prefix; strip it on copies so the archive keeps the original.
            kept = [copy.deepcopy(it) if isinstance(it, dict) else it for it in kept]
            strip = getattr(self.provider, "strip_reasoning", None)
            if strip:
                strip(kept)
        replacement = [{"role": "user", "content": compaction.PREFIX + summary + compaction.SUFFIX}, *kept]
        if not summary or compaction.estimate(replacement) >= compaction.estimate(original):
            self._compaction_event("compaction_failed", error="the summary would not reduce the context")
            return False
        self.load_transcript_if_edited()
        if self._transcript_sha != original_sha:
            self._compaction_event(
                "compaction_failed", error="the transcript changed while summarizing; kept the edit"
            )
            return False

        outputs_dir = self.session / "log" / "outputs"
        outputs_dir.mkdir(parents=True, exist_ok=True)
        archive = outputs_dir / f"compaction-{self.meta['turn']:04d}-{uuid.uuid4().hex[:8]}.json"
        tmp = archive.with_suffix(".json.tmp")
        tmp.write_bytes((json.dumps({"items": original}, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        os.replace(tmp, archive)
        self.content_trace.edit(self.meta["turn"], "compaction", original, replacement)
        self.items = replacement
        self.meta.pop("compaction_usage", None)
        self.edited_pending = True
        old_estimate = estimate_tokens(original)
        new_estimate = estimate_tokens(replacement)
        tokens_after = compaction.context_tokens(self)
        self.meta["compactions"] = self.meta.get("compactions", 0) + 1
        self.save_transcript()
        self.save_meta()
        self._compaction_event(
            "compaction",
            tokens_before=old_estimate,
            tokens_after=new_estimate,
            estimated_tokens_before=before,
            estimated_tokens_after=tokens_after,
            saved_tokens=old_estimate - new_estimate,
            old_items=len(original),
            new_items=len(replacement),
            archive=str(archive),
            reason=reason,
        )
        return True

    def _compact_context(self) -> bool:
        """Backwards-compatible wrapper for the overflow fallback path."""
        return self.compact_context(force=True)

    def _restore_last_good(self) -> bool:
        if not self.last_good_path.exists():
            return False
        try:
            data = self.last_good_path.read_bytes()
            items = json.loads(data.decode("utf-8"))
            if not isinstance(items, list):
                return False
        except (OSError, ValueError, UnicodeDecodeError):
            return False
        self.transcript_path.parent.mkdir(parents=True, exist_ok=True)
        self.transcript_path.write_bytes(data)
        self._transcript_sha = sha(data)
        self.items = items
        self.edited_pending = False
        self.meta["rollbacks"] = self.meta.get("rollbacks", 0) + 1
        self.save_meta()
        if self.observer:
            self.observer("rollback", {"reason": "restored transcript.last_good.json"})
        return True

    def load_transcript_if_edited(self) -> bool:
        if not self.transcript_path.exists():
            return False
        raw = self.transcript_path.read_bytes()
        if sha(raw) == self._transcript_sha:
            return False
        try:
            items = json.loads(raw.decode("utf-8"))
            if not isinstance(items, list):
                raise ValueError("transcript must be a JSON array")
        except (ValueError, UnicodeDecodeError):
            if self._restore_last_good():
                return False
            raise
        self.items = items
        self._transcript_sha = sha(raw)
        self.edited_pending = True
        self._last_wire = None  # A changed prefix would pay for a new cache write.
        self.meta["transcript_edits"] += 1
        return True

    def _provider_name(self) -> str:
        return "anthropic" if isinstance(self.provider, AnthropicProvider) else "chat"

    def _provider_settings(self, target: type[Provider]) -> dict[str, Any]:
        provider = self.provider
        settings: dict[str, Any] = {
            "api_key": getattr(provider, "api_key", ""),
            "settings": dict(getattr(provider, "settings", {})),
            "timeout_s": getattr(provider, "timeout_s", 120.0),
            "stall_s": getattr(provider, "stall_s", 300.0),
            "max_retries": getattr(provider, "max_retries", None),
            "retry_base_s": getattr(provider, "retry_base_s", 0.2),
            "request_max_retries": getattr(provider, "request_max_retries", 4),
            "stream_max_retries": getattr(provider, "stream_max_retries", 5),
            "retry_budget_s": getattr(provider, "retry_budget_s", None),
            "unbounded_connection_retries": getattr(provider, "unbounded_connection_retries", True),
            "cache_keepalive_s": getattr(provider, "cache_keepalive_s", 0.0),
        }
        if target is AnthropicProvider:
            settings["max_tokens"] = getattr(provider, "max_tokens", 128000)
        return settings

    def switch_model(
        self,
        model: str | None = None,
        *,
        provider: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> dict[str, str]:
        """Switch this session's model/protocol between turns; never writes global config.

        Transcript items are canonical internal items, so no wire-format conversion is
        needed. Model-specific reasoning fields are cleared and recorded in ContentTrace,
        and a harness note tells the next model what happened.
        """
        with self.lock:
            if not self._started:
                # `/model` may be used before the first task; initialise session state lazily.
                self.session.mkdir(parents=True, exist_ok=True)
                saved_meta = self._read_meta()
                if saved_meta:
                    self.meta.update(saved_meta)
                self._started = True
            self.load_transcript_if_edited()
            before_name = self._provider_name()
            old_model = getattr(self.provider, "model", "")
            name = (provider or before_name).strip().lower()
            cls = get_provider(name)
            target_model = (model or "").strip() or old_model
            switching_protocol = name != before_name
            target_base = (base_url or "").rstrip("/")
            if not target_base:
                target_base = (
                    DEFAULT_BASE_URLS[name]
                    if switching_protocol
                    else getattr(self.provider, "base_url", DEFAULT_BASE_URLS[name])
                )
            settings = self._provider_settings(cls)
            if api_key is not None:
                key = api_key
            elif switching_protocol or not settings["api_key"]:
                key = os.environ.get(self.api_key_env, "")
            else:
                key = settings["api_key"]
            if not key and not is_local_url(target_base):
                raise ValueError(f"缺少 API key：请设置环境变量 {self.api_key_env} 或显式提供凭据")
            settings["api_key"] = key
            new_provider = cls(target_base, target_model, **settings)

            previous = list(self.items)
            cleaned: list[dict[str, Any]] = []
            cleared = 0
            for item in previous:
                if item.get("role") == "assistant" and ("thinking" in item or "thinking_signature" in item):
                    cleaned.append(
                        {k: v for k, v in item.items() if k not in {"thinking", "thinking_signature"}}
                    )
                    cleared += 1
                else:
                    cleaned.append(item)
            if cleared:
                self.content_trace.edit(self.meta["turn"], "model_switch", previous, cleaned)
                self.items = cleaned
            self.provider = new_provider
            self._last_wire = None
            self._keepalive_off = False
            notice = f"[harness] the person switched the model to {target_model} ({name})"
            if cleared:
                notice += f"; cleared {cleared} reasoning field(s) from earlier turns"
            self.items.append({"role": "harness", "content": notice})
            self.journal.record(
                "model_switch",
                self.meta["turn"],
                provider_before=before_name,
                provider_after=name,
                model_before=old_model,
                model_after=target_model,
                base_url=target_base,
                cleared=cleared,
            )
            self.save_transcript()
            self.save_meta()
            if self.observer:
                self.observer(
                    "model_switch",
                    {
                        "provider_before": before_name,
                        "provider_after": name,
                        "model_before": old_model,
                        "model_after": target_model,
                        "cleared": cleared,
                    },
                )
            return {"provider": name, "model": target_model, "base_url": target_base}

    def system_prompt(self) -> str:
        prompt = (
            self.prompt_template
            .replace("{transcript_path}", str(self.transcript_path))
            .replace("{image_part}", getattr(self.provider, "image_part", "一个图片部件"))
        )
        return prompt + PROGRESS_PROMPT if self.progress_updates else prompt

    def status_line(self) -> str:
        window = f" / {self.context_window:,}" if self.context_window else ""
        parts = [
            f"[harness] turn {self.meta['turn']}",
            f"context ~{compaction.context_tokens(self):,} tokens{window}",
            f"total in {self.meta['input_tokens']:,} (cached {self.meta['cached_tokens']:,}) "
            f"out {self.meta['output_tokens']:,}",
        ]
        if self.pricing and self.meta["cost_usd"] > 0:
            parts.append(f"${self.meta['cost_usd']:.2f}")
        elif not self.pricing:
            parts.append("cost unknown")
        if self.max_cost_usd is not None:
            parts.append(f"max ${self.max_cost_usd:.2f}")
        parts.append(f"{now() - self._started_at:.1f}s elapsed")
        return " | ".join(parts)

    def _usage_cost(self, norm: dict[str, int]) -> float:
        if not self.pricing:
            return 0.0
        million = 1_000_000.0
        inp, out, cached = norm["prompt_tokens"], norm["completion_tokens"], norm["cached_tokens"]
        written = norm["cache_write_tokens"]
        return (
            max(inp - cached - written, 0) * self.pricing.get("input", 0.0)
            + cached * self.pricing.get("cached", 0.0)
            + written * self.pricing.get("cache_write", self.pricing.get("input", 0.0))
            + out * self.pricing.get("output", 0.0)
        ) / million

    def _account(self, usage: dict[str, Any]) -> None:
        norm = normalize_usage(usage)
        self.meta["input_tokens"] += norm["prompt_tokens"]
        self.meta["output_tokens"] += norm["completion_tokens"]
        self.meta["cached_tokens"] += norm["cached_tokens"]
        self.meta["cost_usd"] += self._usage_cost(norm)

    def _cache_rates(self) -> tuple[float, float]:
        """Per-token read/write rates; a refresh only pays when reading is cheaper than writing."""
        rates = self.pricing or {}
        million = 1_000_000.0
        return (
            float(rates.get("cached", 0.0)) / million,
            float(rates.get("cache_write", rates.get("input", 0.0))) / million,
        )

    def _arm_keepalive(self, resp: dict[str, Any]) -> None:
        """Arm the exact cached wire payload while a tool-bound turn is active."""
        self._last_wire = None
        interval = self.cache_keepalive_s
        wire = getattr(self.provider, "_last_payload", None)
        refresh = getattr(self.provider, "keepalive", None)
        if (
            wire is None
            or refresh is None
            or self._keepalive_off
            or not isinstance(interval, (int, float))
            or not 0 < interval < 300
        ):
            return
        if not (resp.get("assistant") or {}).get("tool_calls"):
            return
        norm = normalize_usage(resp.get("usage") or {})
        tokens = norm["cached_tokens"] + norm["cache_write_tokens"]
        if tokens <= 0:
            return
        self._last_cache_tokens = tokens
        self._last_wire = copy.deepcopy(wire)
        self._cache_t0 = float(getattr(self.provider, "_last_send_started", 0.0)) or now()

    def _cache_keepalive_step(self, proc: subprocess.Popen[bytes], deadline: float, remaining: float) -> float:
        """Return how long bash may wait before the next cache refresh is due."""
        interval = self.cache_keepalive_s
        if (
            self._last_wire is None
            or self._keepalive_off
            or not isinstance(interval, (int, float))
            or not 0 < interval < 300
        ):
            return remaining
        read, write = self._cache_rates()
        if not 0 < read < write:
            return remaining
        stop_at = self.meta["cost_usd"] + self._last_cache_tokens * (write - read)
        cap = self.cache_keepalive_max if isinstance(self.cache_keepalive_max, int) else 200
        if self._keepalive_refreshes >= cap:
            return remaining
        due = max(0.0, self._cache_t0 + interval - now())
        if due >= remaining:
            return remaining
        after = self.meta["cost_usd"] + self._last_cache_tokens * read
        if after >= stop_at or (self.max_cost_usd and after > self.max_cost_usd):
            return remaining
        if now() - self._cache_t0 >= 300:
            self._last_wire = None
            return remaining
        if (self.cancel_check and self.cancel_check()) or proc.poll() is not None or now() >= deadline:
            return remaining
        if due > 0:
            return due
        self._refresh_cache(proc, deadline, self._last_wire)
        return remaining

    def _refresh_cache(self, proc: subprocess.Popen[bytes], deadline: float, wire: dict[str, Any]) -> None:
        usage: dict[str, Any] | None = None
        status: int | None = None

        def send() -> None:
            nonlocal usage, status
            try:
                usage = self.provider.keepalive(wire, timeout_s=max(1.0, min(30.0, deadline - now())))
            except ModelError as exc:
                status = exc.status
            except Exception:
                status = None

        self._cache_t0 = now()
        self._keepalive_refreshes += 1
        worker = threading.Thread(target=send, daemon=True)
        worker.start()
        while worker.is_alive():
            left = deadline - now()
            if left <= 0 or (self.cancel_check and self.cancel_check()) or proc.poll() is not None:
                self._last_wire = None
                return
            worker.join(min(left, 0.05))
        if usage is None:
            self._last_wire = None
            self._keepalive_off = status in (400, 404, 422)
            self.journal.record("cache_keepalive", self.meta["turn"], ok=False, status=status)
            return
        norm = normalize_usage(usage)
        hit = (
            norm["cached_tokens"] >= self._last_cache_tokens
            and not norm["cache_write_tokens"]
            and not norm["completion_tokens"]
        )
        if not hit:
            # Even a partial rewrite can cost more than many reads; don't pay for another one.
            self._last_wire = None
        cost = self._usage_cost(norm)
        self.meta["cache_keepalives"] = self.meta.get("cache_keepalives", 0) + 1
        self.meta["cache_keepalive_cost_usd"] = round(
            self.meta.get("cache_keepalive_cost_usd", 0.0) + cost, 6
        )
        self.journal.record(
            "cache_keepalive",
            self.meta["turn"],
            ok=True,
            hit=hit,
            input_tokens=norm["prompt_tokens"],
            cached_tokens=norm["cached_tokens"],
            cache_write_tokens=norm["cache_write_tokens"],
            output_tokens=norm["completion_tokens"],
            cost_usd=round(cost, 6) if self.pricing else None,
        )

    def _budget_stop(self) -> tuple[str, str] | None:
        if self.max_turns is not None and self.meta["turn"] >= self.max_turns:
            return "max_turns", f"max_turns={self.max_turns} reached"
        limit = self.max_cost_usd
        if limit is None:
            return None
        if not self.meta.get("cost_known", bool(self.pricing)):
            return (
                "max_cost",
                f"Cannot enforce max_cost_usd={limit}: past spending is unknown. "
                "Start a new session with known pricing and a remaining budget; "
                "setting prices now cannot recover past costs.",
            )
        if self.meta["cost_usd"] >= float(limit):
            return "max_cost", f"max_cost_usd={limit} reached"
        return None

    def tool_bash(self, command: str, timeout_s: Any = None) -> str:
        if timeout_s is None:
            timeout_s = self.default_timeout_s
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not 1 <= timeout_s <= 86400:
            return f"invalid timeout_s: {timeout_s!r}; expected a number between 1 and 86400"

        gate = self.tools_gate
        while gate is not None and not gate.wait(0.2):
            # No command may change files before its turn's baseline snapshot exists.
            if self.cancel_check and self.cancel_check():
                return "[interrupted]"
        if self.pre_bash_hook:
            refusal = self.pre_bash_hook(command)
            if refusal is not None:
                return f"[pre_bash refused] {refusal}"
        shell = find_bash()
        if not shell:
            return f"bash: {NO_BASH}; the command was not run"
        outputs_dir = self.session / "log" / "outputs"
        outputs_dir.mkdir(parents=True, exist_ok=True)
        self.meta["bash_calls"] += 1
        output_path = outputs_dir / f"{self.meta['bash_calls']}.txt"

        if self.observer:
            self.observer("tool_start", {"command": command})
        started = now()
        env = bash_env(filter_env(dict(os.environ), self.shell_env_policy))
        argv = bash_argv(shell, command, env)
        proc = popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=str(self.workdir) if self.workdir else None,
            env=env,
        )
        self._proc = proc
        killed = False
        interrupted = False
        self._keepalive_refreshes = 0
        deadline = now() + timeout_s
        raw = b""
        completed = False
        try:
            while True:
                remaining = deadline - now()
                if remaining <= 0:
                    kill_tree(proc)
                    killed = True
                    break
                if self.cancel_check and self.cancel_check():
                    kill_tree(proc)
                    interrupted = True
                    break
                step = self._cache_keepalive_step(proc, deadline, remaining)
                try:
                    raw, _ = proc.communicate(timeout=min(0.2, remaining, step))
                    completed = True
                    break
                except subprocess.TimeoutExpired:
                    continue
            if not completed:
                # Only a killed/interrupted command needs a final drain; calling
                # communicate() again after success would replay cached stdout.
                try:
                    raw, _ = proc.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    # A grandchild may still hold the stdout pipe after the tree was killed.
                    pass
        finally:
            self._proc = None
        elapsed = now() - started
        text = (raw or b"").decode("utf-8", errors="replace")
        output_path.write_text(f"$ {command}\n{text}", encoding="utf-8")
        if interrupted:
            suffix = "[interrupted]"
        elif killed:
            suffix = f"[killed after {timeout_s}s timeout]"
        else:
            suffix = f"[exit {proc.returncode}, {elapsed:.1f}s]"
        if self.post_bash_hook:
            try:
                code = proc.returncode if proc.returncode is not None else -1
                self.post_bash_hook(command, code, elapsed)
            except Exception:
                # Observational hooks never fail a turn.
                pass
        return truncate_output(text, self.output_max_chars) + suffix

    def kill_active_process(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            kill_tree(proc)

    def _dispatch(self, call: dict[str, Any]) -> str:
        name = call.get("name")
        if name != "bash":
            return f"unknown tool {name!r}; only bash is available"
        args = call.get("arguments") or {}
        if not isinstance(args, dict):
            return "invalid arguments: expected a JSON object"
        command = args.get("command")
        if not isinstance(command, str):
            return "invalid arguments: 'command' must be a string"
        self.meta["tool_calls"] += 1
        return self.tool_bash(command, args.get("timeout_s"))

    def _on_stream(self, kind: str, data: str) -> None:
        if not self.observer:
            return
        if kind == "text":
            self.observer("text", {"delta": data})
        elif kind == "thinking":
            self.observer("thinking", {"delta": data})
        elif kind == "retry":
            try:
                payload = json.loads(data)
            except (TypeError, ValueError):
                payload = {"reason": data}
            if not isinstance(payload, dict):
                payload = {"reason": str(data)}
            self.observer("retry", payload)

    def run_turn(self, reminder: Reminder | None = None) -> tuple[str, str]:
        empty_replies = 0
        while True:
            stop = self._budget_stop()
            if stop:
                return stop
            if self.cancel_check and self.cancel_check():
                self.save_transcript()
                self.save_meta()
                return "interrupted", ""
            self.load_transcript_if_edited()
            if self.drain_messages:
                for text in self.drain_messages() or []:
                    self.items.append({"role": "user", "content": text, "origin": "user"})
            self.save_transcript()
            self.meta["turn"] += 1
            self.compact_context()
            if self.snapshots:
                turn = self.meta["turn"]
                self._snapshot_commit = None

                def record(commit: str | None) -> None:
                    self._snapshot_commit = commit

                self.tools_gate = self.snapshots.checkpoint_async(
                    f"turn {turn}", record, after=self._last_snap, turn=turn
                )
                self._last_snap = self.tools_gate
            if reminder is not None:
                note = reminder.note()
                if note:
                    self.items.append({"role": "harness", "content": note})
                    self.journal.record("progress_reminder", self.meta["turn"], count=reminder.sent)
            sent_items = inline_images(self.session, list(self.items))
            system = self.system_prompt()
            checkpoint = compaction.usage_checkpoint(self)
            attempts = 1
            send_started = now()
            call_status = "error"
            call_usage: dict[str, Any] = {}
            call_error = ""
            caught_exc: ModelError | None = None

            def on_stream(kind: str, data: str) -> None:
                nonlocal attempts
                if kind == "retry":
                    attempts += 1
                self._on_stream(kind, data)

            send_kwargs: dict[str, Any] = {
                "listener": on_stream,
                "cancel_check": self.cancel_check,
            }
            if getattr(self.provider, "supports_request_trace", False):
                send_kwargs["on_request"] = lambda body: self.request_trace.record(self.meta["turn"], body)
            if getattr(self.provider, "supports_cache_key", False) and (
                getattr(self.provider, "settings", {}).get("prompt_cache_key", True)
            ):
                send_kwargs["cache_key"] = self.session.name
            try:
                resp = self.provider.send(system, sent_items, self.tools, **send_kwargs)
                call_usage = normalize_usage(resp.get("usage") or {})
                call_status = "ok"
            except StreamCancelled as exc:
                call_status, call_error, caught_exc = "cancelled", str(exc), exc
            except ModelError as exc:
                call_status, call_error, caught_exc = "error", str(exc), exc
            finally:
                self.trace.record(
                    {
                        "kind": "model_call",
                        "turn": self.meta["turn"],
                        "provider": type(self.provider).__name__,
                        "model": getattr(self.provider, "model", ""),
                        "status": call_status,
                        "attempts": attempts,
                        "latency_s": round(now() - send_started, 3),
                        "usage": call_usage,
                        "error": call_error,
                    }
                )
            if call_status == "cancelled":
                self.save_transcript()
                self.save_meta()
                return "interrupted", ""
            if caught_exc is not None:
                exc = caught_exc
                # An effort validation error cannot be repaired by rewriting the conversation.
                if exc.status == 400 and re.search(r"\beffort\b|\breasoning_effort\b", exc.body, re.I):
                    self.save_meta()
                    return "error", str(exc)
                if is_context_overflow(exc) and self._consecutive_rollbacks < 1 and self._compact_context():
                    self._consecutive_rollbacks += 1
                    continue
                if (
                    self.edited_pending
                    and self._consecutive_rollbacks < 1
                    and exc.rejects_transcript_edit()
                    and self._restore_last_good()
                ):
                    reason = f"HTTP {exc.status}" if exc.status in (400, 422) else "stream validation"
                    self.items.append(
                        {
                            "role": "harness",
                            "content": (
                                f"[harness] API 拒绝了编辑后的转录（{reason}），已恢复到上次被接受的版本。"
                                f"错误：{exc.body[:1000]}"
                            ),
                        }
                    )
                    self.journal.record("transcript_revert", self.meta["turn"], error=exc.body[:1000])
                    self.save_transcript()
                    self.save_meta()
                    continue
                if exc.status == 400 and UNPAIRED.search(exc.body) and self._repair_in_place("api_rejection"):
                    continue
                if (
                    exc.status in {400, 422}
                    and re.search(r"\b(?:images?|vision|multimodal)\b", exc.body, re.I)
                    and self._strip_images_in_place("api_rejection")
                ):
                    self.items.append(
                        {
                            "role": "harness",
                            "content": (
                                f"[harness] API 拒绝了图片附件（HTTP {exc.status}），已从转录中移除；"
                                "请先用 bash 检查此类文件再查看。错误：" + exc.body[:1000]
                            ),
                        }
                    )
                    self.journal.record("image_strip", self.meta["turn"], error=exc.body[:1000])
                    self.save_transcript()
                    self.save_meta()
                    continue
                if (
                    exc.status == 400
                    and re.search(r"reasoning|encrypted|thinking|signature|thought", exc.body, re.I)
                    and self._strip_reasoning_in_place("api_rejection")
                ):
                    # Encrypted reasoning only verifies for the model that produced it, e.g. after /model.
                    self.items.append(
                        {
                            "role": "harness",
                            "content": "[harness] API 拒绝了先前的推理内容（HTTP 400），已从转录中移除。错误："
                            + exc.body[:1000],
                        }
                    )
                    self.journal.record("reasoning_strip", self.meta["turn"], error=exc.body[:1000])
                    self.save_transcript()
                    self.save_meta()
                    continue
                self.save_meta()
                return "error", str(exc)
            self._consecutive_rollbacks = 0
            self.meta["model_calls"] += 1
            self._account(resp.get("usage") or {})
            self.meta["compaction_usage"] = {**checkpoint, "tokens": call_usage.get("prompt_tokens", 0)}
            # Only a history accepted by the API becomes the new recovery point.
            self.save_last_good(list(self.items))
            self.edited_pending = False
            self._arm_keepalive(resp)

            transformations = resp.get("input_transformations")
            prune = None
            if transformations:
                self.journal.record("input_transformations", self.meta["turn"], entries=transformations)
                if isinstance(transformations, list):
                    prune = getattr(self.provider, "prune_transformations", None)

            assistant = resp["assistant"]
            calls = assistant.get("tool_calls") or []
            reply = str(assistant.get("content") or "")
            if not calls and not reply.strip():
                # A completed request can still have no answer: retry without appending an empty assistant turn
                # or extra harness notes. The call trace and usage keep every attempt.
                empty_replies += 1
                if prune is not None:
                    prune(self.items, transformations)
                self.save_transcript()
                self.save_meta()
                if empty_replies >= 3:
                    return "error", "模型连续 3 次返回空回复，未收到最终答案"
                if self.observer:
                    self.observer("retry", {"reason": "模型返回空回复", "attempt": empty_replies})
                if not (self.cancel_check and self.cancel_check()):
                    time.sleep(EMPTY_REPLY_DELAY_S)
                continue
            empty_replies = 0
            response_start = len(self.items)
            self.items.append(assistant)
            if reminder is not None:
                reminder.observe(reply)
            bash_before = self.meta["bash_calls"]
            for call in calls:
                result = self._dispatch(call)
                self.items.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": result})

            # Keep edits the model made via bash during this turn before writing the meter.
            self.load_transcript_if_edited()
            if prune is not None:
                new_ids = {
                    it["id"] for it in self.items[response_start:]
                    if isinstance(it, dict) and it.get("type") == "reasoning" and isinstance(it.get("id"), str)
                }
                prune(self.items, transformations, new_ids)
            line = self.status_line()
            self.items.append({"role": "harness", "content": line})
            if self.observer:
                self.observer("turn", {
                    "turn": self.meta["turn"],
                    "status_line": line,
                    "continues": bool(calls),
                })
            self.save_transcript()
            self.save_meta()
            if self.snapshots:
                if self._last_snap is not None:
                    self._last_snap.wait(timeout=10)
                self.tools_gate = None
                if self.meta["bash_calls"] > bash_before:
                    self.snapshots.finish(self._snapshot_commit, turn=self.meta["turn"])
                elif self._snapshot_commit:
                    self.snapshots.finish(
                        self._snapshot_commit, end=self._snapshot_commit, turn=self.meta["turn"]
                    )
                if self.observer:
                    self.observer("snapshot", {"turn": self.meta["turn"]})
            if not calls:
                if self.max_cost_usd is not None:
                    stop = self._budget_stop()
                    if stop and stop[0] == "max_cost":
                        return stop
                return "done", str(assistant.get("content") or "")

    def run(self, task: str | None = None, *, interactive: bool | None = None) -> tuple[str, str]:
        with self.lock:
            if interactive is not None and interactive != self.interactive:
                # A session can move between an interactive interface and a headless script.
                self.interactive = interactive
                self.tools = tool_specs(interactive=interactive)
            if not self._started:
                self.start(task or "")
            elif task:
                self.load_transcript_if_edited()
                self.items.append({"role": "user", "content": task, "origin": "user"})
                self.save_transcript()
            reminder = Reminder() if self.progress_updates else None
            status, reply = self.run_turn(reminder)
            self.meta["elapsed_s"] = round(now() - self._started_at, 3)
            self.save_meta()
            (self.session / "log").mkdir(parents=True, exist_ok=True)
            (self.session / "log" / "result.md").write_text(reply, encoding="utf-8")
            return status, reply

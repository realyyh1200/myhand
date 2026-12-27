"""Minimal agent loop: one bash tool, an editable transcript, and a per-turn meter."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

try:
    from .providers import ModelError, Provider, StreamCancelled
except ImportError:
    # Task containers copy runtime/*.py flat, with no parent package.
    from providers import ModelError, Provider, StreamCancelled

DEFAULT_TIMEOUT_S = 120
DEFAULT_OUTPUT_MAX_CHARS = 40000
PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompt.md"


def now() -> float:
    return time.monotonic()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def find_bash() -> str:
    found = shutil.which("bash")
    if found:
        return found
    # Git for Windows installs bash outside PATH in some environments.
    for candidate in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
        if os.path.isfile(candidate):
            return candidate
    raise RuntimeError("bash not found; install Git for Windows or add bash to PATH")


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


def tool_specs() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "bash",
                "description": (
                    "Run a command with bash -lc. Returns merged stdout/stderr and the exit code. "
                    "Choose timeout_s yourself; on timeout the whole process group is killed. "
                    "For long-running commands, start them detached and read the log later."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "timeout_s": {"type": "integer", "minimum": 1, "maximum": 86400},
                    },
                    "required": ["command"],
                },
            },
        }
    ]


def truncate_output(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    omitted = len(text) - head - tail
    return text[:head] + f"\n... [{omitted} chars omitted] ...\n" + text[-tail:]


def estimate_tokens(items: list[dict[str, Any]]) -> int:
    return sum(len(json.dumps(item, ensure_ascii=False)) for item in items) // 4


def repair_tool_pairs(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Drop orphan tool_calls and tool_results so every call has exactly one result."""
    call_ids = {
        call.get("id")
        for item in items
        if item.get("role") == "assistant"
        for call in item.get("tool_calls") or []
        if call.get("id")
    }
    kept_results = [
        item for item in items
        if not (item.get("role") == "tool" and item.get("tool_call_id") not in call_ids)
    ]
    result_ids = {item.get("tool_call_id") for item in kept_results if item.get("role") == "tool"}
    repaired: list[dict[str, Any]] = []
    removed = len(items) - len(kept_results)
    for item in kept_results:
        if item.get("role") != "assistant" or not item.get("tool_calls"):
            repaired.append(item)
            continue
        calls = [call for call in item["tool_calls"] if call.get("id") in result_ids]
        removed += len(item["tool_calls"]) - len(calls)
        if calls:
            copied = dict(item)
            copied["tool_calls"] = calls
            repaired.append(copied)
        elif item.get("content"):
            copied = dict(item)
            copied.pop("tool_calls", None)
            repaired.append(copied)
    return repaired, removed


OVERFLOW_MARKERS = (
    "context length exceeded",
    "maximum context length",
    "context_length_exceeded",
    "prompt is too long",
    "too many tokens",
    "input length",
    "reduce the length",
)


def is_context_overflow(exc: ModelError) -> bool:
    if exc.status != 400:
        return False
    body = exc.body.lower()
    return any(marker in body for marker in OVERFLOW_MARKERS)


class Agent:
    """Owns the transcript and drives one model call -> tool execution cycle at a time."""

    def __init__(
        self,
        session: str | Path,
        provider: Provider,
        *,
        max_turns: int | None = 20,
        max_cost_usd: float | None = None,
        default_timeout_s: int = DEFAULT_TIMEOUT_S,
        output_max_chars: int = DEFAULT_OUTPUT_MAX_CHARS,
        pricing: dict[str, float] | None = None,
        prompt_path: str | Path | None = None,
        observer: Callable[[str, dict[str, Any]], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        drain_messages: Callable[[], list[str]] | None = None,
    ) -> None:
        self.session = Path(session)
        self.transcript_path = self.session / "transcript.json"
        self.last_good_path = self.session / "transcript.last_good.json"
        self.meta_path = self.session / ".state" / "meta.json"
        self.provider = provider
        self.max_turns = max_turns
        self.max_cost_usd = max_cost_usd
        self.default_timeout_s = default_timeout_s
        self.output_max_chars = output_max_chars
        # Per-million-token rates: input, cached, output.
        self.pricing = pricing
        self.prompt_template = Path(prompt_path or PROMPT_PATH).read_text(encoding="utf-8")
        self.tools = tool_specs()
        # Human-facing events only; the observer never feeds anything back into the transcript.
        self.observer = observer
        self.cancel_check = cancel_check
        self.drain_messages = drain_messages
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
            "transcript_edits": 0,
            "rollbacks": 0,
            "tool_pair_repairs": 0,
            "crashes": 0,
            "compactions": 0,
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
            self.items = [{"role": "user", "content": task}]
            self.save_transcript()
            self.save_meta()
        if resumed and task:
            self.items.append({"role": "user", "content": task})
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
        repaired, removed = repair_tool_pairs(self.items)
        if not removed:
            return 0
        self.items = repaired
        self.save_transcript()
        self.meta["tool_pair_repairs"] = self.meta.get("tool_pair_repairs", 0) + removed
        self.save_meta()
        if self.observer:
            self.observer("repair", {"reason": reason, "removed": removed})
        return removed

    def _compact_context(self) -> bool:
        """Fallback summary when the API rejects an oversized transcript; never runs by default."""
        if len(self.items) < 4:
            return False
        head, tail = self.items[:-2], self.items[-2:]
        summary_prompt = (
            "把下面的对话压成一段简短摘要，保留任务目标、已完成的关键操作、"
            "当前结论与尚未完成的部分。只输出摘要正文。"
        )
        try:
            resp = self.provider.send(
                summary_prompt,
                [{"role": "user", "content": json.dumps(head, ensure_ascii=False)}],
                [],
                listener=None,
            )
        except ModelError:
            return False
        summary = (resp.get("assistant") or {}).get("content")
        if not isinstance(summary, str) or not summary.strip():
            return False
        previous = list(self.items)
        saved_tokens = estimate_tokens(previous) - estimate_tokens(head)
        self.items = [{"role": "user", "content": f"[compaction] 前面对话摘要：\n{summary.strip()}"}, *tail]
        self.save_transcript()
        self.meta["compactions"] = self.meta.get("compactions", 0) + 1
        self.save_meta()
        if self.observer:
            self.observer("compaction", {"removed": len(previous) - len(self.items), "saved_tokens": saved_tokens})
        return True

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
        self.meta["transcript_edits"] += 1
        return True

    def system_prompt(self) -> str:
        return self.prompt_template.replace("{transcript_path}", str(self.transcript_path))

    def status_line(self) -> str:
        parts = [
            f"[harness] turn {self.meta['turn']}",
            f"context ~{estimate_tokens(self.items):,} tokens",
            f"total in {self.meta['input_tokens']:,} (cached {self.meta['cached_tokens']:,}) "
            f"out {self.meta['output_tokens']:,}",
        ]
        if self.pricing and self.meta["cost_usd"] > 0:
            parts.append(f"${self.meta['cost_usd']:.2f}")
        parts.append(f"{now() - self._started_at:.1f}s elapsed")
        return " | ".join(parts)

    def _account(self, usage: dict[str, Any]) -> None:
        cached = usage.get("cached_tokens")
        if cached is None:
            details = usage.get("prompt_tokens_details") or {}
            cached = details.get("cached_tokens", 0) if isinstance(details, dict) else 0
        inp = int(usage.get("prompt_tokens") or 0)
        out = int(usage.get("completion_tokens") or 0)
        cached = int(cached or 0)
        self.meta["input_tokens"] += inp
        self.meta["output_tokens"] += out
        self.meta["cached_tokens"] += cached
        if self.pricing:
            million = 1_000_000.0
            self.meta["cost_usd"] += (
                max(inp - cached, 0) * self.pricing.get("input", 0.0)
                + cached * self.pricing.get("cached", 0.0)
                + out * self.pricing.get("output", 0.0)
            ) / million

    def _budget_stop(self) -> str | None:
        if self.max_turns is not None and self.meta["turn"] >= self.max_turns:
            return "max_turns"
        if self.max_cost_usd is not None and self.meta["cost_usd"] >= self.max_cost_usd:
            return "max_cost"
        return None

    def tool_bash(self, command: str, timeout_s: Any = None) -> str:
        if timeout_s is None:
            timeout_s = self.default_timeout_s
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not 1 <= timeout_s <= 86400:
            return f"invalid timeout_s: {timeout_s!r}; expected a number between 1 and 86400"

        shell = find_bash()
        outputs_dir = self.session / "log" / "outputs"
        outputs_dir.mkdir(parents=True, exist_ok=True)
        self.meta["bash_calls"] += 1
        output_path = outputs_dir / f"{self.meta['bash_calls']}.txt"

        if self.observer:
            self.observer("tool_start", {"command": command})
        started = now()
        proc = subprocess.Popen(
            [shell, "-lc", command],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self._proc = proc
        killed = False
        interrupted = False
        deadline = now() + timeout_s
        raw = b""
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
                try:
                    raw, _ = proc.communicate(timeout=min(0.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
            try:
                tail, _ = proc.communicate(timeout=2)
                raw = (raw or b"") + (tail or b"")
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
        if self.observer and kind == "text":
            self.observer("text", {"delta": data})

    def run_turn(self) -> tuple[str, str]:
        while True:
            stop = self._budget_stop()
            if stop:
                return stop, ""
            if self.cancel_check and self.cancel_check():
                self.save_transcript()
                self.save_meta()
                return "interrupted", ""
            self.load_transcript_if_edited()
            if self.drain_messages:
                for text in self.drain_messages() or []:
                    self.items.append({"role": "user", "content": text})
            self.save_transcript()
            self.meta["turn"] += 1
            sent_items = list(self.items)
            try:
                resp = self.provider.send(
                    self.system_prompt(),
                    sent_items,
                    self.tools,
                    listener=self._on_stream,
                    cancel_check=self.cancel_check,
                )
            except StreamCancelled:
                self.save_transcript()
                self.save_meta()
                return "interrupted", ""
            except ModelError as exc:
                if (
                    exc.status in {400, 422}
                    and self._consecutive_rollbacks < 1
                    and self._repair_in_place("api_rejection")
                ):
                    self._consecutive_rollbacks += 1
                    continue
                if is_context_overflow(exc) and self._consecutive_rollbacks < 1 and self._compact_context():
                    self._consecutive_rollbacks += 1
                    continue
                if self.edited_pending and self._consecutive_rollbacks < 1 and self._restore_last_good():
                    self._consecutive_rollbacks += 1
                    continue
                self.save_meta()
                return "error", str(exc)
            self._consecutive_rollbacks = 0
            self.meta["model_calls"] += 1
            self._account(resp.get("usage") or {})
            # Only a history accepted by the API becomes the new recovery point.
            self.save_last_good(sent_items)
            self.edited_pending = False

            assistant = resp["assistant"]
            self.items.append(assistant)
            calls = assistant.get("tool_calls") or []
            for call in calls:
                result = self._dispatch(call)
                self.items.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": result})

            # Keep edits the model made via bash during this turn before writing the meter.
            self.load_transcript_if_edited()
            line = self.status_line()
            self.items.append({"role": "harness", "content": line})
            if self.observer:
                self.observer("turn", {"turn": self.meta["turn"], "status_line": line})
            self.save_transcript()
            self.save_meta()
            if not calls:
                return "done", str(assistant.get("content") or "")

    def run(self, task: str | None = None) -> tuple[str, str]:
        if not self._started:
            self.start(task or "")
        elif task:
            self.load_transcript_if_edited()
            self.items.append({"role": "user", "content": task})
            self.save_transcript()
        status, reply = self.run_turn()
        self.meta["elapsed_s"] = round(now() - self._started_at, 3)
        self.save_meta()
        (self.session / "log").mkdir(parents=True, exist_ok=True)
        (self.session / "log" / "result.md").write_text(reply, encoding="utf-8")
        return status, reply

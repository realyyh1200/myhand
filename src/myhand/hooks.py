"""Human-side lifecycle hooks, configured only in ~/.myhand/config.json (never in a repository).

    {"hooks": {
        "pre_bash":  [{"command": "python check.py", "timeout_s": 10}],
        "post_bash": ["python log.py"]
    }}

Each hook receives a JSON event on stdin. A non-zero exit from `pre_bash` blocks the
command and returns its stderr (or stdout) to the model as the refusal reason;
`post_bash` is observational and never fails a turn.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .runtime.agent import NO_BASH, find_bash
from .runtime.osutil import bash_argv, bash_env
from .settings import load_settings

DEFAULT_TIMEOUT_S = 15.0
MAX_TIMEOUT_S = 120.0
MAX_REASON_CHARS = 1000


def _clamp_timeout(raw: Any) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S
    return max(1.0, min(value, MAX_TIMEOUT_S))


def configured(event: str) -> list[dict[str, Any]]:
    """Hook specs for *event* from the person's settings: [{"command": str, "timeout_s": float}, ...]."""
    raw = load_settings().get("hooks")
    if not isinstance(raw, dict):
        return []
    entries = raw.get(event)
    if isinstance(entries, (str, dict)):
        entries = [entries]
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in entries:
        if isinstance(item, str) and item.strip():
            out.append({"command": item.strip(), "timeout_s": DEFAULT_TIMEOUT_S})
        elif isinstance(item, dict) and isinstance(item.get("command"), str) and item["command"].strip():
            out.append({"command": item["command"].strip(), "timeout_s": _clamp_timeout(item.get("timeout_s"))})
    return out


def _read_stream(stream: Any, *, strip: bool = True) -> str:
    try:
        stream.seek(0)
        text = stream.read(64 * 1024).decode("utf-8", "replace")
        return text.strip() if strip else text
    except OSError:
        return ""


def _run_shell_json(command: str, payload: dict[str, Any], timeout_s: float, cwd: Path | None) -> tuple[int, str, str]:
    """Run *command* with the event as JSON on stdin, using temp files so background children never stall EOF."""
    if os.name == "nt":
        shell = find_bash()
        if not shell:
            raise OSError(f"git bash is required to run hooks on Windows: {NO_BASH}")
        env = bash_env(dict(os.environ))
        argv: str | list[str] = bash_argv(shell, command, env)
    else:
        env = dict(os.environ)
        argv = command
    body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        stdin.write(body)
        stdin.seek(0)
        done = subprocess.run(
            argv,
            shell=os.name != "nt",
            env=env,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            cwd=str(cwd) if cwd and cwd.is_dir() else None,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=timeout_s,
        )
        return done.returncode, _read_stream(stdout, strip=False), _read_stream(stderr, strip=True)


def run_event(
    event: str,
    payload: dict[str, Any],
    cwd: Path | None = None,
    *,
    blocking: bool = False,
) -> str | None:
    """Run configured hooks; when blocking, the first non-zero exit returns the refusal reason."""
    specs = configured(event)
    if not specs:
        return None
    full_payload = {"event": event, **payload}
    for spec in specs:
        try:
            code, out, err = _run_shell_json(spec["command"], full_payload, spec["timeout_s"], cwd)
            reason = (err or out.strip())[:MAX_REASON_CHARS] if blocking and code != 0 else ""
        except subprocess.TimeoutExpired:
            if blocking:
                return f"hook timed out after {spec['timeout_s']:g}s"
            continue
        except OSError as exc:
            if blocking:
                return f"hook could not run ({exc})"
            continue
        if blocking and code != 0:
            return reason or f"hook exited with status {code}"
    return None


def attach(agent: Any, cwd: Path) -> None:
    """Wire user hooks onto *agent* without making runtime/ depend on hooks.py."""
    agent.pre_bash_hook = lambda command: run_event(
        "pre_bash", {"cwd": str(cwd), "command": command}, cwd=cwd, blocking=True
    )
    agent.post_bash_hook = lambda command, code, duration_s: run_event(
        "post_bash",
        {"cwd": str(cwd), "command": command, "exit_code": code, "duration_s": round(duration_s, 3)},
        cwd=cwd,
        blocking=False,
    )

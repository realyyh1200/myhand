"""Interactive PTY/ConPTY terminals for the Web workbench (never feed the agent)."""

from __future__ import annotations

import os
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .runtime.shellenv import filter_env

MAX_CHARS = 1_000_000
MAX_WRITE = 65536


def windows_shell() -> list[str]:
    shell = os.environ.get("SHELL", "")
    if shell and Path(shell).is_file():
        return [shell, "--login", "-i"]
    for name in ("pwsh", "powershell"):
        found = shutil.which(name)
        if found:
            return [found, "-NoLogo"]
    return [os.environ.get("COMSPEC") or "cmd.exe"]


class Terminal:
    """One shell process behind a pseudo terminal, with incremental UTF-8 output."""

    def __init__(self, cwd: Path, owner: str, *, name: str = "", rows: int = 30, cols: int = 100,
                 shell_env_policy: dict[str, Any] | None = None) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.cwd = str(cwd)
        self.owner = owner
        self.name = name or owner
        self.started = time.time()
        self.output = ""
        self.offset = 0
        self.exit_code: int | None = None
        self._lock = threading.Lock()
        self._proc: Any = None
        self._fd: int | None = None
        self._pty: Any = None
        env = filter_env(dict(os.environ), shell_env_policy)
        env.update({"TERM": "xterm-256color", "COLORTERM": "truecolor", "CHERE_INVOKING": "1"})
        if os.name == "nt":
            from . import winpty

            self.console = True
            self._pty = winpty.ConPty(windows_shell(), self.cwd, env, rows, cols)
        else:
            self.console = False
            master, slave = os.openpty()
            import fcntl
            import struct
            import termios

            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            self._fd = master
            helper = Path(__file__).resolve().with_name("terminal_child.py")
            argv = [sys.executable, str(helper), os.environ.get("SHELL") or "/bin/sh"]
            self._proc = subprocess.Popen(
                argv, cwd=self.cwd, env=env,
                stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
            )
            os.close(slave)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        decoder = "utf-8"
        pending = b""
        while True:
            try:
                if self.console:
                    chunk = self._pty.read(16384)
                else:
                    assert self._fd is not None
                    ready, _, _ = select.select([self._fd], [], [], 0.2)
                    if not ready:
                        if self._proc.poll() is not None:
                            break
                        continue
                    chunk = os.read(self._fd, 16384)
            except OSError:
                break
            if not chunk:
                break
            pending += chunk
            try:
                text = pending.decode(decoder)
                pending = b""
            except UnicodeDecodeError:
                continue
            with self._lock:
                self.output += text
                if len(self.output) > MAX_CHARS:
                    cut = len(self.output) - MAX_CHARS
                    self.output = self.output[cut:]
                    self.offset += cut
        if self.console:
            self.exit_code = self._pty.wait(2.0)
        elif self._proc is not None:
            try:
                self.exit_code = self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self.exit_code = None
        self.close()

    def read(self, after: int = 0) -> dict[str, Any]:
        with self._lock:
            reset = after < self.offset
            start = max(after - self.offset, 0)
            return {
                "id": self.id,
                "cwd": self.cwd,
                "owner": self.owner,
                "started": self.started,
                "name": self.name,
                "output": self.output[start:],
                "reset": reset,
                "cursor": self.offset + len(self.output),
                "exit": self.exit_code,
            }

    def write(self, text: str) -> None:
        raw = text.encode("utf-8")[:MAX_WRITE]
        if self.console:
            self._pty.write(raw)
        elif self._fd is not None:
            os.write(self._fd, raw)

    def resize(self, rows: int, cols: int) -> None:
        rows, cols = max(2, min(200, rows)), max(10, min(500, cols))
        if self.console:
            self._pty.resize(rows, cols)
        elif self._fd is not None:
            import fcntl
            import struct
            import termios

            fcntl.ioctl(self._fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            if self._proc is not None and self._proc.poll() is None:
                try:
                    os.killpg(os.getpgid(self._proc.pid), signal.SIGWINCH)
                except OSError:
                    pass

    def close(self) -> None:
        if self.console:
            if self._pty:
                self._pty.close()
                self._pty = None
        elif self._proc is not None:
            if self._proc.poll() is None:
                try:
                    os.killpg(os.getpgid(self._proc.pid), signal.SIGHUP)
                except OSError:
                    pass
                try:
                    self._proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(os.getpgid(self._proc.pid), signal.SIGKILL)
                    except OSError:
                        pass
            self._proc = None
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

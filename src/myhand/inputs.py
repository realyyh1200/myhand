"""Text REPL input helpers: `@` file index/completion and `!`/`!!` local shell runs."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from .runtime.agent import find_bash, kill_tree
from .runtime.osutil import bash_argv, bash_env, popen
from .runtime.shellenv import filter_env

SKIP_DIRS = {
    ".git", ".hg", ".svn", ".myhand", ".freehand", "node_modules", ".venv", "venv",
    "__pycache__", ".pytest_cache", ".mypy_cache", "dist", "build", ".idea", ".vscode",
}
GENERATED = {".pyc", ".pyo", ".so", ".dll", ".exe", ".png", ".jpg", ".jpeg", ".gif", ".zip", ".gz"}
MAX_FILES = 20000
REFRESH_S = 15.0


def file_search_roots(cwd: Path, additional: list[Path] | None = None) -> list[Path]:
    roots: list[Path] = []
    for item in [cwd, *(additional or [])]:
        try:
            resolved = item.resolve()
        except OSError:
            continue
        if resolved.is_dir() and resolved not in roots:
            roots.append(resolved)
    return roots


class FileIndex:
    """Relative file paths under the REPL's roots, for `@` path insertion (never content)."""

    def __init__(self, roots: list[Path], refresh_s: float = REFRESH_S) -> None:
        self.roots = list(roots)
        self.refresh_s = refresh_s
        self.files: list[str] = []
        self._last = 0.0

    def scan(self, force: bool = False) -> list[str]:
        now = time.monotonic()
        if not force and self.files and now - self._last < self.refresh_s:
            return self.files
        found: dict[str, None] = {}
        for root in self.roots:
            self._scan_root(root, found)
            if len(found) >= MAX_FILES:
                break
        self.files = sorted(found)
        self._last = now
        return self.files

    def _scan_root(self, root: Path, found: dict[str, None]) -> None:
        try:
            listed = subprocess.run(
                ["git", "ls-files", "-z", "-co", "--exclude-standard"],
                cwd=str(root),
                capture_output=True,
                timeout=3,
                check=False,
            )
            if listed.returncode == 0 and listed.stdout:
                for raw in listed.stdout.split(b"\0"):
                    name = raw.decode("utf-8", "replace").strip()
                    if name and len(found) < MAX_FILES:
                        found[name] = None
                return
        except (OSError, subprocess.SubprocessError):
            pass
        for base, dirs, names in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
            for name in sorted(names):
                if name in SKIP_DIRS or Path(name).suffix.lower() in GENERATED:
                    continue
                path = Path(base) / name
                try:
                    rel = path.relative_to(root).as_posix()
                except ValueError:
                    continue
                found[rel] = None
                if len(found) >= MAX_FILES:
                    return

    @staticmethod
    def _rank(rel: str, needle: str) -> int | None:
        low, name = rel.lower(), rel.rsplit("/", 1)[-1].lower()
        if low.startswith(needle):
            return (0, len(rel), rel)
        if name.startswith(needle):
            return (1, len(name), rel)
        if needle in name:
            return (2, len(name), rel)
        if needle in low:
            return (3, len(rel), rel)
        it = iter(low)
        if all(ch in it for ch in needle):
            return (4, len(rel), rel)
        return None

    def matches(self, prefix: str, limit: int = 30) -> list[str]:
        needle = prefix.strip().lower()
        if not needle:
            return self.scan()[:limit]
        ranked: list[tuple[int, int, str]] = []
        for rel in self.scan():
            score = self._rank(rel, needle)
            if score is not None:
                ranked.append(score)
        ranked.sort()
        return [item[2] for item in ranked[:limit]]


def install_completer(
    index: FileIndex,
    commands: Callable[[], list[str]] | None = None,
) -> bool:
    """Wire stdlib readline Tab completion for `@path` and `/command`; return whether installed."""
    if not sys.stdin.isatty() or os.name == "nt":
        return False
    try:
        import readline
    except ImportError:
        return False

    def complete(text: str, state: int) -> str | None:
        if text.startswith("@"):
            options = [f"@{p}" + ("" if p.endswith("/") else " ") for p in index.matches(text[1:])]
        elif text.startswith("/") and commands is not None:
            needle = text.lower()
            options = [f"/{c}" for c in commands() if c.startswith(needle)]
        else:
            options = []
        return options[state] if state < len(options) else None

    readline.set_completer(complete)
    readline.set_completer_delims(" \t\n")
    try:
        readline.parse_and_bind("tab: complete")
    except Exception:
        pass
    return True


def run_shell(
    command: str,
    *,
    cwd: Path | None = None,
    timeout_s: float = 120.0,
    max_chars: int = 40000,
    shell_env_policy: dict[str, Any] | None = None,
    on_start: Callable[[subprocess.Popen[bytes]], None] | None = None,
) -> tuple[int, str]:
    """Run a REPL `!`/`!!` command in bash; return (exit_code, merged_output)."""
    try:
        shell = find_bash()
    except RuntimeError as exc:
        return 127, str(exc)
    env = bash_env(filter_env(dict(os.environ), shell_env_policy))
    argv = bash_argv(shell, command, env)
    proc = popen(
        argv,
        cwd=str(cwd) if cwd else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
    )
    if on_start:
        on_start(proc)
    try:
        raw, _ = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        raw, _ = proc.communicate()
        return 124, raw.decode("utf-8", "replace")[:max_chars] + "\n[timed out]"
    text = raw.decode("utf-8", "replace")
    if len(text) > max_chars:
        text = text[:max_chars] + "\n[output truncated]"
    return proc.returncode, text

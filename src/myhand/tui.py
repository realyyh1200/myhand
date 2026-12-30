"""Stdlib-only interactive terminal UI: scroll log, meter footer, menus and key bindings."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from . import meter, repl, style

SHORTCUTS: tuple[tuple[str, str], ...] = (
    ("/", "斜杠命令"), ("@", "补全文件路径"), ("!", "本地 shell 命令"),
    ("enter", "发送"), ("alt+enter", "换行"), ("↑↓", "历史 / 菜单"),
    ("ctrl+r", "搜索历史"), ("ctrl+g", "在 $EDITOR 编辑"), ("alt+p", "切换模型"),
    ("esc", "停止模型"), ("esc esc", "回退 / 清空"), ("ctrl+o", "展开命令输出"),
    ("ctrl+v", "粘贴图片路径"), ("pgup/pgdn", "滚动"), ("ctrl+f", "搜索"),
    ("alt+↑↓", "跳转用户消息"), ("ctrl+l", "重绘"), ("ctrl+d", "退出"),
    ("?", "快捷键帮助"),
)
SPIN = "◜◠◝◞◡◟"
MENU_ROWS = 8
RESET = style.RESET


class ScreenLog:
    """Scrollable ANSI line buffer with search and user-message marks."""

    def __init__(self, max_lines: int = 5000) -> None:
        self.lines: list[str] = []
        self.max_lines = max_lines
        self.offset = 0
        self.marks: list[int] = []
        self.query = ""
        self._matches: list[int] = []

    def write(self, text: str) -> None:
        for line in text.splitlines():
            self.lines.append(line)
            if re.match(r"^\s*myhand>\s|^\s*〕\s", line):
                self.marks.append(len(self.lines) - 1)
        if len(self.lines) > self.max_lines:
            cut = len(self.lines) - self.max_lines
            self.lines = self.lines[cut:]
            self.marks = [m - cut for m in self.marks if m >= cut]
            self.offset = max(0, self.offset - cut)

    def view(self, height: int) -> list[str]:
        if not self.lines or height <= 0:
            return []
        top = min(self.offset, max(0, len(self.lines) - height))
        shown = self.lines[top:top + height]
        if not self.query:
            return shown
        plain = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
        return [f"\x1b[43m\x1b[30m{line}{RESET}" if self.query.lower() in plain.sub("", line).lower()
                else line for line in shown]

    def bottom(self) -> None:
        self.offset = 0

    def scroll(self, delta: int, height: int) -> None:
        limit = max(0, len(self.lines) - height)
        self.offset = max(0, min(limit, self.offset + delta))

    def to_mark(self, direction: int, height: int) -> None:
        if not self.marks:
            return
        current = len(self.lines) - self.offset - height
        if direction < 0:
            target = next((m for m in reversed(self.marks) if m < current - 1), self.marks[0])
        else:
            target = next((m for m in self.marks if m > current), self.marks[-1])
        self.offset = max(0, min(max(0, len(self.lines) - height), len(self.lines) - target - 1))

    def search(self, query: str) -> int:
        self.query = query
        plain = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
        self._matches = [i for i, line in enumerate(self.lines)
                         if query and query.lower() in plain.sub("", line).lower()]
        if self._matches:
            self.offset = max(0, len(self.lines) - self._matches[-1] - 1)
        return len(self._matches)

    def end_search(self) -> None:
        self.query = ""
        self._matches = []


class _RawMode:
    """Context manager for raw keyboard input."""

    def __enter__(self) -> "_RawMode":
        if not sys.stdin.isatty():
            return self
        if os.name == "nt":
            import msvcrt
            self._msvcrt = msvcrt
        else:
            import termios
            import tty
            self._saved = termios.tcgetattr(sys.stdin.fileno())
            tty.setraw(sys.stdin.fileno())
        return self

    def read_key(self, timeout: float = 0.05) -> str:
        if os.name == "nt":
            if not self._msvcrt.kbhit():
                return ""
            ch = self._msvcrt.getwch()
            if ch in ("\x00", "\x1b") and self._msvcrt.kbhit():
                return ch + self._msvcrt.getwch()
            return ch
        import select
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
        if not ready:
            return ""
        data = os.read(sys.stdin.fileno(), 32).decode("utf-8", "replace")
        if data == "\x1b" and select.select([sys.stdin], [], [], 0.02)[0]:
            data += os.read(sys.stdin.fileno(), 32).decode("utf-8", "replace")
        return data

    def __exit__(self, *exc: Any) -> None:
        if os.name != "nt" and sys.stdin.isatty() and hasattr(self, "_saved"):
            import termios
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._saved)


def suggest(
    text: str,
    commands: list[str],
    files: list[str],
) -> list[tuple[str, str]]:
    """MenuItem (insertion, description) for `/` and `@` prefixes."""
    if text.startswith("@"):
        needle = text[1:].lower()
        return [(f"@{p}" + ("" if p.endswith("/") else " "), p)
                for p in files if needle in p.lower()][:MENU_ROWS]
    if text.startswith("/") and " " not in text:
        needle = text.lower()
        return [(f"/{c}", "命令") for c in commands if c.startswith(needle)][:MENU_ROWS]
    return []


def _theme_color(name: str, theme: str, *, bold: bool = False) -> str:
    return style.ansi(name, theme, bold=bold)


def render_frame(
    log: ScreenLog,
    *,
    width: int,
    height: int,
    theme: str,
    buffer: str,
    activity: str = "",
    menu: list[tuple[str, str]] | None = None,
    menu_index: int = 0,
    help_on: bool = False,
    hint: str = "",
    slam: meter.Slam | None = None,
) -> str:
    """Build one full ANSI frame: log, activity, slam stage, input, menu/help and meter footer."""
    accent = _theme_color("accent", theme, bold=True)
    dim = _theme_color("dim", theme)
    shell = _theme_color("shell", theme)
    rule = _theme_color("rule", theme)
    rows = max(8, height)
    reserved = 1 + (meter.STAGE_ROWS if slam is not None else 0) + 1 + min(6, buffer.count("\n") + 1) + 1
    log_rows = max(1, rows - reserved)
    out = ["\x1b[H\x1b[2J"]
    out.extend(log.view(log_rows))
    if activity:
        out.append(f"{accent}{SPIN[0]}{RESET} {activity}")
    if slam is not None:
        for line in meter.stage(slam, max(20, width)):
            out.append(f"{accent}{line}{RESET}" if "◆" in line else line)
    out.append(f"{rule}{'─' * max(1, width)}{RESET}")
    for line in buffer.split("\n")[-6:]:
        prefix = shell if line.startswith(("!", "/")) else accent
        out.append(f"{prefix}› {RESET}{line}")
    out.append(f"{rule}{'─' * max(1, width)}{RESET}")
    if help_on:
        for i in range(0, len(SHORTCUTS), 3):
            out.append("  ".join(f"{k:<12} {v}" for k, v in SHORTCUTS[i:i + 3]))
        out.append(f"{dim}? 关闭帮助{RESET}")
    elif menu:
        for i, (item, desc) in enumerate(menu):
            mark = "❯" if i == menu_index else " "
            out.append(f"{accent}{mark} {item}{RESET} {dim}{desc}{RESET}")
    elif hint:
        out.append(f"{dim}{hint}{RESET}")
    if width >= 72:
        out.append(f"{dim}{meter.footer(0.0, meter.bar_width(width), theme=theme)}{RESET}")
    return "\n".join(out) + RESET


def _size() -> tuple[int, int]:
    try:
        return os.get_terminal_size(sys.stdout.fileno())
    except OSError:
        return 100, 30


class InputArea:
    """Line editor with completion, history and the FreeHand shortcut set."""

    def __init__(self, log: ScreenLog, *, theme: str = "dark",
                 commands: Callable[[], list[str]] | None = None,
                 files: Callable[[], list[str]] | None = None) -> None:
        self.log = log
        self.theme = theme
        self.commands = commands or (lambda: [])
        self.files = files or (lambda: [])
        self.history: list[str] = []
        self.hist_index = 0
        self.menu: list[tuple[str, str]] = []
        self.menu_index = 0
        self.help_on = False
        self.activity = ""
        self.slam: meter.Slam | None = None
        self.hint = ""
        self.dirty = True

    def _refresh(self) -> None:
        if not sys.stdout.isatty():
            return
        size = os.get_terminal_size(sys.stdout.fileno())
        sys.stdout.write(render_frame(
            self.log, width=size.columns, height=size.lines, theme=self.theme,
            buffer=self.buffer, activity=self.activity, menu=self.menu,
            menu_index=self.menu_index, help_on=self.help_on, hint=self.hint, slam=self.slam,
        ))
        sys.stdout.flush()

    def _suggest(self) -> None:
        self.menu = suggest(self.buffer, self.commands(), self.files())
        self.menu_index = 0

    def _accept_menu(self) -> bool:
        if not self.menu:
            return False
        item = self.menu[self.menu_index][0]
        self.buffer = item if item.startswith("@") else item + " "
        self.menu = []
        return True

    def _edit_in_editor(self) -> None:
        import tempfile

        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or (
            "notepad" if os.name == "nt" else "nano"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
            fh.write(self.buffer)
            path = fh.name
        try:
            subprocess.run([editor, path], check=False)
            self.buffer = Path(path).read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            pass
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def read(
        self,
        prefill: str = "",
        *,
        on_interrupt: Callable[[], None] | None = None,
        on_rewind: Callable[[], None] | None = None,
        on_model: Callable[[], None] | None = None,
        on_search: Callable[[], None] | None = None,
        on_output: Callable[[], None] | None = None,
        on_image: Callable[[], None] | None = None,
    ) -> str | None:
        """Read one submitted line; returns None on EOF (Ctrl-D / Ctrl-C twice)."""
        self.buffer = prefill
        self.menu = []
        self.help_on = False
        self.hist_index = len(self.history)
        size = _size()
        esc_at = 0.0
        ctrl_c_at = 0.0
        with _RawMode() as raw:
            self._refresh()
            while True:
                key = raw.read_key(0.08)
                if not key:
                    if self.dirty:
                        self._refresh()
                        self.dirty = False
                    continue
                self.dirty = True
                if key in ("\x04",):  # ctrl+d
                    if not self.buffer:
                        self.log.write("")
                        return None
                    self.buffer = self.buffer[:-1]
                elif key == "\x03":  # ctrl+c
                    now = os.times().elapsed
                    if now - ctrl_c_at < 1.5:
                        return None
                    ctrl_c_at = now
                    self.buffer = ""
                    self.menu = []
                    if on_interrupt:
                        on_interrupt()
                elif key == "\x1b":  # esc
                    now = os.times().elapsed
                    if now - esc_at < 1.0:
                        self.buffer = ""
                        self.menu = []
                        self.help_on = False
                        if on_rewind:
                            on_rewind()
                    else:
                        if self.menu or self.help_on:
                            self.menu, self.help_on = [], False
                        elif on_interrupt:
                            on_interrupt()
                    esc_at = now
                elif key in ("\r", "\n"):
                    if self.menu:
                        if self._accept_menu():
                            continue
                    text = self.buffer.strip()
                    self.buffer = ""
                    self.menu = []
                    if text:
                        self.history.append(text)
                        self.log.write(f"{_theme_color('dim', self.theme)}myhand> {RESET}{text}")
                        self.log.bottom()
                        return text
                elif key in ("\x0b", "\x1b\r", "\x1b\n"):  # alt+enter / ctrl+j
                    self.buffer += "\n"
                elif key == "\t":  # tab
                    self._suggest()
                    if self.menu:
                        self._accept_menu()
                elif key in ("\x1b[A", "\x1b[B", "\x10", "\x0e"):  # up/down, ctrl+p/n
                    if self.menu:
                        step = -1 if key in ("\x1b[A", "\x10") else 1
                        self.menu_index = (self.menu_index + step) % len(self.menu)
                    elif self.history:
                        step = -1 if key in ("\x1b[A", "\x10") else 1
                        self.hist_index = max(0, min(len(self.history), self.hist_index + step))
                        self.buffer = self.history[self.hist_index] if self.hist_index < len(self.history) else ""
                elif key in ("\x1b[1;3A", "\x1bOA"):  # alt+up
                    self.log.to_mark(-1, size.lines - 8)
                elif key in ("\x1b[1;3B", "\x1bOB"):  # alt+down
                    self.log.to_mark(1, size.lines - 8)
                elif key == "\x12":  # ctrl+r
                    return "\x00search"
                elif key in ("\x07", "\x18\x0e"):  # ctrl+g / ctrl-x e
                    self._edit_in_editor()
                elif key in ("\x1bp", "\x1bP"):  # alt+p
                    if on_model:
                        on_model()
                elif key == "\x0f":  # ctrl+o
                    return "\x00output"
                elif key == "\x16":  # ctrl+v
                    if on_image:
                        on_image()
                elif key in ("\x1b[5~", "\x1b[6~"):  # pgup/pgdn
                    self.log.scroll(-10 if key == "\x1b[5~" else 10, size.lines - 8)
                elif key == "\x06":  # ctrl+f
                    return "\x00find"
                elif key == "\x0c":  # ctrl+l
                    self.log.bottom()
                elif key == "?" and not self.buffer:
                    self.help_on = not self.help_on
                elif key == "\x7f":  # backspace
                    self.buffer = self.buffer[:-1]
                    self._suggest()
                elif key.startswith("\x1b["):
                    continue
                elif key.isprintable():
                    self.buffer += key
                    self._suggest()
                self._refresh()


def select(title: str, options: list[str], *, theme: str = "dark") -> str | None:
    """Modal arrow-key selector used by /resume and /model."""
    if not options or not sys.stdin.isatty():
        return None
    index = 0
    with _RawMode() as raw:
        while True:
            size = _size()
            lines = [f"{style.ansi('accent', theme, bold=True)}{title}{RESET}"]
            for i, opt in enumerate(options[:size.lines - 3]):
                lines.append(("❯ " if i == index else "  ") + opt)
            sys.stdout.write("\x1b[H\x1b[2J" + "\n".join(lines) + RESET)
            sys.stdout.flush()
            key = raw.read_key(0.1)
            if key in ("\x1b[A", "\x10"):
                index = (index - 1) % len(options)
            elif key in ("\x1b[B", "\x0e"):
                index = (index + 1) % len(options)
            elif key in ("\r", "\n"):
                return options[index]
            elif key in ("\x03", "\x1b", "\x04"):
                return None


def confirm(question: str, *, default: bool = False) -> bool:
    try:
        answer = input(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    except EOFError:
        return default
    return default if not answer else answer in ("y", "yes")


def ask(question: str, *, secret: bool = False) -> str:
    if secret:
        import getpass
        return getpass.getpass(question)
    try:
        return input(question).strip()
    except EOFError:
        return ""


def run_tui(
    controller: Any,
    term: Any,
    *,
    cfg: Any,
    cwd: Path,
    project: bool,
    session: Path,
    image_max_bytes: int,
    spawn: Callable[[Path], Any],
) -> int:
    """Full TUI interactive loop; falls back to plain REPL when stdout is not a TTY."""
    shell = repl.Repl(
        controller, cfg=cfg, cwd=cwd, project=project, session=session,
        image_max_bytes=image_max_bytes, spawn=spawn,
    )
    from .settings import read_settings

    theme = style.detect(str(read_settings().get("theme") or "auto"))
    log = ScreenLog()
    area = InputArea(
        log, theme=theme,
        commands=lambda: sorted(set(repl.COMMANDS) | set(repl.ALIASES)),
        files=lambda: shell.index.scan(),
    )
    shell.print_help()
    while True:
        task = area.read(
            on_interrupt=controller.interrupt,
            on_rewind=lambda: shell.run_line("/rewind 1"),
            on_model=lambda: shell.run_line("/model"),
            on_image=lambda: None,
        )
        if task is None:
            return 0
        if task in ("\x00search", "\x00find"):
            try:
                query = input("搜索日志：" if task == "\x00find" else "搜索历史：").strip()
            except EOFError:
                continue
            if task == "\x00find":
                area.log.search(query)
            else:
                hits = [h for h in area.history if query and query.lower() in h.lower()]
                if hits:
                    area.buffer = hits[-1]
            continue
        if task == "\x00output":
            n = int(shell.controller.agent.meta.get("bash_calls") or 0)
            out_file = shell.session / "log" / "outputs" / f"{n}.txt"
            if out_file.is_file():
                log.write(out_file.read_text(encoding="utf-8", errors="replace")[-8000:])
            continue
        out = shell.run_line(task)
        if shell.quit:
            return 0
        if out is None:
            continue
        if out.startswith("/"):
            expanded = __import__("myhand.usercommands", fromlist=["expand"]).expand(
                cwd, out, project, repl.HARNESS_COMMANDS | set(repl.COMMANDS)
            )
            if expanded is None:
                log.write(f"No command {out.split()[0]}")
                continue
            out = expanded
        controller = shell.controller
        controller.last_error = None
        term.reset()
        thread = controller.send_async(out)
        try:
            while thread.is_alive():
                thread.join(timeout=0.1)
        except KeyboardInterrupt:
            controller.interrupt()
            while thread.is_alive():
                thread.join(timeout=0.1)
        if controller.last_error is not None:
            log.write(f"run error: {controller.last_error}")
            continue
        status, reply = controller.last_result or ("error", "no result")
        term.show_result(status, reply, interactive=True)
        log.bottom()

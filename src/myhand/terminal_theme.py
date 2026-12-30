"""Terminal appearance reports (OSC 11 / mode 2031) isolated from key input."""

from __future__ import annotations

import re
import sys

from . import style

_REPORT = re.compile(r"\x1b\[\?(?:2031;(\d+)\$y|997;(\d+)n)|\x1b\]11;rgb:([0-9a-fA-F/]+)\x07")
_PARTIAL = re.compile(r"\x1b(?:\]11;|\?2031;|\?997;)")


def parse_report(data: str) -> str | None:
    """Extract 'dark' or 'light' from a terminal report, or None."""
    match = _REPORT.search(data)
    if not match:
        return None
    mode = match.group(1) or match.group(2)
    if mode in ("1", "2"):
        return "dark" if mode == "1" else "light"
    rgb = match.group(3)
    if rgb:
        parts = rgb.split("/")[:3]
        if len(parts) == 3:
            values = []
            for part in parts:
                try:
                    values.append(min(255, round(int(part, 16) / 65535 * 255)))
                except ValueError:
                    values.append(min(255, round(float(part) * 255)))
            return style.background_theme("#" + "".join(f"{v:02x}" for v in values))
    return None


def strip_reports(data: str) -> str:
    """Remove complete theme reports so they are never treated as keystrokes."""
    return _REPORT.sub("", data)


def has_partial(data: str) -> bool:
    """Whether a key buffer may end with an incomplete appearance report."""
    return bool(_PARTIAL.search(data[-24:]))


class TerminalTheme:
    """Subscribe to live theme changes when the terminal supports mode 2031."""

    def __init__(self, setting: str = "auto", *, changed=None) -> None:
        self.setting = setting
        self.changed = changed
        self._auto = setting == "auto"

    def set_auto(self, on: bool) -> None:
        self._auto = bool(on)
        if self._auto:
            self.subscribe()

    def subscribe(self) -> None:
        if sys.stdout.isatty():
            sys.stdout.write("\x1b[?2031h\x1b[?996n\x1b]11;?\x1b\\")
            sys.stdout.flush()

    def refresh(self) -> None:
        if sys.stdout.isatty():
            sys.stdout.write("\x1b]11;?\x1b\\")
            sys.stdout.flush()

    def report(self, data: str) -> str | None:
        name = parse_report(data)
        if name and self._auto and self.changed is not None:
            self.changed(name)
        return name

    def close(self) -> None:
        if sys.stdout.isatty():
            sys.stdout.write("\x1b[?2031l")
            sys.stdout.flush()

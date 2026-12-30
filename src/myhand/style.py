"""Terminal palettes, theme detection and ANSI styles for the interactive UI."""

from __future__ import annotations

import os
import select
import sys

THEMES = ("auto", "dark", "light")

PALETTES: dict[str, dict[str, str]] = {
    "dark": {
        "accent": "#a78bfa", "text": "#e6e6f0", "dim": "#8a8aa0", "rule": "#444458",
        "ok": "#4ade80", "err": "#f87171", "warn": "#fbbf24", "code": "#c4b5fd",
        "shell": "#f472b6", "band": "#2a2440", "add_bg": "#143524", "del_bg": "#3b1d24",
        "add": "#86efac", "del": "#fca5a5",
    },
    "light": {
        "accent": "#6d28d9", "text": "#1f2030", "dim": "#6b6b80", "rule": "#c8c8d8",
        "ok": "#15803d", "err": "#b91c1c", "warn": "#a16207", "code": "#5b21b6",
        "shell": "#be185d", "band": "#f1edff", "add_bg": "#dcfce7", "del_bg": "#fee2e2",
        "add": "#166534", "del": "#991b1b",
    },
}


def ask_background(timeout: float = 0.2) -> str | None:
    """Query OSC 11 terminal background; return '#RRGGBB' or None when unsupported."""
    if not sys.stdin.isatty() or not sys.stdout.isatty() or os.name == "nt":
        return None
    try:
        sys.stdout.write("\x1b]11;?\x1b\\")
        sys.stdout.flush()
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
        if not ready:
            return None
        reply = os.read(sys.stdin.fileno(), 64).decode("utf-8", "replace")
        if reply.startswith("\x1b]11;rgb:"):
            parts = reply[len("\x1b]11;rgb:"):].split("\x07")[0].split("\x1b")[0].split("/")
            if len(parts) == 3:
                try:
                    return "#" + "".join(f"{min(255, round(int(p, 16) / 65535 * 255)):02x}" for p in parts)
                except ValueError:
                    try:
                        return "#" + "".join(f"{min(255, round(float(p) * 255)):02x}" for p in parts)
                    except ValueError:
                        return None
    except Exception:
        return None
    return None


def background_theme(reply: str | None) -> str | None:
    if not reply or not reply.startswith("#") or len(reply) != 7:
        return None
    try:
        r, g, b = (int(reply[i:i + 2], 16) / 255 for i in (1, 3, 5))
    except ValueError:
        return None
    return "light" if 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.5 else "dark"


def detect(setting: str | None = None, *, reply: str | None = None) -> str:
    """Resolve auto/dark/light to a concrete palette name."""
    if setting in ("dark", "light"):
        return setting
    resolved = background_theme(reply if reply is not None else ask_background())
    if resolved:
        return resolved
    env = os.environ.get("COLORFGBG", "")
    if env:
        tail = env.rsplit(";", 1)[-1]
        if tail.isdigit() and int(tail) in (7, 15):
            return "light"
    return "dark"


def palette(name: str) -> dict[str, str]:
    return PALETTES["light" if name == "light" else "dark"]


def ansi(name: str, theme: str = "dark", *, bold: bool = False) -> str:
    """Return an SGR prefix for one palette role."""
    color = palette(theme).get(name)
    if not color:
        return "\x1b[1m" if bold else ""
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return f"\x1b[{'1;' if bold else ''}38;2;{r};{g};{b}m"


RESET = "\x1b[0m"

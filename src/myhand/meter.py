"""Context meter bar and the model-edited-context slam animation."""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass, field

PARTS = " ▏▎▍▌▋▊▉█"
REFRESH = 60
BREATH = 2.6
SWEEP = 3.0
STAGE_ROWS = 4
ARM, GO, HIT, END = 16, 30, 44, 90
TRAVEL, WAIT, HOLD = 10, 60, 45
TOTAL = 2 * TRAVEL + WAIT + END + HOLD


def bar_width(columns: int, kind: str = "wide") -> int:
    if columns < 72:
        return 0
    sizes = (12, 16, 24, 32) if kind == "line" else (16, 24, 40, 48)
    if columns < 100:
        return sizes[0]
    if columns < 140:
        return sizes[1]
    if columns < 190:
        return sizes[2]
    return sizes[3]


def ease(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return x * x * (3 - 2 * x)


def blend(a: str, b: str, t: float) -> str:
    t = max(0.0, min(1.0, t))
    out = []
    for i in (1, 3, 5):
        va, vb = int(a[i:i + 2], 16), int(b[i:i + 2], 16)
        out.append(f"{round(va + (vb - va) * t):02x}")
    return "#" + "".join(out)


def bar(level: float, width: int, *, theme: str = "dark", kind: str = "wide") -> str:
    """Render a fractional bar with eighth-block precision."""
    if width <= 0:
        return ""
    level = max(0.0, min(1.0, level))
    empty = "░"
    filled = level * width
    whole = int(filled)
    partial = min(7, round((filled - whole) * 8))
    text = "█" * whole + (PARTS[partial] if partial else "")
    text += empty * max(0, width - len(text))
    # Highlight the leading edge so the level is readable at a glance.
    edge = min(width - 1, max(0, whole))
    return text[:edge] + (text[edge:edge + 1].replace("░", "▏") if level else "░") + text[edge + 1:] if level else text


def footer(level: float, width: int, *, theme: str = "dark", kind: str = "wide") -> str:
    if width <= 0:
        return ""
    return f"{bar(level, width, theme=theme, kind=kind)} {round(level * 100):>3d}%"


@dataclass
class Slam:
    """State for the short animation played when context shrinks or grows."""

    before: float
    after: float
    note: str
    by_model: bool = True
    started: float = field(default_factory=time.monotonic)
    sparks: list[tuple[int, float, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        rng = random.Random(44)
        self.sparks = [(rng.randint(0, 23), rng.random(), rng.choice("·*+.")) for _ in range(24)]

    def clock(self, now: float | None = None) -> float:
        return ((now if now is not None else time.monotonic()) - self.started) * REFRESH

    def done(self, now: float | None = None) -> bool:
        return self.clock(now) >= TOTAL

    @property
    def doing_label(self) -> str:
        return "模型正在编辑自己的上下文" if self.by_model else "你正在编辑上下文"

    @property
    def done_label(self) -> str:
        return "模型编辑了自己的上下文" if self.by_model else "你编辑了上下文"

    def edge(self, frame: float) -> float:
        """Pull back, accelerate into the bar, then damped bounce."""
        if frame < ARM:
            return 1.0 - 0.04 * ease(frame / ARM)
        if frame < GO:
            return 1.0 - 0.04 - 0.96 * ((frame - ARM) / (GO - ARM)) ** 4
        if frame < HIT:
            t = (frame - GO) / (HIT - GO)
            return 0.0 + 0.06 * math.sin(t * math.pi * 2) * (1 - t)
        t = min(1.0, (frame - HIT) / (END - HIT))
        return self.after + (self.before - self.after) * (1 - ease(t)) * 0.1

    def line(self) -> str:
        return f"◆ {self.done_label} · {self.note}"


def stage(
    slam: Slam,
    width: int,
    now: float | None = None,
    *,
    theme: str = "dark",
) -> list[str]:
    """Return STAGE_ROWS lines: spark, label, context bar, spark."""
    frame = slam.clock(now)
    left = max(0, width - 6)
    if frame >= END:
        return ["", slam.line().ljust(width), "", ""]
    level = slam.edge(frame)
    label = slam.doing_label if frame < HIT else slam.done_label
    spark = "".join(
        (ch if (pos / 24) * left < left * (frame % 60) / 60 else " ")
        for pos, phase, ch in slam.sparks
    ).ljust(max(0, left))
    return [
        spark[:max(0, width)],
        ("◇◈◆"[min(2, int(frame / 12))] + " " + label)[:max(0, width)],
        ("context " + footer(level, min(24, max(0, width - 12)), theme=theme))[:max(0, width)],
        spark[:max(0, width)],
    ]

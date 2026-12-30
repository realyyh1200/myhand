"""Opt-in progress updates; reminders ride existing model requests, never start their own."""

from __future__ import annotations

import time
from typing import Callable

PROMPT = """
## 进度汇报
在第一次调用工具前，用一句话说明你打算做什么。工作过程中，在关键节点给出简短汇报：发现了什么、改变方向、遇到阻碍。简短就好，但不要一直沉默；每次汇报一句话通常足够。使用用户的语言。
分享有用的发现、决定和下一步，不要汇报内部推理。把相关操作合并成一次汇报，而不是逐条复述命令。不要编造进度，也不要在没有变化时重复汇报。
较长操作前，简短说明要做什么、为什么。如果还有后续工作，把汇报和下一次工具调用放在同一条回复里：不调用工具的回复会结束本轮。最后以结果收尾，而不是承诺继续做。
"""

REMINDER = (
    "[harness] 用户有一阵子没收到你的消息了。继续工作时，有值得说的内容就简短汇报一句："
    "一个发现、计划调整或阻碍。不要复述内部推理，也不要编造进度；如果还有工作要做，"
    "把汇报和下一次工具调用放在同一条回复里。"
)
SILENT_RESPONSES = 5
SILENT_SECONDS = 60
MAX_REMINDERS = 3


class Reminder:
    """Silence budget for one user task (tool output and reasoning are not progress reports)."""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self.clock = clock or time.monotonic
        self.since = self.clock()
        self.silent = 0
        self.sent = 0

    def observe(self, text: str) -> None:
        if text.strip():
            self.since = self.clock()
            self.silent = self.sent = 0
        else:
            self.silent += 1

    def note(self) -> str | None:
        if not self.silent or self.sent >= MAX_REMINDERS:
            return None
        if self.silent < SILENT_RESPONSES and self.clock() - self.since < SILENT_SECONDS:
            return None
        self.sent += 1
        self.silent = 0
        self.since = self.clock()
        return REMINDER

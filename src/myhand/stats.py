"""Token use across MyHand sessions and local Codex / Claude Code logs."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .config import Config


@dataclass
class Totals:
    sessions: set[str] = field(default_factory=set)
    calls: int = 0
    input: int = 0
    cached: int = 0
    written: int = 0
    output: int = 0
    cost: float = 0.0
    unpriced: int = 0

    def add(
        self,
        sid: str,
        model: str | None,
        calls: int,
        inp: int,
        cached: int,
        written: int,
        out: int,
        cost: float | None = None,
        rates: dict[str, float] | None = None,
    ) -> None:
        self.sessions.add(sid)
        self.calls += calls
        self.input += inp
        self.cached += cached
        self.written += written
        self.output += out
        if cost is None:
            cost = estimate(rates, inp, cached, written, out)
        if cost is None:
            self.unpriced += inp
        else:
            self.cost += cost


def estimate(
    rates: dict[str, float] | None,
    inp: int,
    cached: int,
    written: int,
    out: int,
) -> float | None:
    """Estimate cost only when pricing rates are configured; never invent prices."""
    if not rates:
        return None
    plain = max(inp - cached - written, 0)
    return (
        plain * rates.get("input", 0.0)
        + cached * rates.get("cached", 0.0)
        + written * rates.get("cache_write", rates.get("input", 0.0))
        + out * rates.get("output", 0.0)
    )


def _lines(path: Path) -> Iterable[dict[str, Any]]:
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        return


def myhand(
    since: float,
    by: dict[str, Totals],
    cwd: Path,
    cfg: Config,
) -> None:
    from .commands import session_info, sessions_dir

    root = sessions_dir(cwd, cfg)
    if not root.is_dir():
        return
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or not (entry / "transcript.json").is_file():
            continue
        info = session_info(entry)
        if info["updated"] < since:
            continue
        meta = info["meta"]
        model = None
        try:
            model = json.loads((entry / "config.json").read_text(encoding="utf-8")).get("model")
        except (OSError, ValueError):
            pass
        if not model:
            model = _trace_model(entry)
        known = meta.get("cost_known", True)
        cost = float(meta.get("cost_usd") or 0.0) if known and meta.get("cost_usd") is not None else None
        by.setdefault(f"MyHand|{model}", Totals()).add(
            entry.name,
            model,
            int(meta.get("model_calls") or 0),
            int(meta.get("input_tokens") or 0),
            int(meta.get("cached_tokens") or 0),
            int(meta.get("cache_write_tokens") or 0),
            int(meta.get("output_tokens") or 0),
            cost,
            cfg.pricing or None,
        )


def _trace_model(entry: Path) -> str | None:
    trace = entry / "log" / "trace.jsonl"
    for row in reversed(list(_lines(trace))):
        if row.get("model"):
            return str(row["model"])
    return None


def codex(since: float, by: dict[str, Totals], root: Path | None = None, rates: dict[str, float] | None = None) -> None:
    """Last cumulative `token_count` event per rollout, like Codex's own summary."""
    root = root or Path.home() / ".codex" / "sessions"
    if not root.is_dir():
        return
    for path in root.glob("**/rollout-*.jsonl"):
        try:
            if path.stat().st_mtime < since:
                continue
        except OSError:
            continue
        model, total, calls = None, None, 0
        for ev in _lines(path):
            payload = ev.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            if ev.get("type") == "turn_context" and payload.get("model"):
                model = str(payload["model"])
            elif ev.get("type") == "event_msg" and payload.get("type") == "token_count" and payload.get("info"):
                calls += 1
                info = payload["info"]
                if isinstance(info, dict) and info.get("total_token_usage"):
                    total = info["total_token_usage"]
        if isinstance(total, dict):
            by.setdefault(f"Codex|{model}", Totals()).add(
                path.stem,
                model,
                calls,
                int(total.get("input_tokens") or 0),
                int(total.get("cached_input_tokens") or 0),
                int(total.get("cache_write_input_tokens") or 0),
                int(total.get("output_tokens") or 0),
                rates=rates,
            )


def claude_code(
    since: float,
    by: dict[str, Totals],
    root: Path | None = None,
    rates: dict[str, float] | None = None,
) -> None:
    """Deduplicated `message.usage` entries from Claude Code's local JSONL."""
    root = root or Path.home() / ".claude" / "projects"
    if not root.is_dir():
        return
    for path in root.glob("*/*.jsonl"):
        try:
            if path.stat().st_mtime < since:
                continue
        except OSError:
            continue
        seen: set[tuple[Any, Any]] = set()
        for ev in _lines(path):
            msg = ev.get("message") or {}
            usage = msg.get("usage") if isinstance(msg, dict) else None
            if ev.get("type") != "assistant" or not isinstance(usage, dict):
                continue
            key = (msg.get("id"), ev.get("requestId"))
            if key in seen:
                continue
            seen.add(key)
            read = int(usage.get("cache_read_input_tokens") or 0)
            written = int(usage.get("cache_creation_input_tokens") or 0)
            model = msg.get("model")
            by.setdefault(f"Claude Code|{model}", Totals()).add(
                path.stem,
                model,
                1,
                int(usage.get("input_tokens") or 0) + read + written,
                read,
                written,
                int(usage.get("output_tokens") or 0),
                rates=rates,
            )


def collect(days: float, cwd: Path, cfg: Config) -> dict[str, Totals]:
    since = time.time() - max(0.0, days) * 86400.0
    by: dict[str, Totals] = {}
    rates = cfg.pricing or None
    myhand(since, by, cwd, cfg)
    codex(since, by, rates=rates)
    claude_code(since, by, rates=rates)
    return by


def report(by: dict[str, Totals], by_model: bool) -> list[str]:
    groups: dict[str, Totals] = {}
    for key, item in by.items():
        tool, model = key.split("|", 1)
        name = f"{tool} · {model}" if by_model else tool
        group = groups.setdefault(name, Totals())
        group.sessions |= item.sessions
        for field_name in ("calls", "input", "cached", "written", "output", "cost", "unpriced"):
            setattr(group, field_name, getattr(group, field_name) + getattr(item, field_name))
    width = max([len(name) for name in groups] + [8])
    rows = [
        f"{'':{width}}  sessions   calls     input  cached    output  est. cost at API prices"
    ]
    for name, group in sorted(groups.items(), key=lambda kv: -kv[1].input):
        cached = f"{100 * group.cached / group.input:.0f}%" if group.input else "-"
        cost = f"${group.cost:,.2f}" + (" + unpriced" if group.unpriced else "")
        rows.append(
            f"{name:{width}}  {len(group.sessions):>8}  {group.calls:>6}  {group.input / 1e6:>7.2f}M  "
            f"{cached:>6}  {group.output / 1e6:>7.3f}M  {cost}"
        )
    return rows

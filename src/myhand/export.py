"""Export a session transcript to Markdown or self-contained escaped HTML."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

MAX_TEXT = 200_000


def _load(session: Path) -> list[dict[str, Any]]:
    for name in ("transcript.json", "transcript.last_good.json"):
        path = session / name
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
        except (OSError, ValueError):
            continue
    return []


def _text(item: dict[str, Any]) -> str:
    raw = item.get("content")
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw[:MAX_TEXT]
    try:
        return json.dumps(raw, ensure_ascii=False, indent=2)[:MAX_TEXT]
    except (TypeError, ValueError):
        return str(raw)[:MAX_TEXT]


def export_markdown(session: Path) -> str:
    lines = [f"# MyHand 会话 {session.name}", ""]
    for item in _load(session):
        role = str(item.get("role") or "unknown")
        content = _text(item)
        if role == "tool":
            lines.extend([f"## 工具结果 (`{item.get('tool_call_id', '')}`)", "", "```text", content, "```", ""])
        elif role == "harness":
            lines.extend([f"> {content}", ""])
        else:
            title = "用户" if role == "user" else "模型" if role == "assistant" else role
            lines.extend([f"## {title}", "", content, ""])
            for call in item.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") or {}
                lines.extend([
                    f"### bash · `{call.get('id', '')}`",
                    "",
                    "```bash",
                    str((fn.get("arguments") or "") if isinstance(fn, dict) else ""),
                    "```",
                    "",
                ])
    return "\n".join(lines).rstrip() + "\n"


def export_html(session: Path) -> str:
    """Escaped static HTML; served with CSP sandbox so model-written content never runs."""
    blocks: list[str] = []
    for item in _load(session):
        role = str(item.get("role") or "unknown")
        content = html.escape(_text(item))
        if role == "tool":
            blocks.append(
                f'<section class="tool"><h3>工具结果 · {html.escape(str(item.get("tool_call_id") or ""))}</h3>'
                f"<pre>{content}</pre></section>"
            )
        elif role == "harness":
            blocks.append(f'<section class="harness">{content}</section>')
        else:
            label = "用户" if role == "user" else "模型" if role == "assistant" else role
            body = "".join(f"<p>{line}</p>" for line in content.split("\n") if line)
            calls = []
            for call in item.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") or {}
                args = str((fn.get("arguments") or "") if isinstance(fn, dict) else "")
                calls.append(f"<pre class=\"cmd\">{html.escape(args)}</pre>")
            blocks.append(
                f'<section class="{html.escape(role)}"><h2>{label}</h2>{body}{"".join(calls)}</section>'
            )
    title = html.escape(session.name)
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>MyHand · {title}</title>"
        "<style>body{font:15px/1.65 system-ui,sans-serif;max-width:860px;margin:40px auto;padding:0 20px;"
        "color:#222;background:#fff}section{border-top:1px solid #e5e7eb;padding:18px 0}h2{font-size:15px;"
        "margin:0 0 8px;color:#57606a}h3{font-size:13px;color:#57606a}pre{background:#f6f8fa;padding:10px;"
        "overflow:auto;border-radius:6px;font:13px/1.5 ui-monospace,monospace}.harness{color:#6b7280;font-size:13px}"
        ".cmd{border-left:3px solid #2563eb}</style></head><body>"
        f"<h1>MyHand · {title}</h1>{''.join(blocks)}</body></html>\n"
    )

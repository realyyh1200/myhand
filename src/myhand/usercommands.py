"""Slash commands that are messages: built-ins, skills by name, and the person's .md files.

Typed as `/name more words`, they expand to a user message: a built-in template, an instruction
to read a SKILL.md first, or a .md file's body with `$ARGUMENTS` filled in. They decide nothing
for the model; they are just what the person would have typed.
"""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any

from .settings import home_dir
from .skills import _parse_header, _skill_lines, skills
from .trust import git_root

NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
INLINE = re.compile(r"(?<!\S)/([a-z0-9][a-z0-9_-]{0,39})(?![\w/.-])", re.I)
MAX_FILE_CHARS = 20000
# Harness-owned slash commands are never expanded into user messages.
HARNESS_COMMANDS = {"image", "steer", "interrupt", "rewind", "model", "help", "exit", "quit"}

BUILTIN: dict[str, tuple[str, str]] = {
    "init": (
        "为当前仓库写 AGENTS.md",
        "检查这个仓库，在其根目录写一份简短、具体的 AGENTS.md，给在这里工作的编码 agent 看："
        "如何搭建环境、构建、检查与运行测试（写准确命令）、目录结构，以及真正重要的约定。"
        "如果已有 AGENTS.md，就在原有基础上改进而不是推倒重来。\n\n$ARGUMENTS",
    ),
    "review": (
        "审查未提交的改动",
        "像认真审查者一样检查未提交的改动（`git diff`、`git diff --staged` 和新增文件）："
        "按重要性列出 bug、遗漏情况和与意图不符之处，每条附文件与行号。不要修改任何文件。\n\n$ARGUMENTS",
    ),
}


def command_dirs(cwd: Path, project: bool = True, home: Path | None = None) -> list[Path]:
    """Directories holding `<name>.md` commands, lowest to highest precedence."""
    mine = home or home_dir()
    real_home = Path.home().resolve()
    dirs: dict[Path, str] = {}
    if mine.resolve() == (real_home / ".myhand").resolve():
        dirs[real_home / ".agents" / "commands"] = "shared"
    dirs[mine / "commands"] = "user"
    if project:
        resolved = cwd.resolve()
        for base in dict.fromkeys([git_root(resolved) or resolved, resolved]):
            if base == real_home:
                continue
            for folder in (".agents", ".myhand"):
                dirs.setdefault(base / folder / "commands", "project")
    return list(dirs)


def _without_front_matter(text: str) -> str:
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for i, line in enumerate(lines[1:], 1):
            if line.strip() == "---":
                return "\n".join(lines[i + 1:])
    return text


def _first_line(text: str) -> str:
    for line in _without_front_matter(text).splitlines():
        if line.strip():
            return line.strip().lstrip("#").strip()
    return ""


def prose(text: str) -> str:
    """Hide code from inline expansion, including unfinished examples while typing."""
    if "`" not in text and "~~~" not in text:
        return text
    lines: list[str] = []
    fence = ticks = ""
    for line in text.split("\n"):
        if fence:
            marker = line.strip()
            if marker.startswith(fence) and not marker.strip(fence[0]):
                fence = ""
            lines.append("")
            continue
        opener = re.match(r"\s*(`{3,}|~{3,})", line)
        if opener:
            fence, ticks = opener[1], ""
            lines.append("")
            continue
        parts = re.split(r"(`+)", line)
        for i, part in enumerate(parts):
            if i % 2:
                ticks = "" if ticks == part else ticks or part
            elif ticks:
                parts[i] = ""
        lines.append("".join(parts))
    return "\n".join(lines)


def inline_names(text: str) -> list[str]:
    return list(dict.fromkeys(m[1].lower() for m in INLINE.finditer(prose(text))))


def available(
    cwd: Path,
    project: bool = True,
    taken: Any = (),
    home: Path | None = None,
) -> list[dict[str, str]]:
    """Commands available as `/name`: built-ins, skills, then `<name>.md` files."""
    found: dict[str, dict[str, str]] = {}
    for name, (about, _body) in BUILTIN.items():
        found[name] = {"name": name, "description": about, "kind": "builtin", "path": ""}
    for skill in skills(cwd, project, home):
        name = skill["name"].lower()
        if NAME.fullmatch(name):
            found[name] = {
                "name": name,
                "description": skill["description"][:200] or "a skill",
                "kind": "skill",
                "path": skill["path"],
            }
    for root in command_dirs(cwd, project, home):
        if not root.is_dir() or root.is_symlink():
            continue
        try:
            entries = sorted(root.glob("*.md"))
        except OSError:
            continue
        for f in entries:
            name = f.stem.lower()
            if f.is_symlink() or not f.is_file() or not NAME.fullmatch(name):
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="replace")[:MAX_FILE_CHARS]
            except OSError:
                continue
            if text.startswith("---") or text.startswith("\ufeff---"):
                meta, _ = _parse_header(_skill_lines(io.BytesIO(text.encode("utf-8"))))
                about = meta.get("description") or _first_line(text)
            else:
                about = _first_line(text)
            found[name] = {
                "name": name,
                "description": " ".join(about.split())[:200],
                "kind": "file",
                "path": str(f),
            }
    gone = {str(t).lstrip("/").lower() for t in taken}
    return sorted((c for c in found.values() if c["name"] not in gone), key=lambda c: c["name"])


def _with_args(body: str, args: str) -> str:
    if "$ARGUMENTS" in body:
        return body.replace("$ARGUMENTS", args).strip()
    return (body.rstrip() + "\n\n" + args).strip() if args else body.strip()


def _with_skills(text: str, names: list[str], commands: list[dict[str, str]], leading: str = "") -> str:
    known = {c["name"]: c for c in commands if c["kind"] == "skill"}

    def note(name: str) -> str:
        return f"Use the `{name}` skill: read {known[name]['path']} first and follow it."

    notes = [note(n) for n in names if n in known and n != leading]
    if leading:
        text = (note(leading) + "\n\n" + text).rstrip()
    return text.rstrip() + "\n\n" + "\n".join(notes) if notes else text


def expand_inline(
    cwd: Path,
    text: str,
    project: bool = True,
    taken: Any = (),
    home: Path | None = None,
) -> str:
    if "/" not in text:
        return text
    names = inline_names(text)
    if not names:
        return text
    return _with_skills(text, names, available(cwd, project, taken, home))


def expand(
    cwd: Path,
    text: str,
    project: bool = True,
    taken: Any = (),
    home: Path | None = None,
) -> str | None:
    """The message `/name words` stands for, or None when no such command exists."""
    stripped = text.strip()
    parts = stripped.split(maxsplit=1)
    if not parts:
        return None
    if not parts[0].startswith("/"):
        return expand_inline(cwd, stripped, project, taken, home)
    name, args = parts[0][1:].lower(), parts[1].strip() if len(parts) == 2 else ""
    if not NAME.fullmatch(name):
        return None
    commands = available(cwd, project, taken, home)
    command = next((c for c in commands if c["name"] == name), None)
    if command is None:
        return None
    if command["kind"] == "builtin":
        return _with_args(BUILTIN[name][1], args)
    if command["kind"] == "skill":
        return _with_skills(args, inline_names(stripped), commands, leading=name)
    try:
        body = Path(command["path"]).read_text(encoding="utf-8", errors="replace")[:MAX_FILE_CHARS]
    except OSError:
        return None
    return _with_args(_without_front_matter(body), args)

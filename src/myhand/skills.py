"""Agent Skills discovery: a `<skill-dir>/<name>/SKILL.md` with name and description frontmatter.

The model only gets a short list (name, description, path) in its first message; it reads a
SKILL.md itself with bash when the task matches. Project skills load only in trusted folders.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, BinaryIO, Iterator

from .settings import home_dir
from .trust import git_root

HEADER_BUDGET = 64 * 1024
MAX_DESCRIPTION = 500


def skill_dirs(cwd: Path, project: bool = True, home: Path | None = None) -> dict[Path, str]:
    """Skill roots in increasing order of precedence, with their source label."""
    mine = home or home_dir()
    real_home = Path.home().resolve()
    dirs: dict[Path, str] = {}
    shared = real_home / ".agents" / "skills"
    if mine.resolve() == (real_home / ".myhand").resolve():
        dirs[shared] = "shared"
    dirs[mine / "skills"] = "user"
    if project:
        resolved = cwd.resolve()
        for base in dict.fromkeys([git_root(resolved) or resolved, resolved]):
            if base == real_home:
                continue
            for folder in (".agents", ".myhand"):
                dirs.setdefault(base / folder / "skills", "project")
    return dirs


def _skill_lines(source: BinaryIO) -> Iterator[str]:
    remaining = HEADER_BUDGET
    encoding = "utf-8-sig"
    while remaining:
        line = source.readline(remaining)
        if not line:
            return
        remaining -= len(line)
        if not remaining and not line.endswith(b"\n"):
            return  # A truncated field could give the skill a different name.
        yield line.decode(encoding, errors="replace")
        encoding = "utf-8"


def _parse_header(lines: Iterator[str]) -> tuple[dict[str, str], bool]:
    """Return frontmatter fields and whether the header was complete (or absent)."""
    if next(lines, "").lstrip("\ufeff").strip() != "---":
        return {}, True
    out: dict[str, str] = {}
    key: str | None = None
    for line in lines:
        if line.rstrip() == "---":
            return out, True
        if key and line[:1] in (" ", "\t"):
            out[key] = (out[key] + " " + line.strip()).strip()
            continue
        name, sep, value = line.partition(":")
        if not sep or not name.strip() or name.lstrip().startswith("#"):
            continue
        key, value = name.strip(), value.strip()
        if value in (">", "|", ">-", "|-"):
            value = ""
        elif len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            value = value[1:-1]
        out[key] = value
    # A later disable-model-invocation may be outside the scan budget. Keep it out of the model list.
    return out, False


def _model_invocation(value: str | None) -> bool:
    return (value or "").strip().lower() not in ("true", "yes", "1")


def skills(cwd: Path, project: bool = True, home: Path | None = None) -> list[dict[str, Any]]:
    """All discovered skills; a later root (the project's) replaces an earlier one with the same name."""
    found: dict[str, dict[str, Any]] = {}
    for root, source in skill_dirs(cwd, project, home).items():
        if root.is_symlink():
            continue
        try:
            entries = sorted(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir():
                continue
            f = entry / "SKILL.md"
            if f.is_symlink():
                continue
            try:
                if not f.is_file():
                    continue
                with f.open("rb") as stream:
                    meta, complete = _parse_header(_skill_lines(stream))
            except OSError:
                continue
            name = meta.get("name") or entry.name
            found[name] = {
                "name": name,
                "description": " ".join((meta.get("description") or "").split())[:MAX_DESCRIPTION],
                "path": str(f),
                "source": source,
                "model_invocation": complete and _model_invocation(meta.get("disable-model-invocation")),
            }
    return list(found.values())


def note(found: list[dict[str, Any]]) -> str:
    """The model-facing list: names, descriptions and paths, never the skill bodies."""
    listed = [s for s in found if s.get("model_invocation")]
    if not listed:
        return ""
    rows = "\n".join(f"- {s['name']}: {s['description']} ({s['path']})" for s in listed)
    return (
        "<skills>\nInstructions the person keeps for particular kinds of task, one file each. "
        f"Read a file when your task matches its description.\n{rows}\n</skills>"
    )

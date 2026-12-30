"""Trusted-folder decisions and the first-message context block.

Repository content is untrusted input: AGENTS.md / CLAUDE.md are loaded only in a
folder the person has explicitly trusted. Inspecting a folder never runs its code
or its git hooks, filters and signing checks.
"""

from __future__ import annotations

import os
import platform
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .settings import SettingsError, home_dir, load_settings, read_settings, write_settings

INSTRUCTION_NAMES = ("AGENTS.md", "CLAUDE.md")
MAX_FILE_CHARS = 40000
_GIT = ("git", "-c", "core.fsmonitor=false")


def git_root(cwd: Path) -> Path | None:
    """Read-only top-level lookup; does not execute repository hooks or filters."""
    try:
        out = subprocess.run(
            [*_GIT, "rev-parse", "--show-toplevel"],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    root = Path(out.stdout.strip())
    return root.resolve() if root.is_dir() else None


def project_key(cwd: Path) -> str:
    """What a trust decision is recorded for: the repository a folder is in, or the folder itself."""
    resolved = cwd.resolve()
    return str(git_root(resolved) or resolved)


def trust(cwd: Path) -> bool | None:
    """True or False once decided, else None."""
    try:
        projects = read_settings().get("projects")
    except SettingsError:
        return None
    level = projects.get(project_key(cwd)) if isinstance(projects, dict) else None
    return {"trusted": True, "untrusted": False}.get(level) if isinstance(level, str) else None


def set_trust(cwd: Path, trusted: bool) -> None:
    data = read_settings()
    projects = dict(data["projects"]) if isinstance(data.get("projects"), dict) else {}
    projects[project_key(cwd)] = "trusted" if trusted else "untrusted"
    data["projects"] = projects
    write_settings(data)


def user_instructions() -> Path | None:
    path = home_dir() / "AGENTS.md"
    return path if path.is_file() else None


def project_instructions(cwd: Path) -> list[Path]:
    """AGENTS.md (or CLAUDE.md) from the repository root down to cwd, outermost first."""
    resolved = cwd.resolve()
    root = git_root(resolved) or resolved
    dirs = [resolved] + [p for p in resolved.parents if root == p or root in p.parents]
    found: list[Path] = []
    for folder in reversed(dirs):
        for name in INSTRUCTION_NAMES:
            candidate = folder / name
            if candidate.is_file():
                found.append(candidate)
                break
    return found


def has_project_files(cwd: Path) -> bool:
    from . import skills

    return bool(project_instructions(cwd)) or skills.skills(cwd, True) != skills.skills(cwd, False)


def environment(cwd: Path) -> str:
    """Facts about the machine the model is working on, sent once in the first message."""
    system = platform.system()
    os_name = f"macOS {platform.mac_ver()[0]}" if system == "Darwin" else f"{system} {platform.release()}"
    shell = Path(os.environ.get("SHELL") or "sh").name
    lines = [
        f"cwd: {cwd}",
        f"os: {os_name} ({platform.machine()})",
        f"shell: {shell} (commands run in bash -lc)",
        f"date: {time.strftime('%Y-%m-%d')}",
    ]
    root = git_root(cwd)
    if root:
        lines.append(f"git repository: {root}")
    return "\n".join(lines)


def cli_command() -> str:
    """How a command the model runs reaches this MyHand: `myhand` when on PATH from this install."""
    found = shutil.which("myhand")
    if found and Path(found).resolve().parent == Path(sys.executable).resolve().parent:
        return "myhand"
    if getattr(sys, "frozen", False):
        return shlex.quote(sys.executable)
    return f"{shlex.quote(sys.executable)} -m myhand"


def _tag(path: Path, text: str, tag: str) -> str:
    if len(text) > MAX_FILE_CHARS:
        text = text[:MAX_FILE_CHARS] + f"\n…[truncated; full file: {path}]"
    return f'<{tag} path="{path}">\n{text.strip()}\n</{tag}>'


def context_block(
    cwd: Path,
    *,
    project: bool,
    mcp_names: list[str] | None = None,
    own_command: str | None = None,
) -> str:
    """Environment, personal instructions, trusted project instructions, skills and MCP server names."""
    parts: list[str] = [f"<environment>\n{environment(cwd)}\n</environment>"]
    mine = user_instructions()
    if mine:
        parts.append(_tag(mine, mine.read_text(encoding="utf-8", errors="replace"), "user_instructions"))
    if project:
        for path in project_instructions(cwd):
            parts.append(_tag(path, path.read_text(encoding="utf-8", errors="replace"), "project_instructions"))
    from . import skills

    skill_note = skills.note(skills.skills(cwd, project=project))
    if skill_note:
        parts.append(skill_note)
    if mcp_names:
        from . import mcp

        parts.append(mcp.note(mcp_names, own_command or cli_command()))
    return "<context>\n" + "\n".join(parts) + "\n</context>\n\n"


def server_names() -> list[str]:
    """Configured MCP server names from the user's settings."""
    from . import mcp

    return list(mcp.servers(load_settings()))

"""Read-only file previews and native file actions for linked paths."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .runtime.safepath import OutsideRoot, check_within
from .workbench import WorkbenchError

TEXT_MAX = 2 * 1024 * 1024
IMAGE_MAX = 4 * 1024 * 1024
DOWNLOAD_MAX = 64 * 1024 * 1024
HTML_FILES = {".html", ".htm", ".svg"}
IMAGE_MIMES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp"}


def boundaries(session: Path, workdir: Path | None = None) -> list[Path]:
    roots = [session.resolve(), Path(tempfile.gettempdir()).resolve()]
    if workdir is not None:
        roots.append(workdir.resolve())
    return roots


def linked_file(session: Path, rel: str, *, workdir: Path | None = None) -> Path:
    """Resolve a path linked from a message, keeping it inside permitted boundaries."""
    given = Path(str(rel or "")).expanduser()
    if not str(rel or ""):
        raise WorkbenchError(400, "path required")
    candidate = given if given.is_absolute() else (workdir or session) / given
    for root in boundaries(session, workdir):
        try:
            return check_within(root, candidate.resolve())
        except (OutsideRoot, OSError):
            continue
    raise WorkbenchError(400, "path outside allowed directories")


def linked_file_info(path: Path) -> dict[str, Any]:
    try:
        st = path.stat()
    except OSError:
        raise WorkbenchError(404, "file not found") from None
    return {"name": path.name, "size": st.st_size, "mtime": st.st_mtime,
            "extension": path.suffix.lower()}


def file_preview(path: Path) -> dict[str, Any]:
    """Describe a read-only preview; content is included only for text/images."""
    info = linked_file_info(path)
    ext = info["extension"]
    if ext in IMAGE_MIMES:
        if info["size"] > IMAGE_MAX:
            return {**info, "kind": "error", "reason": "图片超过 4 MB，请使用原生方式打开"}
        return {**info, "kind": "image", "mime": IMAGE_MIMES[ext]}
    if ext == ".pdf":
        return {**info, "kind": "pdf"}
    if ext in HTML_FILES:
        return {**info, "kind": "html"}
    if info["size"] > TEXT_MAX:
        return {**info, "kind": "error", "reason": "文本超过 2 MB，请使用原生方式打开"}
    try:
        raw = path.read_bytes()
    except OSError:
        raise WorkbenchError(404, "file could not be read") from None
    if b"\x00" in raw[:8192]:
        return {**info, "kind": "error", "reason": "二进制文件无法在侧栏预览"}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {**info, "kind": "error", "reason": "非 UTF-8 文本，请使用原生方式打开"}
    return {**info, "kind": "text", "content": text}


def _open_with_default(path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def _reveal(path: Path) -> None:
    if sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", str(path)])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent)])


def file_action(path: Path, action: str, *, editor: str = "code", browser_url: str = "") -> None:
    if action == "copy-path":
        return
    if action == "default":
        _open_with_default(path)
    elif action == "reveal":
        _reveal(path)
    elif action == "editor":
        cmd = shutil.which(editor)
        if not cmd:
            raise WorkbenchError(400, f"editor not found: {editor}")
        subprocess.Popen([cmd, str(path)])
    elif action == "browser":
        if not browser_url or not path.suffix.lower() in HTML_FILES:
            raise WorkbenchError(400, "no sandboxed preview for this file")
    else:
        raise WorkbenchError(400, "unsupported file action")

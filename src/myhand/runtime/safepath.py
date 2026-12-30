"""Keep writes and cleanup inside their root: no traversal, no following links."""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path


class OutsideRoot(OSError):
    """The path is not, without following links, a real entry under its root."""


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0))


def check_within(root: Path, path: Path, *, allow_root: bool = False) -> Path:
    """*path* when it lies under *root* through real directories only; the final name is not followed."""
    given = Path(os.path.abspath(root))
    try:
        relative = Path(os.path.abspath(path)).relative_to(given)
    except ValueError:
        raise OutsideRoot(f"{path} is outside {root}") from None
    if not relative.parts and not allow_root:
        raise OutsideRoot(f"{path} is the root itself")
    if any(part in ("..", "") for part in relative.parts):
        raise OutsideRoot(f"{path} is not a plain path under {root}")
    real = Path(os.path.realpath(given))
    if not real.is_dir():
        raise OutsideRoot(f"{real} is not a directory")
    current = real
    for part in relative.parts[:-1]:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            break
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise OutsideRoot(f"{current} is a link or not a directory")
    return real.joinpath(*relative.parts)


def make_parents(root: Path, path: Path) -> None:
    """Create missing folders above *path*, below *root*, refusing any link on the way."""
    path = check_within(root, path)
    real = Path(os.path.realpath(root))
    current = real
    for part in path.relative_to(real).parts[:-1]:
        current = current / part
        try:
            os.mkdir(current)
        except FileExistsError:
            info = os.lstat(current)
            if _is_link(info) or not stat.S_ISDIR(info.st_mode):
                raise OutsideRoot(f"{current} is a link or not a directory") from None


def write_bytes(root: Path, path: Path, data: bytes) -> None:
    """Write *path* under *root* as a new regular file; a link in its place is replaced, not written through."""
    make_parents(root, path)
    path = check_within(root, path)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    if info is not None and (_is_link(info) or not stat.S_ISREG(info.st_mode)):
        remove(root, path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o666)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def remove(root: Path, path: Path) -> None:
    """Remove *path* (file, link or tree) when allowed; a link itself is removed, never its target."""
    path = check_within(root, path)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode) and _is_link(info):
        os.rmdir(path)
    elif stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)

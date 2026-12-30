"""Offline tests for path containment: no traversal out of root, no following links."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from myhand.runtime.safepath import OutsideRoot, check_within, make_parents, remove, write_bytes


def test_write_make_parents_and_remove_inside_root(tmp_path):
    root = tmp_path / "managed"
    root.mkdir()
    target = root / "a" / "b" / "note.txt"

    write_bytes(root, target, b"hello")
    assert target.read_bytes() == b"hello"
    make_parents(root, root / "a" / "c" / "d")
    assert (root / "a" / "c").is_dir()
    assert not (root / "a" / "c" / "d").exists()

    remove(root, target)
    assert not target.exists()
    assert (root / "a" / "c").is_dir()
    remove(root, root / "a")
    assert not (root / "a").exists()


def test_check_within_rejects_traversal_outside_and_root(tmp_path):
    root = tmp_path / "managed"
    root.mkdir()
    (tmp_path / "secret.txt").write_text("keep", encoding="utf-8")

    with pytest.raises(OutsideRoot):
        check_within(root, root / ".." / "secret.txt")
    with pytest.raises(OutsideRoot):
        check_within(root, tmp_path / "secret.txt")
    with pytest.raises(OutsideRoot):
        check_within(root, root)
    assert check_within(root, root, allow_root=True) == Path(os.path.realpath(root))


def test_check_within_refuses_link_or_reparse_point_in_parent(tmp_path, monkeypatch):
    root = tmp_path / "managed"
    root.mkdir()
    real_lstat = os.lstat

    def fake_lstat(path, *args, **kwargs):
        if not isinstance(path, int) and Path(path) == root / "sub":
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_reparse_tag=0xA000000C)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", fake_lstat)
    with pytest.raises(OutsideRoot):
        check_within(root, root / "sub" / "file.txt")
    with pytest.raises(OutsideRoot):
        make_parents(root, root / "sub" / "file.txt")


def test_remove_does_not_follow_a_final_symlink(tmp_path):
    root = tmp_path / "managed"
    root.mkdir()
    target = tmp_path / "outside.txt"
    target.write_text("do not delete", encoding="utf-8")
    link = root / "link.txt"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks require developer mode on this Windows host")

    remove(root, link)
    assert not link.is_symlink()
    assert target.read_text(encoding="utf-8") == "do not delete"


def test_write_bytes_replaces_a_final_symlink_instead_of_writing_through(tmp_path):
    root = tmp_path / "managed"
    root.mkdir()
    target = tmp_path / "outside.txt"
    target.write_text("untouched", encoding="utf-8")
    link = root / "link.txt"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks require developer mode on this Windows host")

    write_bytes(root, link, b"new")
    assert link.read_bytes() == b"new"
    assert not link.is_symlink()
    assert target.read_text(encoding="utf-8") == "untouched"

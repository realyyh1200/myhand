"""Offline tests for git-backed per-turn snapshots and conversation+file rewind."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fakes import FakeModelServer, text_response, tool_call_response
from myhand.control import Controller
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider
from myhand.runtime.snapshots import SnapshotConflict, SnapshotStore, store_for

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required for snapshots")


def make_controller(server: FakeModelServer, tmp_path: Any, workdir: Path | None = None) -> Controller:
    provider = ChatCompletionsProvider(server.url, "fake-model", max_retries=0)
    agent = Agent(tmp_path / "session", provider, workdir=workdir or tmp_path / "work")
    return Controller(agent)


def test_turn_snapshots_restore_files_and_delete_new_files(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("v1", encoding="utf-8")
    command = f"echo dirty > '{work.as_posix()}/a.txt'; echo fresh > '{work.as_posix()}/b.txt'"
    server = FakeModelServer([tool_call_response("echo hi"), tool_call_response(command), text_response("done")])
    try:
        ctrl = make_controller(server, tmp_path, work)
        assert ctrl.send("task")[0] == "done"
        assert (work / "a.txt").read_text(encoding="utf-8").strip() == "dirty"
        assert (work / "b.txt").exists()
        assert ctrl.agent.snapshots.available_turns() == [1, 2, 3]

        removed = ctrl.rewind(1, "both")

        assert removed == 5
        assert (work / "a.txt").read_text(encoding="utf-8") == "v1"
        assert not (work / "b.txt").exists()
        assert ctrl.last_restore is not None
        assert ctrl.last_restore["snapshot_turn"] == 1
        assert ctrl.last_restore["removed"] == 1
        assert ctrl.agent.meta["turn"] == 1
        assert len(json.loads(ctrl.agent.transcript_path.read_text(encoding="utf-8"))) == 4
    finally:
        server.close()


def test_conversation_only_rewind_leaves_files_untouched(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("v1", encoding="utf-8")
    command = f"echo dirty > '{work.as_posix()}/a.txt'"
    server = FakeModelServer([tool_call_response("echo hi"), tool_call_response(command), text_response("done")])
    try:
        ctrl = make_controller(server, tmp_path, work)
        assert ctrl.send("task")[0] == "done"
        assert ctrl.rewind(1) == 5
        assert (work / "a.txt").read_text(encoding="utf-8").strip() == "dirty"
        assert ctrl.last_restore is None
    finally:
        server.close()


def test_snapshot_honours_gitignore_and_skips_large_and_cache(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("v1", encoding="utf-8")
    (work / ".gitignore").write_text("ignored-v1\nignored.tmp\n", encoding="utf-8")
    (work / "ignored.tmp").write_text("tmp-v1", encoding="utf-8")
    (work / "big.bin").write_bytes(b"X" * (1024 * 1024 + 10))
    (work / ".venv").mkdir()
    (work / ".venv" / "lib.py").write_text("venv-v1", encoding="utf-8")

    cmd = (
        f"echo dirty > '{work.as_posix()}/a.txt'; "
        f"echo dirty > '{work.as_posix()}/ignored.tmp'; "
        f"echo dirty > '{work.as_posix()}/.venv/lib.py'; "
        f"echo dirty > '{work.as_posix()}/big.bin'"
    )
    server = FakeModelServer([tool_call_response("echo hi"), tool_call_response(cmd), text_response("done")])
    try:
        ctrl = make_controller(server, tmp_path, work)
        assert ctrl.send("task")[0] == "done"
        assert ctrl.rewind(1, "both") == 5

        assert (work / "a.txt").read_text(encoding="utf-8") == "v1"
        assert (work / ".gitignore").read_text(encoding="utf-8") == "ignored-v1\nignored.tmp\n"
        # .gitignore'd files and excluded directories are never snapshotted or restored.
        assert (work / "ignored.tmp").read_text(encoding="utf-8") == "dirty\n"
        assert (work / ".venv" / "lib.py").read_text(encoding="utf-8") == "dirty\n"
        assert (work / "big.bin").read_text(encoding="utf-8") == "dirty\n"
    finally:
        server.close()


def test_snapshot_refuses_unsafe_restore_targets(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("original", encoding="utf-8")
    (work / "link.txt").write_text("link-body", encoding="utf-8")
    store = SnapshotStore(work, tmp_path / "session" / ".state")

    real_is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: real_is_symlink(self) or self.name == "link.txt")

    assert store._safe_target("a.txt") is True
    assert store._safe_target("link.txt") is False
    assert store._safe_target("../outside.txt") is False
    assert store._safe_target(".git/config") is False


def test_restore_prunes_empty_directories_and_rewinds_to_zero(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("v1", encoding="utf-8")
    cmd = f"mkdir -p '{work.as_posix()}/sub/deep'; echo x > '{work.as_posix()}/sub/deep/new.txt'"
    server = FakeModelServer([tool_call_response("echo hi"), tool_call_response(cmd), text_response("done")])
    try:
        ctrl = make_controller(server, tmp_path, work)
        assert ctrl.send("task")[0] == "done"
        assert (work / "sub" / "deep" / "new.txt").exists()

        assert ctrl.rewind(0, "both") == 8
        assert not (work / "sub").exists()
        assert (work / "a.txt").read_text(encoding="utf-8") == "v1"
        assert ctrl.agent.meta["turn"] == 0
    finally:
        server.close()


def test_both_rewind_requires_snapshots(tmp_path):
    server = FakeModelServer([text_response("done")])
    try:
        ctrl = make_controller(server, tmp_path)
        ctrl.agent.snapshots = None
        ctrl.agent.workdir = None
        assert ctrl.send("task")[0] == "done"
        try:
            ctrl.rewind(1, "both")
        except ValueError:
            pass
        else:
            raise AssertionError("expected ValueError when snapshots are disabled")
    finally:
        server.close()


def test_private_repo_does_not_touch_project_git_and_borrows_objects(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("v1", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    subprocess.run(["git", "add", "a.txt"], cwd=work, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"],
        cwd=work, check=True,
    )
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout

    cmd = f"echo dirty > '{work.as_posix()}/a.txt'"
    server = FakeModelServer([tool_call_response("echo hi"), tool_call_response(cmd), text_response("done")])
    try:
        ctrl = make_controller(server, tmp_path, work)
        assert ctrl.send("task")[0] == "done"
        assert ctrl.rewind(1, "both") == 5
        assert (work / "a.txt").read_text(encoding="utf-8") == "v1"

        after = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
        ).stdout
        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=work, capture_output=True, text=True, check=True
        ).stdout
        assert after == head and status == ""
        alternates = store_for(work) / "objects" / "info" / "alternates"
        assert alternates.is_file()
        assert str(work / ".git" / "objects") in alternates.read_text(encoding="utf-8")
    finally:
        server.close()


def test_same_content_is_not_duplicated_across_turns(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("v1", encoding="utf-8")
    (work / "b.txt").write_text("unchanged", encoding="utf-8")
    cmd = f"echo v2 > '{work.as_posix()}/a.txt'"
    server = FakeModelServer([tool_call_response(cmd), tool_call_response(cmd), text_response("done")])
    try:
        ctrl = make_controller(server, tmp_path, work)
        assert ctrl.send("task")[0] == "done"
        objects = list((store_for(work) / "objects").rglob("*"))
        oids = [p.parent.name + p.name for p in objects if p.is_file() and len(p.parent.name) == 2]
        git_dir = store_for(work)
        types = subprocess.run(
            ["git", f"--git-dir={git_dir}", "cat-file", "--batch-check=%(objecttype)"],
            input="\n".join(oids) + "\n",
            capture_output=True, text=True, check=True,
        ).stdout.split()
        blobs = [oid for oid, kind in zip(oids, types) if kind == "blob"]
        # a.txt(v1), a.txt(v2), b.txt(unchanged): 3 distinct blobs, not one per turn/file.
        assert len(blobs) == 3
    finally:
        server.close()


def test_conflicting_user_edit_aborts_restore(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
    cmd = f"echo -e 'line1\\nCHANGED\\nline3' > '{work.as_posix()}/a.txt'"
    server = FakeModelServer([tool_call_response("echo hi"), tool_call_response(cmd), text_response("done")])
    try:
        ctrl = make_controller(server, tmp_path, work)
        assert ctrl.send("task")[0] == "done"
        # The user edits the same line the agent changed.
        (work / "a.txt").write_text("line1\nUSER\nline3\n", encoding="utf-8")
        with pytest.raises(SnapshotConflict):
            ctrl.rewind(1, "both")
        assert (work / "a.txt").read_text(encoding="utf-8") == "line1\nUSER\nline3\n"
    finally:
        server.close()


def test_tools_gate_blocks_bash_until_snapshot_ready(tmp_path, monkeypatch):
    import threading
    import time

    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("v1", encoding="utf-8")
    cmd = f"echo dirty > '{work.as_posix()}/a.txt'"
    server = FakeModelServer([tool_call_response("echo hi"), tool_call_response(cmd), text_response("done")])
    try:
        ctrl = make_controller(server, tmp_path, work)
        gate = threading.Event()
        monkeypatch.setattr(ctrl.agent.snapshots, "checkpoint_async", lambda *a, **kw: gate)
        thread = ctrl.send_async("task")
        try:
            for _ in range(50):
                if ctrl.agent.meta["bash_calls"] > 0:
                    break
                time.sleep(0.05)
            assert ctrl.agent.meta["bash_calls"] == 0
        finally:
            gate.set()
        thread.join(timeout=10)
        assert not thread.is_alive()
    finally:
        server.close()

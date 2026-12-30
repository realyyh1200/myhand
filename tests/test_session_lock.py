"""Offline tests for the cross-process session lock."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from myhand.runtime.agent import Agent
from myhand.runtime.osutil import SessionLocked, SessionLock

SRC = str(Path(__file__).resolve().parents[1] / "src")

CHILD_HOLD = """
import sys
sys.path.insert(0, sys.argv[2])
from myhand.runtime.osutil import SessionLock
lock = SessionLock(sys.argv[1])
assert lock.acquire()
print("locked", flush=True)
sys.stdin.readline()
lock.release()
"""

CHILD_AGENT = """
import sys, time
sys.path.insert(0, sys.argv[2])
from myhand.runtime.agent import Agent

class SlowProvider:
    def send(self, system, items, tools, listener=None, cancel_check=None):
        print("in_call", flush=True)
        time.sleep(1.5)
        return {"assistant": {"role": "assistant", "content": "child done"}, "usage": {}}

Agent(sys.argv[1], SlowProvider()).run("task")
"""


def test_session_lock_blocks_another_process(tmp_path):
    lock_path = tmp_path / ".state" / "session.lock"
    proc = subprocess.Popen(
        [sys.executable, "-c", CHILD_HOLD, str(lock_path), SRC],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "locked"
        assert SessionLock(lock_path).acquire() is False
    finally:
        assert proc.stdin is not None
        proc.stdin.write("go\n")
        proc.stdin.flush()
    assert proc.wait(timeout=10) == 0

    acquired = SessionLock(lock_path)
    assert acquired.acquire() is True
    acquired.release()


def test_agent_run_holds_lock_across_processes(tmp_path):
    session = tmp_path / "session"
    proc = subprocess.Popen(
        [sys.executable, "-c", CHILD_AGENT, str(session), SRC],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "in_call"
        assert SessionLock(session / ".state" / "session.lock").acquire() is False

        class LocalProvider:
            def send(self, system, items, tools, listener=None, cancel_check=None):
                raise AssertionError("second process must not call the model")

        with pytest.raises(SessionLocked):
            Agent(session, LocalProvider()).run("task")
    finally:
        assert proc.wait(timeout=15) == 0

    acquired = SessionLock(session / ".state" / "session.lock")
    assert acquired.acquire() is True
    acquired.release()


def test_sequential_runs_in_one_process_release_lock(tmp_path):
    class EchoProvider:
        def send(self, system, items, tools, listener=None, cancel_check=None):
            return {"assistant": {"role": "assistant", "content": "ok"}, "usage": {}}

    session = tmp_path / "session"
    agent = Agent(session, EchoProvider())
    assert agent.run("first")[0] == "done"
    assert Agent(session, EchoProvider()).run("second")[0] == "done"
    acquired = SessionLock(session / ".state" / "session.lock")
    assert acquired.acquire() is True
    acquired.release()

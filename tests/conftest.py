"""Shared fixtures: keep private snapshot repositories out of the user's real home."""

from __future__ import annotations

import shutil
import tempfile

import pytest


@pytest.fixture(autouse=True)
def isolated_myhand_home(monkeypatch):
    # Must live outside tmp_path: tests often use tmp_path itself as workdir.
    home = tempfile.mkdtemp(prefix="myhand-home-")
    monkeypatch.setenv("MYHAND_HOME", home)
    try:
        yield home
    finally:
        shutil.rmtree(home, ignore_errors=True)

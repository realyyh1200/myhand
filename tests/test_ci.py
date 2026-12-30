"""Offline tests for the deterministic CI shard script and workflow contract."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github" / "scripts"))
import ci  # noqa: E402


def test_shard_partition_is_deterministic_and_complete():
    ids = [f"tests/test_{i}.py::test_{j}" for i in range(5) for j in range(9)]
    groups = [ci.shard(ids, 3, index) for index in range(3)]

    assert sorted(node for group in groups for node in group) == sorted(ids)
    assert all(set(a).isdisjoint(b) for i, a in enumerate(groups) for b in groups[i + 1 :])
    assert ci.shard(ids, 3, 0) == groups[0]
    with pytest.raises(ValueError):
        ci.shard(ids, 3, 3)


def test_ci_shards_cli_covers_every_collected_test_exactly_once():
    runner = [sys.executable, "-m", "pytest", "-q"]
    expected = set(ci.collect_node_ids(runner))
    assert expected

    listed: list[str] = []
    for index in range(3):
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / ".github" / "scripts" / "ci.py"),
                "shards",
                "--shards",
                "3",
                "--index",
                str(index),
                "--list",
                "--",
                *runner,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        listed.extend(line for line in proc.stdout.splitlines() if "::" in line)

    assert set(listed) == expected
    assert len(listed) == len(expected)


def test_ci_workflow_declares_required_checks():
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "pyflakes src tests .github/scripts" in workflow
    assert "shards --shards 3" in workflow
    assert "uv build --wheel" in workflow
    assert "src/myhand/runtime" in workflow


def test_readme_and_gitignore_contract():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "## 快速开始" in readme and "## 配置教程" in readme
    assert "max_cost_usd" in readme and "MYHAND_API_KEY" in readme
    assert (ROOT / "config.example.json").is_file()
    ignores = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/docs/" in ignores
    for pattern in ("config.json", "myhand.json", ".env", ".myhand/", "*.key", "*.pem", "auth.json", "web.json"):
        assert pattern in ignores

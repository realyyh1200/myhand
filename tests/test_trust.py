"""Offline tests for trusted folders, project instructions and first-message context."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fakes import FakeModelServer, text_response
from myhand import trust
from myhand.runtime.agent import Agent
from myhand.runtime.providers import ChatCompletionsProvider
from myhand.settings import settings_path


def test_untrusted_folder_omits_project_instructions(tmp_path):
    (tmp_path / "AGENTS.md").write_text("PROJECT_SECRET_RULE", encoding="utf-8")
    assert trust.trust(tmp_path) is None
    assert trust.has_project_files(tmp_path) is True
    assert "PROJECT_SECRET_RULE" not in trust.context_block(tmp_path, project=False)
    assert "PROJECT_SECRET_RULE" in trust.context_block(tmp_path, project=True)


def test_trust_is_recorded_per_repository_and_shared_with_subfolders(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "AGENTS.md").write_text("ROOT_RULE", encoding="utf-8")
    sub = repo / "src" / "pkg"
    sub.mkdir(parents=True)
    (sub / "AGENTS.md").write_text("SUB_RULE", encoding="utf-8")

    assert trust.project_key(sub) == trust.project_key(repo)
    assert trust.trust(sub) is None
    trust.set_trust(sub, True)
    assert trust.trust(repo) is True
    block = trust.context_block(sub, project=True)
    assert block.index("ROOT_RULE") < block.index("SUB_RULE")

    trust.set_trust(repo, False)
    assert trust.trust(sub) is False


def test_user_instructions_always_load_but_project_instructions_do_not(tmp_path):
    home = settings_path().parent
    (home / "AGENTS.md").write_text("USER_RULE", encoding="utf-8")
    project = tmp_path / "proj"
    project.mkdir()
    (project / "CLAUDE.md").write_text("PROJECT_RULE", encoding="utf-8")

    block = trust.context_block(project, project=False)
    assert "USER_RULE" in block and "PROJECT_RULE" not in block
    assert trust.context_block(project, project=True).count("PROJECT_RULE") == 1


def test_no_context_files_only_sends_environment(tmp_path):
    block = trust.context_block(tmp_path, project=True)
    assert "<environment>" in block and f"cwd: {tmp_path}" in block
    assert "os: " in block and "shell: " in block and "date: " in block
    assert "<user_instructions" not in block and "<project_instructions" not in block
    assert "<skills>" not in block and "<mcp_servers>" not in block


def test_environment_block_includes_git_root(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    block = trust.context_block(repo, project=True)
    assert f"git repository: {repo.resolve()}" in block
    assert "commands run in bash -lc" in block


def test_cli_command_falls_back_to_module_invocation(monkeypatch):
    monkeypatch.setattr(trust.shutil, "which", lambda _name: None)
    command = trust.cli_command()
    assert command.endswith("-m myhand")
    assert " -m myhand mcp tools" in trust.context_block(
        Path.cwd(), project=False, mcp_names=["local"]
    )


def test_damaged_settings_never_treated_as_trusted(tmp_path):
    settings_path().write_text("{broken", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("PROJECT_RULE", encoding="utf-8")
    assert trust.trust(tmp_path) is None
    assert settings_path().read_text(encoding="utf-8") == "{broken"


def test_context_prefix_only_goes_into_first_message(tmp_path):
    server = FakeModelServer([text_response("ok"), text_response("ok2")])
    try:
        provider = ChatCompletionsProvider(server.url, "fake-model", max_retries=0)
        session = tmp_path / "sess"
        agent = Agent(session, provider, context_prefix="<context>TRUSTED</context>\n\n")
        status, _ = agent.run("first task")
        assert status == "done"
        agent.run("second task")
        items = json.loads((session / "transcript.json").read_text(encoding="utf-8"))
        users = [str(i["content"]) for i in items if i["role"] == "user"]
        assert len(users) == 2
        assert users[0].startswith("<context>TRUSTED</context>\n\nfirst task")
        assert users[1] == "second task"
    finally:
        server.close()

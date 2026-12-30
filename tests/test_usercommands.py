"""Offline tests for slash commands and skills invocation."""

from __future__ import annotations

import io
import json
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

from fakes import FakeModelServer, text_response
from myhand import trust, usercommands
from myhand.cli import HARNESS_COMMANDS, main
from myhand.config import CONFIG_ENV, load_config
from myhand.server import make_server


@pytest.fixture
def clean_env(monkeypatch):
    for name in (CONFIG_ENV, "MYHAND_BASE_URL", "MYHAND_MODEL", "MYHAND_API_KEY", "MYHAND_SESSION_DIR"):
        monkeypatch.delenv(name, raising=False)


def _skill(root: Path, name: str, description: str) -> Path:
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "SKILL.md"
    path.write_text(f"---\nname: {name}\ndescription: {description}\n---\n\nSKILL BODY\n", encoding="utf-8")
    return path


def _command(root: Path, name: str, body: str, description: str | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{name}.md"
    header = f"---\ndescription: {description}\n---\n\n" if description else ""
    path.write_text(header + body, encoding="utf-8")
    return path


def test_builtin_commands_and_arguments(tmp_path):
    review = usercommands.expand(tmp_path, "/review 聚焦安全", project=False)
    assert review is not None and "git diff" in review and "聚焦安全" in review
    assert "不要修改任何文件" in usercommands.expand(tmp_path, "/review", project=False)
    assert "AGENTS.md" in usercommands.expand(tmp_path, "/init 加测试说明", project=False)


def test_skill_by_slash_and_inline_names(tmp_path, isolated_myhand_home):
    skill = _skill(tmp_path / ".agents" / "skills", "audit", "audit changed files")
    expanded = usercommands.expand(tmp_path, "/audit 查安全", project=True)
    assert expanded == f"Use the `audit` skill: read {skill} first and follow it.\n\n查安全"
    inline = usercommands.expand_inline(tmp_path, "请用 /audit 看一下刚才的改动", project=True)
    assert f"Use the `audit` skill: read {skill} first" in inline
    assert "请用 /audit 看一下刚才的改动" in inline
    code = "代码里写了 `/audit` 和 /other"
    assert usercommands.expand_inline(tmp_path, code, project=True) == code
    assert usercommands.expand(tmp_path, "/nope", project=True) is None


def test_md_commands_precedence_frontmatter_and_taken(tmp_path, isolated_myhand_home):
    home = Path(isolated_myhand_home)
    _command(home / "commands", "check", "USER CHECK\n\n$ARGUMENTS", "user check")
    project = _command(tmp_path / ".myhand" / "commands", "check", "PROJECT CHECK\n\n$ARGUMENTS", "project check")
    _command(tmp_path / ".myhand" / "commands", "help", "SHOULD NOT OVERRIDE")

    available = {c["name"]: c for c in usercommands.available(tmp_path, True, HARNESS_COMMANDS, home)}
    assert available["check"]["description"] == "project check"
    assert "help" not in available
    assert usercommands.expand(tmp_path, "/check 参数", True, HARNESS_COMMANDS, home) == "PROJECT CHECK\n\n参数"
    assert all(c["name"] != "check" for c in usercommands.available(tmp_path, True, {"check"}, home))
    assert project.is_file()


def test_untrusted_folder_excludes_project_commands_and_skills(tmp_path, isolated_myhand_home):
    home = Path(isolated_myhand_home)
    _command(home / "commands", "mine", "user command")
    _command(tmp_path / ".myhand" / "commands", "proj", "project command")
    _skill(tmp_path / ".agents" / "skills", "localskill", "project skill")

    trusted = {c["name"] for c in usercommands.available(tmp_path, True, (), home)}
    untrusted = {c["name"] for c in usercommands.available(tmp_path, False, (), home)}
    assert {"mine", "proj", "localskill"} <= trusted
    assert "mine" in untrusted and "proj" not in untrusted and "localskill" not in untrusted


def test_cli_headless_and_repl_slash_commands(tmp_path, clean_env, monkeypatch, capsys, scripted_repl):
    monkeypatch.chdir(tmp_path)
    trust.set_trust(tmp_path, True)
    skill = _skill(tmp_path / ".agents" / "skills", "audit", "audit changed files")
    cfg_path = tmp_path / "config.json"
    server = FakeModelServer([text_response("ok"), text_response("repl ok")])
    try:
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
        assert main(["-p", "/audit 查安全", "--config", str(cfg_path), "--session", str(tmp_path / "s1")]) == 0
        first = "\n".join(str(m.get("content") or "") for m in server.requests[0]["messages"])
        assert f"Use the `audit` skill: read {skill} first" in first and "查安全" in first

        assert main(["-p", "/nope", "--config", str(cfg_path), "--session", str(tmp_path / "s2")]) == 2
        assert len(server.requests) == 1 and "no command /nope" in capsys.readouterr().err

        monkeypatch.setattr(sys, "stdin", io.StringIO("/help\n/audit 查安全\n/nope\n/exit\n"))
        assert scripted_repl(["--config", str(cfg_path), "--session", str(tmp_path / "s3")]) == 0
        captured = capsys.readouterr()
        assert "/audit" in captured.err and "No command /nope" in captured.err
        assert len(server.requests) == 2
        second = "\n".join(str(m.get("content") or "") for m in server.requests[1]["messages"])
        assert f"Use the `audit` skill: read {skill} first" in second and "查安全" in second
    finally:
        server.close()


def test_web_send_expands_slash_commands(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    skill = _skill(tmp_path / ".agents" / "skills", "audit", "audit changed files")
    trust.set_trust(tmp_path, True)
    model = FakeModelServer([text_response("done")])
    cfg = load_config(None, {"base_url": model.url, "model": "fake-model", "max_retries": 0}, environ={})
    httpd, token, _url = make_server(tmp_path, 0, cfg)
    base = f"http://127.0.0.1:{httpd.server_port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def request(path: str, method: str = "GET", body=None):
        url = f"{base}{path}{'&' if '?' in path else '?'}token={token}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data,
                                     headers={"Content-Type": "application/json"} if data else {},
                                     method=method)
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read().decode("utf-8")

    try:
        sid = json.loads(request("/api/sessions"))["sessions"][0]["id"]
        assert request("/api/send", "POST", {"session": sid, "text": "/audit 查安全"})
        with urllib.request.urlopen(f"{base}/events?session={sid}&token={token}", timeout=15) as resp:
            while True:
                line = resp.readline().decode("utf-8")
                if not line:
                    break
                if line.startswith("data: ") and json.loads(line[6:]).get("type") == "finished":
                    break
        first = "\n".join(str(m.get("content") or "") for m in model.requests[0]["messages"])
        assert f"Use the `audit` skill: read {skill} first" in first and "查安全" in first

        assert request("/api/send", "POST", {"session": sid, "text": "/nope"})
        finished = []
        with urllib.request.urlopen(f"{base}/events?session={sid}&token={token}", timeout=15) as resp:
            while len(finished) < 2:
                line = resp.readline().decode("utf-8")
                if not line:
                    break
                if line.startswith("data: "):
                    event = json.loads(line[6:])
                    if event.get("type") == "finished":
                        finished.append(event["data"])
        assert finished[-1]["status"] == "error"
        assert "no command /nope" in finished[-1]["reply"]
        assert len(model.requests) == 1
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        model.close()

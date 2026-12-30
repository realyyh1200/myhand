"""Offline tests for Agent Skills discovery, trust gating and first-message injection."""

from __future__ import annotations

import io
import json
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

from fakes import FakeModelServer, text_response, tool_call_response
from myhand import skills as skills_module
from myhand import trust
from myhand.cli import main
from myhand.config import CONFIG_ENV, load_config
from myhand.server import make_server


@pytest.fixture
def clean_env(monkeypatch):
    for name in (CONFIG_ENV, "MYHAND_BASE_URL", "MYHAND_MODEL", "MYHAND_API_KEY", "MYHAND_SESSION_DIR"):
        monkeypatch.delenv(name, raising=False)


def _skill(root: Path, name: str, description: str, *, body: str = "SKILL BODY", extra: str = "",
           header: str | None = None) -> Path:
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    if header is None:
        header = f"---\nname: {name}\ndescription: {description}\n{extra}---\n"
    path = folder / "SKILL.md"
    path.write_text(header + "\n" + body + "\n", encoding="utf-8")
    return path


def test_parse_header_continuation_quotes_and_budget():
    meta, complete = skills_module._parse_header(iter([
        "---\n",
        "name: review\n",
        "description: first line\n",
        "  second line\n",
        'summary: "quoted value"\n',
        "---\n",
    ]))
    assert complete is True
    assert meta == {"name": "review", "description": "first line second line", "summary": "quoted value"}

    meta, complete = skills_module._parse_header(iter(["---\n", "name: x\n", "description: unclosed\n"]))
    assert complete is False and meta["name"] == "x"

    meta, complete = skills_module._parse_header(iter(["\ufeff---\n", "name: bom\n", "description: ok\n", "---\n"]))
    assert complete is True and meta["name"] == "bom"

    meta, complete = skills_module._parse_header(iter([
        "---\n", "name: big\n", "description: " + "x" * (skills_module.HEADER_BUDGET + 100),
    ]))
    assert complete is False


def test_discovery_precedence_and_disable_model_invocation(tmp_path, isolated_myhand_home):
    home = Path(isolated_myhand_home)
    cwd = tmp_path / "project"
    cwd.mkdir()
    _skill(home / "skills", "review", "user wide review", body="USER BODY")
    _skill(cwd / ".agents" / "skills", "review", "project specific review", body="PROJECT BODY")
    _skill(cwd / ".agents" / "skills", "audit", "deep audit",
           extra="disable-model-invocation: true\n")

    found = {s["name"]: s for s in skills_module.skills(cwd, project=True, home=home)}
    assert set(found) == {"review", "audit"}
    assert found["review"]["description"] == "project specific review"
    assert found["review"]["source"] == "project"
    assert found["audit"]["model_invocation"] is False

    listed = skills_module.note(list(found.values()))
    assert "project specific review" in listed
    assert str(cwd / ".agents" / "skills" / "review" / "SKILL.md") in listed
    assert "deep audit" not in listed
    assert "PROJECT BODY" not in listed

    user_only = {s["name"]: s for s in skills_module.skills(cwd, project=False, home=home)}
    assert user_only["review"]["description"] == "user wide review"


def test_trust_gate_for_skills_and_context_block(tmp_path):
    cwd = tmp_path / "proj"
    skill = _skill(cwd / ".myhand" / "skills", "alpha", "do alpha thing", body="SECRET BODY")
    assert trust.has_project_files(cwd) is True
    assert "<skills>" not in trust.context_block(cwd, project=False)
    blocked = trust.context_block(cwd, project=True)
    assert "<skills>" in blocked and str(skill) in blocked and "do alpha thing" in blocked
    assert "SECRET BODY" not in blocked


def test_skill_files_skip_symlinks(tmp_path, monkeypatch):
    root = tmp_path / ".agents" / "skills"
    link = root / "linked"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks require developer mode on this Windows host")
    assert all(s["name"] != "linked" for s in skills_module.skills(tmp_path, home=tmp_path / "home"))
    monkeypatch.setattr(Path, "is_symlink", lambda self: True)
    assert skills_module.skills(tmp_path, home=tmp_path / "home") == []


def test_cli_skills_command_and_first_message(tmp_path, clean_env, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    skill = _skill(tmp_path / ".agents" / "skills", "review", "review current diff", body="SKILL INSTRUCTIONS")
    cfg_path = tmp_path / "config.json"

    assert main(["skills"]) == 0
    out = capsys.readouterr().out
    assert "review" not in out and "not trusted" in out

    trust.set_trust(tmp_path, True)
    assert main(["skills"]) == 0
    out = capsys.readouterr().out
    assert "review" in out and "review current diff" in out and str(skill) in out
    assert "not trusted" not in out

    server = FakeModelServer([
        tool_call_response(f"cat '{skill.as_posix()}'"),
        text_response("done"),
    ])
    try:
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
        assert main(["-p", "run review", "--config", str(cfg_path), "--session", str(tmp_path / "sess")]) == 0
        first = "\n".join(str(m.get("content") or "") for m in server.requests[0]["messages"])
        second = "\n".join(str(m.get("content") or "") for m in server.requests[1]["messages"])
        assert "<skills>" in first and str(skill) in first and "review current diff" in first
        assert "SKILL INSTRUCTIONS" not in first
        assert "SKILL INSTRUCTIONS" in second
    finally:
        server.close()


def test_interactive_trust_prompt_triggers_on_project_skills(
    tmp_path, clean_env, monkeypatch, capsys, scripted_repl
):
    monkeypatch.chdir(tmp_path)
    _skill(tmp_path / ".agents" / "skills", "alpha", "alpha skill")
    cfg_path = tmp_path / "config.json"
    server = FakeModelServer([text_response("ok")])
    try:
        cfg_path.write_text(json.dumps({"base_url": server.url, "model": "fake-model"}), encoding="utf-8")
        monkeypatch.setattr(sys, "stdin", io.StringIO("y\ntask\n/exit\n"))
        rc = scripted_repl(["--config", str(cfg_path), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()

        assert rc == 0 and "是否信任" in captured.err
        assert "alpha skill" in json.dumps(server.requests[0]["messages"])
    finally:
        server.close()


def test_web_first_message_includes_skills(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    skill = _skill(tmp_path / ".agents" / "skills", "review", "web review skill")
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
        assert request("/api/send", "POST", {"session": sid, "text": "run review"})
        with urllib.request.urlopen(f"{base}/events?session={sid}&token={token}", timeout=15) as resp:
            while True:
                line = resp.readline().decode("utf-8")
                if not line:
                    break
                if line.startswith("data: ") and json.loads(line[6:]).get("type") == "finished":
                    break
        first = "\n".join(str(m.get("content") or "") for m in model.requests[0]["messages"])
        assert "<skills>" in first and str(skill) in first
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        model.close()

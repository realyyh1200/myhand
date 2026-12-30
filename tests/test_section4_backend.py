"""Offline tests for the non-UI half of section 4: CLI, trace requests, stats, MCP, REPL."""

from __future__ import annotations

import io
import json
import os
import socket
import sys
import time
from pathlib import Path

import pytest

from fakes import FakeModelServer, text_response
from myhand import daemon, inputs, mcp, repl, stats
from myhand.cli import main
from myhand.config import CONFIG_ENV
from myhand.settings import read_settings

ENV_NAMES = (
    CONFIG_ENV, "MYHAND_BASE_URL", "MYHAND_MODEL", "MYHAND_API_KEY",
    "MYHAND_API_KEY_ENV", "MYHAND_REASONING_EFFORT", "MYHAND_SESSION_DIR",
)


@pytest.fixture
def clean_env(monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _cfg(tmp_path: Path, url: str) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"base_url": url, "model": "fake-model"}), encoding="utf-8")
    return path


def test_cli_flags_effort_api_base_and_key_env(tmp_path, clean_env, monkeypatch, capsys):
    from myhand import cli

    server = FakeModelServer([text_response("ok")])
    seen: dict = {}
    original_get = cli.get_provider

    def spy(name):
        cls = original_get(name)

        def create(*args, **kwargs):
            seen.update(kwargs.get("settings") or {})
            return cls(*args, **kwargs)

        return create

    monkeypatch.setattr(cli, "get_provider", spy)
    try:
        cfg = _cfg(tmp_path, "https://invalid.example")
        rc = main([
            "-p", "hi", "--config", str(cfg), "--session", str(tmp_path / "sess"),
            "--effort", "low", "--api-base", server.url, "--api-key-env", "MYHAND_API_KEY",
        ])
        assert rc == 0
        assert "ok" in capsys.readouterr().out
        assert seen["reasoning_effort"] == "low"
        assert len(server.requests) == 1
    finally:
        server.close()


def test_cli_api_key_env_selects_named_variable(tmp_path, clean_env, monkeypatch, capsys):
    server = FakeModelServer([text_response("ok")])
    try:
        monkeypatch.setenv("MYHAND_API_KEY", "wrong-key")
        monkeypatch.setenv("CUSTOM_MYHAND_KEY", "right-key")
        cfg = _cfg(tmp_path, server.url)
        rc = main([
            "-p", "hi", "--config", str(cfg), "--session", str(tmp_path / "sess"),
            "--api-key-env", "CUSTOM_MYHAND_KEY",
        ])
        assert rc == 0
        assert server.authorizations == ["Bearer right-key"]
    finally:
        server.close()


def test_cli_fork_branches_session_without_touching_original(tmp_path, clean_env, capsys):
    server = FakeModelServer([text_response("first"), text_response("second")])
    try:
        cfg = _cfg(tmp_path, server.url)
        original = tmp_path / "sess"
        assert main(["-p", "first", "--config", str(cfg), "--session", str(original)]) == 0
        capsys.readouterr()

        assert main([
            "--fork", "-c", "-p", "second", "--config", str(cfg), "--session", str(original)
        ]) == 0
        err = capsys.readouterr().err
        assert "Forked " in err and " into " in err
        items = json.loads((original / "transcript.json").read_text(encoding="utf-8"))
        assert sum(1 for i in items if i.get("role") == "user" and "first" in str(i.get("content"))) == 1
        branches = [
            p for p in original.parent.iterdir()
            if p.is_dir() and p != original and (p / "transcript.json").is_file()
        ]
        assert len(branches) == 1
        meta = json.loads((branches[0] / ".state" / "meta.json").read_text(encoding="utf-8"))
        assert meta.get("branch_of") == original.name
    finally:
        server.close()


def test_trace_request_reconstructs_exact_body(tmp_path, clean_env, capsys):
    server = FakeModelServer([text_response("recorded")])
    try:
        cfg = _cfg(tmp_path, server.url)
        sess = tmp_path / "sess"
        assert main(["-p", "hello", "--config", str(cfg), "--session", str(sess)]) == 0
        capsys.readouterr()
        assert main(["trace", "--request", "1", "--config", str(cfg), "--session", str(sess)]) == 0
        body = json.loads(capsys.readouterr().out)
        assert body["model"] == "fake-model"
        assert "recorded" not in json.dumps(body)  # request body, not response

        out_file = tmp_path / "req.json"
        assert main(["trace", "--request", "1", "-o", str(out_file), "--config", str(cfg), "--session", str(sess)]) == 0
        assert "Request 1 written to" in capsys.readouterr().out
        assert json.loads(out_file.read_text(encoding="utf-8")) == body

        assert main(["trace", "--request", "99", "--config", str(cfg), "--session", str(sess)]) == 1
        assert "No request 99" in capsys.readouterr().err
        assert main(["trace", "--verify", "--config", str(cfg), "--session", str(sess)]) == 0
    finally:
        server.close()


def test_stats_reads_codex_and_claude_code_external_logs(tmp_path, clean_env, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))  # not used by stats; patch Path.home below
    home = tmp_path / "home"
    codex = home / ".codex" / "sessions" / "2026" / "01"
    codex.mkdir(parents=True)
    rollout = codex / "rollout-01.jsonl"
    rollout.write_text(
        json.dumps({"type": "turn_context", "payload": {"model": "codex-model"}}) + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": 500, "cached_input_tokens": 100,
                                  "cache_write_input_tokens": 20, "output_tokens": 40}}}}) + "\n",
        encoding="utf-8",
    )
    claude = home / ".claude" / "projects" / "proj"
    claude.mkdir(parents=True)
    (claude / "chat.jsonl").write_text(
        json.dumps({"type": "assistant", "requestId": "r1", "message": {
            "id": "m1", "model": "claude-model", "usage": {
                "input_tokens": 200, "cache_read_input_tokens": 50,
                "cache_creation_input_tokens": 30, "output_tokens": 60}}}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text("{}", encoding="utf-8")
    cfg = __import__("myhand.config", fromlist=["load_config"]).load_config(cfg_file, require_key=False)
    by = stats.collect(7, tmp_path, cfg)
    assert by["Codex|codex-model"].calls == 1 and by["Codex|codex-model"].input == 500
    assert by["Claude Code|claude-model"].input == 280 and by["Claude Code|claude-model"].cached == 50

    assert main(["stats", "--by-model", "--config", str(cfg_file)]) == 0
    out = capsys.readouterr().out
    assert "Codex · codex-model" in out and "Claude Code · claude-model" in out


def test_mcp_add_remove_and_settings_only_in_home(tmp_path, clean_env, capsys):
    script = tmp_path / "srv.py"
    script.write_text("import sys\nfor l in sys.stdin:\n pass\n", encoding="utf-8")
    assert mcp.main([
        "add", "local", "--env", "TOKEN=${MY_TOKEN}", "--", sys.executable, str(script)
    ]) == 0
    assert "Added local" in capsys.readouterr().out
    saved = read_settings()["mcp_servers"]["local"]
    assert saved["command"] == sys.executable and saved["persistent"] is False
    assert saved["env"] == {"TOKEN": "${MY_TOKEN}"}

    assert mcp.main(["add", "docs", "--url", "https://example.com/mcp",
                     "--header", "Authorization=Bearer ${DOC_TOKEN}"]) == 0
    saved = read_settings()["mcp_servers"]["docs"]
    assert saved["headers"] == {"Authorization": "Bearer ${DOC_TOKEN}"}

    assert mcp.main(["add", "broken", "--url", "https://example.com/mcp", "--", "echo"]) == 2
    assert mcp.main(["remove", "local"]) == 0
    assert "local" not in read_settings().get("mcp_servers", {})
    assert mcp.main(["remove", "local"]) == 1
    assert mcp.main(["remove", "docs"]) == 0


def test_mcp_persistent_daemon_gate(tmp_path):
    spec = {"command": sys.executable, "args": ["-c", "pass"], "persistent": True}
    assert mcp._sock_path("local", spec).parent.name == "mcp"
    if not hasattr(socket, "AF_UNIX"):
        assert isinstance(mcp.open_client("local", spec), mcp.Client)
        assert mcp.serve_daemon("local", spec) == 1


def test_web_subcommand_json_and_daemon_metadata(tmp_path, clean_env, monkeypatch):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text("{}", encoding="utf-8")
    assert daemon.build_id()
    assert daemon.read_state() is None

    # --json starts a real local server briefly; stop through /api/shutdown.
    import threading
    import urllib.request

    lines: list[str] = []

    class Capture:
        def write(self, text):
            lines.append(text)

        def flush(self):
            return None

    monkeypatch.setattr(sys, "stdout", Capture())
    runner = threading.Thread(
        target=main, args=(["web", "--port", "0", "--json", "--no-open", "--config", str(cfg_file)],),
        daemon=True,
    )
    runner.start()
    deadline = time.monotonic() + 5
    url = None
    while time.monotonic() < deadline and url is None:
        for line in list(lines):
            if line.strip().startswith("{"):
                url = json.loads(line)["url"]
                break
        time.sleep(0.05)
    assert url is not None and "token=" in url
    base, query = url.split("?", 1)
    with urllib.request.urlopen(f"{base.rstrip('/')}/api/ping?{query}") as resp:
        assert json.loads(resp.read())["ok"] is True
    with urllib.request.urlopen(f"{base.rstrip('/')}/api/shutdown?{query}") as resp:
        assert json.loads(resp.read())["ok"] is True
    runner.join(5)
    assert not runner.is_alive()


def test_web_daemon_ensure_reuses_and_stops(tmp_path, clean_env, monkeypatch):
    import urllib.request

    from myhand.config import load_config

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text("{}", encoding="utf-8")
    cfg = load_config(cfg_file, require_key=False)
    try:
        first = daemon.ensure(tmp_path, cfg)
        assert first["reused"] is False and "token=" in first["url"]
        assert daemon.read_state()["pid"] != os.getpid()
        second = daemon.ensure(tmp_path, cfg)
        assert second["reused"] is True and second["url"] == first["url"]
        base, query = first["url"].split("?", 1)
        with urllib.request.urlopen(f"{base.rstrip('/')}/api/shutdown?{query}", timeout=3) as resp:
            assert json.loads(resp.read())["ok"] is True
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and daemon.read_state() is not None:
            time.sleep(0.05)
        assert daemon.read_state() is None
    finally:
        state = daemon.read_state()
        if state and state.get("pid") != os.getpid():
            try:
                base, query = str(state["url"]).split("?", 1)
                urllib.request.urlopen(f"{base.rstrip('/')}/api/shutdown?{query}", timeout=2).read()
            except OSError:
                pass


def test_repl_command_table_and_shell_commands(tmp_path, clean_env, monkeypatch, capsys, scripted_repl):
    assert len(repl.COMMANDS) >= 20
    assert {"help", "new", "fork", "resume", "status", "usage", "diff", "undo", "rewind",
            "copy", "context", "export", "model", "effort", "mcp", "skills", "add-dir",
            "remove-dir", "image", "steer", "interrupt", "history"} <= set(repl.COMMANDS)

    server = FakeModelServer([text_response("reply")])
    try:
        cfg = _cfg(tmp_path, server.url)
        (tmp_path / "note.txt").write_text("hello", encoding="utf-8")
        stdin = "\n".join([
            "/status", "/usage", "/history", "/effort low", "/thinking full",
            "/rename 测试会话", "/context", "/add-dir " + str(tmp_path),
            "/remove-dir " + str(tmp_path), "! echo shared-out", "!! echo private-out",
            "task", "/exit", "",
        ])
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        monkeypatch.chdir(tmp_path)
        rc = scripted_repl(["--config", str(cfg), "--session", str(tmp_path / "sess")])
        captured = capsys.readouterr()
        assert rc == 0
        assert "shared-out" in captured.err and "private-out" in captured.err
        assert "推理强度：low" in captured.err and "标题：测试会话" in captured.err
        assert "已加入 @ 查找目录" in captured.err and "已移除 @ 查找目录" in captured.err
        # `!` shares its output into the transcript; `!!` does not.
        sent = json.dumps(server.requests[0], ensure_ascii=False)
        assert "我亲自执行了这条命令" in sent and "shared-out" in sent
        assert "private-out" not in sent and "private-out" not in captured.out
    finally:
        server.close()


def test_inputs_file_index_ranking_and_completion_guard(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "src" / "app_test.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "ignore.py").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    index = inputs.FileIndex(inputs.file_search_roots(tmp_path))
    assert index.matches("app") == ["src/app.py", "src/app_test.py"]
    assert all(".venv" not in item for item in index.scan())
    assert inputs.install_completer(index) is False  # non-tty in tests
    rc, out = inputs.run_shell("echo local-shell", cwd=tmp_path)
    assert rc == 0 and out.strip() == "local-shell"

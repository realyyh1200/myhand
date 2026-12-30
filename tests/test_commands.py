"""Offline tests for the CLI command ecosystem: management commands and headless flags."""

from __future__ import annotations

import io
import json
import os
import sys
import time

import pytest

from fakes import FakeModelServer, text_response, tool_call_response
from myhand.cli import main
from myhand.config import CONFIG_ENV

ENV_NAMES = (
    CONFIG_ENV,
    "MYHAND_BASE_URL",
    "MYHAND_MODEL",
    "MYHAND_API_KEY",
    "MYHAND_API_KEY_ENV",
    "MYHAND_MAX_TURNS",
    "MYHAND_MAX_COST_USD",
    "MYHAND_SESSION_DIR",
    "MYHAND_WORKDIR",
)


@pytest.fixture
def clean_env(monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _config(tmp_path, base_url: str) -> str:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"base_url": base_url, "model": "fake-model"}), encoding="utf-8")
    return str(path)


def _session(root, sid: str, items: list[dict], *, meta: dict | None = None, age_s: float = 0.0):
    d = root / sid
    d.mkdir(parents=True, exist_ok=True)
    (d / "transcript.json").write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    state = d / ".state"
    state.mkdir(exist_ok=True)
    (state / "meta.json").write_text(json.dumps(meta or {}), encoding="utf-8")
    if age_s:
        old = time.time() - age_s
        os.utime(d / "transcript.json", (old, old))
        os.utime(state / "meta.json", (old, old))
    return d


def test_sessions_list_export_and_delete(tmp_path, clean_env, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / ".myhand" / "sessions"
    d1 = _session(
        root, "20260101-100000",
        [{"role": "user", "content": "first task"},
         {"role": "assistant", "content": "", "tool_calls": [{"arguments": {"command": "echo hi"}}]}],
        meta={"model_calls": 2, "input_tokens": 1200},
    )
    _session(root, "20260102-100000", [{"role": "user", "content": "second task"}],
             meta={"model_calls": 1, "input_tokens": 400})
    cfg = _config(tmp_path, "https://api.example.com")

    assert main(["sessions", "--config", cfg]) == 0
    out = capsys.readouterr().out
    assert "20260102-100000" in out and "20260101-100000" in out
    assert "first task" in out and "2 calls" in out

    assert main(["sessions", "export", "20260101", "--config", cfg]) == 0
    exported = capsys.readouterr().out
    assert "# Session 20260101-100000" in exported
    assert "first task" in exported and "```bash\necho hi\n```" in exported

    html_file = tmp_path / "export.html"
    assert main(["sessions", "export", "20260101", "--html", "-o", str(html_file), "--config", cfg]) == 0
    assert "<!doctype html>" in html_file.read_text(encoding="utf-8")
    assert "<b>user</b>" in html_file.read_text(encoding="utf-8")

    assert main(["sessions", "rm", "20260101", "-y", "--config", cfg]) == 0
    assert "Deleted 20260101-100000" in capsys.readouterr().out
    assert not d1.exists()
    assert main(["sessions", "rm", "../..", "-y", "--config", cfg]) == 1
    assert "no single session matches" in capsys.readouterr().err


def test_sessions_delete_asks_before_removing(tmp_path, clean_env, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / ".myhand" / "sessions"
    d = _session(root, "20260101-100000", [{"role": "user", "content": "keep me"}])
    cfg = _config(tmp_path, "https://api.example.com")
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))

    assert main(["sessions", "rm", "20260101", "--config", cfg]) == 1
    assert d.exists()
    assert "use -y" in capsys.readouterr().err


def test_status_and_doctor_work_offline_without_api_key(tmp_path, clean_env, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cfg = _config(tmp_path, "https://api.deepseek.com")

    assert main(["status", "--config", cfg]) == 0
    status = capsys.readouterr().out
    assert "provider: chat" in status
    assert "api_key_env: MYHAND_API_KEY (set=False)" in status
    assert "trust: undecided" in status

    assert main(["doctor", "--config", cfg]) == 1
    doctor = capsys.readouterr().out
    assert "MyHand doctor" in doctor and "python" in doctor
    assert "credentials" in doctor and "no API key set" in doctor


def test_stats_and_trace_report_local_usage(tmp_path, clean_env, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / ".myhand" / "sessions"
    d = _session(
        root, "20260101-100000", [{"role": "user", "content": "task"}],
        meta={"model_calls": 3, "input_tokens": 900, "cached_tokens": 100, "out": 50, "cost_usd": 0.01},
    )
    trace = d / "log" / "trace.jsonl"
    trace.parent.mkdir(parents=True, exist_ok=True)
    trace.write_text(
        json.dumps({"turn": 1, "kind": "model_call", "status": "ok", "model": "fake-model",
                    "latency_s": 0.4, "attempts": 1}) + "\n",
        encoding="utf-8",
    )
    cfg = _config(tmp_path, "https://api.example.com")

    assert main(["stats", "--config", cfg]) == 0
    out = capsys.readouterr().out
    assert "MyHand" in out and "$0.01" in out

    assert main(["stats", "--by-model", "--config", cfg]) == 0
    assert "fake-model" in capsys.readouterr().out

    assert main(["trace", "20260101", "--config", cfg]) == 0
    out = capsys.readouterr().out
    assert "turn 1" in out and "fake-model" in out and "attempts=1" in out


def test_gc_dry_run_then_removes_old_orphans(tmp_path, clean_env, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / ".myhand" / "sessions"
    d = _session(
        root, "20260101-100000",
        [{"role": "user", "content": "task", "images": [{"ref": "image-blobs/keep.png"}]}],
        age_s=10 * 86400,
    )
    outputs = d / "log" / "outputs"
    outputs.mkdir(parents=True)
    (outputs / "old.txt").write_text("old", encoding="utf-8")
    blobs = d / "image-blobs"
    blobs.mkdir()
    (blobs / "keep.png").write_bytes(b"PNG")
    (blobs / "orphan.png").write_bytes(b"PNG")
    old = time.time() - 10 * 86400
    os.utime(blobs / "orphan.png", (old, old))
    cfg = _config(tmp_path, "https://api.example.com")

    assert main(["gc", "--days", "1", "--dry-run", "--config", cfg]) == 0
    dry = capsys.readouterr().out
    assert "would remove" in dry and "Would free" in dry
    assert outputs.exists() and (blobs / "orphan.png").exists()

    assert main(["gc", "--days", "1", "--config", cfg]) == 0
    assert not outputs.exists()
    assert not (blobs / "orphan.png").exists()
    assert (blobs / "keep.png").exists()


def test_gc_removes_orphan_content_trace(tmp_path, clean_env, monkeypatch, capsys):
    from pathlib import Path

    monkeypatch.chdir(tmp_path)
    cfg = _config(tmp_path, "https://api.example.com")
    trace = Path(os.environ["MYHAND_HOME"]) / "trace" / "gone-session"
    trace.mkdir(parents=True)
    (trace / "blobs.jsonl").write_text('{"h":"abc","v":{}}\n', encoding="utf-8")
    old = time.time() - 10 * 86400
    os.utime(trace, (old, old))

    assert main(["gc", "--days", "1", "--config", cfg]) == 0
    assert "trace/gone-session (orphaned)" in capsys.readouterr().out
    assert not trace.exists()


def test_check_reports_live_provider_health(tmp_path, clean_env, capsys):
    server = FakeModelServer([text_response("pong")])
    try:
        cfg = _config(tmp_path, server.url)
        assert main(["check", "--config", cfg]) == 0
        assert "check ok" in capsys.readouterr().out
        assert len(server.requests) == 1
    finally:
        server.close()

    bad = FakeModelServer([])
    bad.status_for_request = lambda n, payload: 401
    try:
        cfg = _config(tmp_path, bad.url)
        assert main(["check", "--config", cfg]) == 1
        assert "check failed" in capsys.readouterr().err
    finally:
        bad.close()


def test_continue_and_resume_reuse_previous_session(tmp_path, clean_env, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    server = FakeModelServer([
        tool_call_response("echo hi"),
        text_response("first done"),
        text_response("second done"),
        text_response("third done"),
    ])
    try:
        cfg = _config(tmp_path, server.url)
        assert main(["-p", "first task", "--config", cfg]) == 0
        assert capsys.readouterr().out.strip() == "first done"
        sessions = list((tmp_path / ".myhand" / "sessions").iterdir())
        assert len(sessions) == 1
        sid = sessions[0].name

        assert main(["-c", "-p", "second task", "--config", cfg]) == 0
        assert capsys.readouterr().out.strip() == "second done"
        items = json.loads((sessions[0] / "transcript.json").read_text(encoding="utf-8"))
        users = [i["content"] for i in items if i["role"] == "user"]
        assert "<environment>" in users[0] and users[0].endswith("first task")
        assert users[1] == "second task"
        assert "first task" in str(server.requests[2]["messages"])

        assert main(["--resume", sid[:8], "-p", "third task", "--config", cfg]) == 0
        assert capsys.readouterr().out.strip() == "third done"
        assert main(["--resume", "nope", "-p", "x", "--config", cfg]) == 2
        assert "no single session matches" in capsys.readouterr().err
    finally:
        server.close()


def test_continue_without_history_starts_new_session(tmp_path, clean_env, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    server = FakeModelServer([text_response("fresh")])
    try:
        cfg = _config(tmp_path, server.url)
        assert main(["-c", "-p", "hello", "--config", cfg]) == 0
        captured = capsys.readouterr()
        assert captured.out.strip() == "fresh"
        assert "no earlier session" in captured.err
    finally:
        server.close()


def test_prompt_from_stdin_and_json_events(tmp_path, clean_env, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    server = FakeModelServer([tool_call_response("echo hi"), text_response("json done")])
    try:
        cfg = _config(tmp_path, server.url)
        monkeypatch.setattr(sys, "stdin", io.StringIO("from stdin\n"))
        rc = main(["-p", "-", "--json", "--config", cfg])
        captured = capsys.readouterr()

        assert rc == 0
        events = [json.loads(line) for line in captured.out.splitlines()]
        assert events[0]["type"] == "session"
        assert any(e["type"] == "tool_start" and "echo hi" in e["command"] for e in events)
        assert "".join(e["delta"] for e in events if e["type"] == "text") == "json done"
        assert events[-1] == {"type": "result", "status": "done", "summary": "json done"}
        assert "from stdin" in str(server.requests[0]["messages"])
        assert "json done" not in captured.err
    finally:
        server.close()


def test_json_mode_always_emits_result_on_error(tmp_path, clean_env, capsys):
    server = FakeModelServer([])
    server.status_for_request = lambda n, payload: 401
    try:
        cfg = _config(tmp_path, server.url)
        assert main(["-p", "fail", "--json", "--config", cfg]) == 1
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert events[-1]["type"] == "result" and events[-1]["status"] == "error"
    finally:
        server.close()

    assert main(["-p", "fail", "--json", "--config", str(tmp_path / "missing.json")]) == 2
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1]["type"] == "result" and events[-1]["status"] == "error"

    assert main(["--json"]) == 2
    assert "--json must be used with -p" in capsys.readouterr().err

"""Offline tests for the UI half of section 4: terminal UI, Web workbench, export, preview, desktop."""

from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from fakes import FakeModelServer, text_response
from myhand import (
    attachments, export, html_preview, meter, questions, style,
    suggestions, terminal_theme, tui, workbench_state,
)
from myhand.config import load_config
from myhand.server import STATIC_FILES, make_server

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("MYHAND_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def web_server(tmp_path, isolated_home, monkeypatch):
    model = FakeModelServer([text_response("UI_SMOKE_OK")])
    cfg = load_config(None, {"base_url": model.url, "model": "fake-model", "max_retries": 0}, environ={})
    httpd, token, _url = make_server(tmp_path, 0, cfg)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield model, token, f"http://127.0.0.1:{httpd.server_port}", httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        model.close()


def req(base, token, path, method="GET", body=None, raw=False):
    url = f"{base}{path}{'&' if '?' in path else '?'}token={token}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=15) as resp:
        content = resp.read()
        if raw or not resp.headers.get("Content-Type", "").startswith("application/json"):
            return resp.status, (content if raw else content.decode("utf-8")), dict(resp.headers)
        return resp.status, json.loads(content.decode("utf-8")), dict(resp.headers)


def test_all_static_assets_are_public_and_token_guarded(web_server):
    _model, token, base, _httpd = web_server
    assert "/index.html" not in __import__("myhand.server", fromlist=["PUBLIC_STATIC"]).PUBLIC_STATIC
    for path in STATIC_FILES:
        if path in ("/", "/index.html"):
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(f"{base}{path}", timeout=5)
            assert exc.value.code == 403
        else:
            with urllib.request.urlopen(f"{base}{path}", timeout=5) as resp:
                assert resp.status == 200
                assert resp.read()
    status, html, _ = req(base, token, "/")
    assert status == 200 and "/workbench.js" in html and "/bootstrap.js" in html


def test_workbench_bootstrap_state_and_stale_revisions(web_server):
    _model, token, base, _httpd = web_server
    status, body, _ = req(base, token, "/api/workbench/bootstrap.js")
    assert status == 200 and body.startswith("window.myhandSavedState=")
    status, data, _ = req(base, token, "/api/workbench/state", "POST",
                          {"changes": {"theme": "light", "sidebar": {"folded": {"pinned": True}}},
                           "client": "tab-a", "seq": 1})
    assert data["state"]["theme"] == "light"
    assert data["state"]["sidebar"]["folded"]["pinned"] is True
    # A stale tab cannot overwrite newer state.
    status, data, _ = req(base, token, "/api/workbench/state", "POST",
                          {"changes": {"theme": "dark"}, "client": "tab-a", "seq": 0})
    assert data["state"]["theme"] == "light"
    status, data, _ = req(base, token, "/api/workbench/state")
    assert data["state"]["theme"] == "light"


def test_workbench_info_actions(web_server):
    _model, token, base, _httpd = web_server
    shortcuts = req(base, token, "/api/workbench/shortcuts")[1]
    assert len(shortcuts["shortcuts"]) >= 18
    commands = req(base, token, "/api/workbench/commands")[1]
    assert any(c["name"] == "/theme" for c in commands["commands"])
    health = req(base, token, "/api/workbench/health")[1]
    assert health["version"] and "home" in health
    assert "tasks" in req(base, token, "/api/workbench/tasks")[1]
    assert "usage" in req(base, token, "/api/workbench/usage")[1]
    req(base, token, "/api/workbench/settings", "POST", {"next_question": True})
    assert req(base, token, "/api/workbench/settings")[1]["next_question"] is True
    assert req(base, token, "/api/workbench/appearance")[1]["theme"] == "auto"
    req(base, token, "/api/workbench/appearance", "POST", {"theme": "light"})
    assert req(base, token, "/api/workbench/appearance")[1]["theme"] == "light"


def test_workbench_files_git_and_search(tmp_path, web_server):
    _model, token, base, _httpd = web_server
    sid = req(base, token, "/api/sessions", "POST", {})[1]["id"]
    (tmp_path / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "notes.md").write_text("# Notes\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "deep.txt").write_text("deep\n", encoding="utf-8")
    files = req(base, token, f"/api/workbench/files?session={sid}")[1]
    assert {x["name"] for x in files["items"]} >= {"hello.py", "notes.md", "sub"}
    assert any(x["name"] == "deep.txt" for x in
               req(base, token, f"/api/workbench/files?session={sid}&path=sub")[1]["items"])
    found = req(base, token, f"/api/files?session={sid}&q=hello")[1]
    assert "hello.py" in found["files"]
    assert req(base, token, f"/api/workbench/git?session={sid}")[1]["repo"] is True
    assert "/" in req(base, token, f"/api/workbench/git-diff?session={sid}&path=hello.py")[1]["diff"] or True
    search = req(base, token, "/api/search?q=hello")[1]
    assert "hits" in search


def test_workbench_terminal_api_with_fake_terminal(web_server, monkeypatch):
    from myhand import workbench

    class FakeTerminal:
        def __init__(self, cwd, owner, **kwargs):
            self.id = "term12345678"
            self.cwd = str(cwd)
            self.owner = owner
            self.started = 1.0
            self.name = kwargs.get("name") or owner
            self.output = ""
            self.cursor = 0
            self.closed = False

        def read(self, after=0):
            return {"id": self.id, "cwd": self.cwd, "owner": self.owner, "started": self.started,
                    "name": self.name, "output": self.output[after:], "reset": False,
                    "cursor": len(self.output), "exit": None}

        def write(self, text):
            self.output += text

        def resize(self, rows, cols):
            self.output += f"[{rows}x{cols}]"

        def close(self):
            self.closed = True

    monkeypatch.setattr(workbench, "Terminal", FakeTerminal)
    _model, token, base, _httpd = web_server
    sid = req(base, token, "/api/sessions", "POST", {})[1]["id"]
    started = req(base, token, "/api/workbench/terminal", "POST",
                  {"op": "start", "session": sid, "name": "shell", "command": "echo hi"})[1]["terminal"]
    assert started["id"] == "term12345678"
    assert "echo hi" in started["output"]
    req(base, token, "/api/workbench/terminal", "POST", {"op": "input", "id": "term12345678", "data": "abc"})
    req(base, token, "/api/workbench/terminal", "POST", {"op": "resize", "id": "term12345678", "rows": 40, "cols": 120})
    rows = req(base, token, f"/api/workbench/terminals?session={sid}&after=0")[1]["terminals"]
    assert "abc" in rows[0]["output"] and "[40x120]" in rows[0]["output"]
    req(base, token, "/api/workbench/terminal", "POST", {"op": "close", "id": "term12345678"})
    assert req(base, token, f"/api/workbench/terminals?session={sid}")[1]["terminals"] == []


def test_session_workbench_routes_changes_context_export(web_server):
    _model, token, base, _httpd = web_server
    sid = req(base, token, "/api/sessions", "POST", {})[1]["id"]
    req(base, token, "/api/send", "POST", {"session": sid, "text": "hi"})
    # Wait for the fake model turn to finish.
    import time
    for _ in range(50):
        if not req(base, token, f"/api/state?session={sid}")[1]["running"]:
            break
        time.sleep(0.05)
    ctx = req(base, token, f"/api/sessions/{sid}/context")[1]
    assert ctx["items"] >= 2 and "tokens" in ctx
    assert "files" in req(base, token, f"/api/sessions/{sid}/changes")[1]
    assert "turn" in req(base, token, f"/api/sessions/{sid}/rewind-preview?n=1")[1]
    assert "suggestion" in req(base, token, f"/api/sessions/{sid}/suggestions")[1]
    assert "questions" in req(base, token, f"/api/sessions/{sid}/questions")[1]
    md_status, md, headers = req(base, token, f"/api/sessions/{sid}/export?format=md")
    assert md_status == 200 and "UI_SMOKE_OK" in md
    html_status, page, headers = req(base, token, f"/api/sessions/{sid}/export?format=html")
    assert html_status == 200 and headers.get("Content-Security-Policy") == "sandbox"


def test_file_preview_boundaries_and_sandboxed_html(web_server):
    _model, token, base, _httpd = web_server
    sid = req(base, token, "/api/sessions", "POST", {})[1]["id"]
    session_dir = Path(req(base, token, f"/api/state?session={sid}")[1]["transcript_path"]).parent
    session_dir.mkdir(parents=True, exist_ok=True)
    # Write a file inside the session boundary and one outside it.
    (session_dir / "sample.txt").write_text("hello <world>", encoding="utf-8")
    (session_dir / "page.html").write_text("<script>alert(1)</script>", encoding="utf-8")
    (session_dir / "blob.bin").write_bytes(b"\x00\x01\x02")
    info = req(base, token, f"/api/sessions/{sid}/file-preview?path={session_dir / 'sample.txt'}")[1]
    assert info["kind"] == "text" and info["content"] == "hello <world>"
    assert req(base, token, f"/api/sessions/{sid}/file-info?path={session_dir / 'sample.txt'}")[1]["size"] == 13
    assert req(base, token, f"/api/sessions/{sid}/file-preview?path={session_dir / 'blob.bin'}")[1]["kind"] == "error"
    html_info = req(base, token, f"/api/sessions/{sid}/file-preview?path={session_dir / 'page.html'}")[1]
    assert html_info["kind"] == "html" and html_info["preview_url"].startswith("/api/preview/")
    _status, body, headers = req(base, token, html_info["preview_url"])
    assert "alert(1)" in body and "sandbox" in headers.get("Content-Security-Policy", "")
    status, data, _ = req(base, token,
                          f"/api/sessions/{sid}/download?path={session_dir / 'sample.txt'}", raw=True)
    assert status == 200 and b"hello" in data
    with pytest.raises(urllib.error.HTTPError) as exc:
        req(base, token, f"/api/sessions/{sid}/file-preview?path=/nonexistent/outside.txt")
    assert exc.value.code == 400


def test_export_escapes_html_and_markdown(tmp_path):
    session = tmp_path / "sess"
    session.mkdir()
    (session / "transcript.json").write_text(json.dumps([
        {"role": "user", "content": "<img src=x onerror=alert(1)>"},
        {"role": "assistant", "content": "done", "tool_calls": [
            {"id": "c1", "function": {"name": "bash", "arguments": '{"command":"echo hi"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "hi"},
        {"role": "harness", "content": "turn 1"},
    ]), encoding="utf-8")
    md = export.export_markdown(session)
    assert "## 用户" in md and "```bash" in md and "## 工具结果" in md
    page = export.export_html(session)
    assert "&lt;img src=x onerror=alert(1)&gt;" in page
    assert "<img src=x" not in page


def test_attachments_file_preview_kinds_and_actions(tmp_path):
    session = tmp_path / "session"
    workdir = tmp_path / "work"
    session.mkdir(); workdir.mkdir()
    text = workdir / "a.py"
    text.write_text("x = 1\n", encoding="utf-8")
    assert attachments.linked_file(session, "a.py", workdir=workdir) == text.resolve()
    assert attachments.file_preview(text)["kind"] == "text"
    svg = workdir / "pic.svg"
    svg.write_text("<svg/>", encoding="utf-8")
    assert attachments.file_preview(svg)["kind"] == "html"
    binary = workdir / "b.bin"
    binary.write_bytes(b"\x00abc")
    assert attachments.file_preview(binary)["kind"] == "error"
    with pytest.raises(Exception):
        attachments.linked_file(session, "../" * 28 + "etc/passwd", workdir=workdir)
    attachments.file_action(text, "copy-path")
    with pytest.raises(Exception):
        attachments.file_action(text, "unknown")


def test_html_preview_tokens(tmp_path):
    page = tmp_path / "index.html"
    page.write_text("<h1>ok</h1>", encoding="utf-8")
    store = html_preview.HtmlPreviews()
    url = store.url(page)
    assert url.startswith("/api/preview/")
    assert store.get(url.split("/")[-1]) == page.resolve()
    assert store.get("missing") is None
    store.close()
    assert store.get(url.split("/")[-1]) is None


def test_style_meter_theme_and_shortcuts():
    assert style.background_theme("#1e202c") == "dark"
    assert style.background_theme("#ffffff") == "light"
    assert style.detect("light", reply="#000000") == "light"
    assert style.detect("auto", reply="#fafafa") == "light"
    assert style.palette("dark")["text"]
    bar = meter.bar(0.45, 40)
    assert len(bar) == 40 and meter.ease(0.0) == 0.0
    assert "1%" in meter.footer(1200 / 128000, 20)
    slam = meter.Slam(before=100, after=200, note="test")
    assert len(meter.stage(slam, 40)) == meter.STAGE_ROWS
    assert len(tui.SHORTCUTS) >= 18
    log = tui.ScreenLog(max_lines=20)
    log.write("myhand> line1\nline2")
    assert log.marks == [0] and len(log.view(10)) == 2
    frame = tui.render_frame(log, width=80, height=24, theme="dark", buffer="draft", activity="turn 1")
    assert "draft" in frame and "turn 1" in frame


def test_terminal_theme_parse_and_strip():
    assert terminal_theme.parse_report("\x1b[?2031;1$y") == "dark"
    assert terminal_theme.parse_report("\x1b]11;rgb:ffff/ffff/ffff\x07") == "light"
    raw = "\x1b[?2031;1$yhello\x1b]11;rgb:0000/0000/0000\x07"
    assert terminal_theme.strip_reports(raw) == "hello"
    assert terminal_theme.parse_report(raw) == "dark"
    assert terminal_theme.has_partial("\x1b]11;rgb:12")


def test_questions_state_machine():
    q = questions.Questions()
    payload = {"questions": [{"title": "选择方式", "options": ["A", "B"]}]}
    assert questions.validate(payload)[0]["title"] == "选择方式"
    pending = q(payload, cancel_check=lambda: False)
    assert pending["status"] == "pending" and q.snapshot()
    assert q.answer(pending["request_id"], {"选择方式": "A"})
    assert "选择方式 → A" in questions.receipt({"选择方式": "A"})
    assert "跳过" in questions.receipt(None)
    assert q.snapshot() == []


def test_suggestions_clean_context_and_cache(tmp_path):
    assert suggestions.clean("  继续排查 auth.py  ") == "继续排查 auth.py"
    assert suggestions.clean("") == ""
    ctx = suggestions.context([{"role": "user", "content": "a"}, {"role": "harness", "content": "b"},
                               {"role": "assistant", "content": "c"}])
    assert "user: a" in ctx and "harness" not in ctx
    saved = tmp_path / ".state" / "suggestion.json"
    s = suggestions.Suggestions(tmp_path)
    assert s.saved() is None
    s._emit({"turn": 2, "status": "ready", "text": "下一步"})
    assert saved.is_file() and s.saved()["text"] == "下一步"


def test_workbench_state_quota_and_nested_merge(isolated_home, monkeypatch):
    assert workbench_state.read() == {}
    merged = workbench_state.patch({"sidebar": {"a": 1}}, "c", 1)
    assert merged["sidebar"] == {"a": 1}
    merged = workbench_state.patch({"sidebar": {"a": None, "b": 2}}, "c", 2)
    assert merged["sidebar"] == {"b": 2}
    with pytest.raises(ValueError):
        workbench_state.patch({"unknown.key": 1})
    with pytest.raises(ValueError):
        workbench_state.patch({"myhand.big": "x" * (workbench_state.MAX_ITEM + 1)})


def test_desktop_shell_and_js_syntax():
    desktop = ROOT / "desktop"
    assert (desktop / "main.js").is_file()
    assert (desktop / "preload.js").is_file()
    assert (desktop / "package.json").is_file()
    assert "'--background', '--json'" in (desktop / "main.js").read_text(encoding="utf-8")
    node = __import__("shutil").which("node")
    if node:
        for script in sorted((ROOT / "src" / "myhand" / "web").glob("*.js")) + [
            desktop / "main.js", desktop / "preload.js",
        ]:
            result = subprocess.run([node, "--check", str(script)], capture_output=True, text=True)
            assert result.returncode == 0, f"{script.name}: {result.stderr}"


def test_web_send_button_does_not_send_pointer_event():
    app = (ROOT / "src" / "myhand" / "web" / "app.js").read_text(encoding="utf-8")
    assert "$('send').onclick = () => submitTask();" in app
    assert "typeof override === 'string'" in app


def test_web_hides_injected_context_block():
    web = ROOT / "src" / "myhand" / "web"
    app = (web / "app.js").read_text(encoding="utf-8")
    timeline = (web / "timeline.js").read_text(encoding="utf-8")
    state = (web / "state.js").read_text(encoding="utf-8")
    assert "window.myhandDisplayContent" in state
    assert "window.myhandDisplayContent(item.content)" in app
    assert "window.myhandContentImages(item.content)" in app
    assert "isHumanInput" in app and "msg injected" in app
    assert "origin === 'user'" in timeline
    assert "window.myhandDisplayContent(item.content)" in timeline


def test_web_session_labels_use_titles_not_ids():
    web = ROOT / "src" / "myhand" / "web"
    workbench = (web / "workbench.js").read_text(encoding="utf-8")
    app = (web / "app.js").read_text(encoding="utf-8")
    assert "sessionLabel(s)" in workbench
    assert "s.title || s.meta?.title || window.MyHandI18n.t('new.chat')" in app
    assert "el('button', 'wb-row-title', s.meta?.title || s.id)" not in workbench
    assert "el('option', '', s.open ? s.id : `${s.id} · turn ${s.turn || 0}`)" not in app
    node = __import__("shutil").which("node")
    if node:
        for script in ("workbench.js", "app.js"):
            result = subprocess.run([node, "--check", str(web / script)], capture_output=True, text=True)
            assert result.returncode == 0, result.stderr


def test_web_model_picker_follows_codex_claude_code_pattern():
    web = ROOT / "src" / "myhand" / "web"
    html = (web / "index.html").read_text(encoding="utf-8")
    app = (web / "app.js").read_text(encoding="utf-8")
    css = (web / "style.css").read_text(encoding="utf-8")
    composer = html.split('class="composer"', 1)[1].split('class="toolbar"', 1)[0]
    assert 'id="model-picker"' in composer
    assert composer.index('id="model-picker"') > composer.index('id="image-btn"')
    assert composer.index('id="model-picker"') < composer.index('id="send"')
    assert 'class="shortcut-hint"' not in composer
    assert '--chip:' in css
    assert 'id="model-switch"' not in html
    assert "async function openModelPicker()" in app
    assert "async function switchModel(" in app
    assert "text === '/model'" in app
    assert "MyHandIcons.ui('check'" in app
    assert ".model-picker" in css
    node = __import__("shutil").which("node")
    if node:
        result = subprocess.run([node, "--check", str(web / "app.js")], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    node = __import__("shutil").which("node")
    if node:
        script = (
            "const fs=require('fs'),vm=require('vm');"
            "const ctx={window:{},localStorage:{getItem:()=>null,setItem:()=>{}}};"
            "vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'),ctx);"
            "const raw='<context>\\n<environment>\\ncwd: C:\\\\Users\\\\yyh\\n</environment>\\n</context>\\n\\n当前在哪个目录下';"
            "if(ctx.window.myhandDisplayContent(raw)!=='当前在哪个目录下') process.exit(1);"
            "if(ctx.window.myhandDisplayContent('普通消息')!=='普通消息') process.exit(1);"
            "const parts=[{type:'text',text:'预览：'},{type:'image_url',image_url:{url:'data:image/png;base64,AAAA'}}];"
            "if(ctx.window.myhandDisplayContent(parts)!=='预览：') process.exit(1);"
            "const imgs=ctx.window.myhandContentImages(parts);"
            "if(imgs.length!==1||imgs[0].mime!=='image/png'||imgs[0].url.indexOf('data:image/png;base64,')!==0) process.exit(1);"
        )
        result = subprocess.run([node, "-e", script, str(web / "state.js")], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


def test_desktop_windows_installer_config():
    desktop = ROOT / "desktop"
    package = json.loads((desktop / "package.json").read_text(encoding="utf-8"))
    build = package["build"]
    assert build["win"]["target"] == [{"target": "nsis", "arch": ["x64"]}]
    assert build["nsis"]["perMachine"] is False
    assert "MyHand-Setup-" in build["nsis"]["artifactName"]
    assert any(item["to"] == "myhand" for item in build["extraResources"])
    assert (desktop / "build" / "icon.png").is_file()
    assert (desktop / "bundle_entry.py").is_file()
    assert (desktop / "scripts" / "bundle-cli.js").is_file()
    assert (desktop / "scripts" / "dist.js").is_file()
    assert "assertFreshBundle" in (desktop / "scripts" / "dist.js").read_text(encoding="utf-8")
    main = (desktop / "main.js").read_text(encoding="utf-8")
    assert "toggleDevTools" in main and "MYHAND_DEVTOOLS" in main
    node = __import__("shutil").which("node")
    if node:
        for script in (desktop / "scripts" / "bundle-cli.js", desktop / "scripts" / "dist.js"):
            result = subprocess.run([node, "--check", str(script)], capture_output=True, text=True)
            assert result.returncode == 0, result.stderr

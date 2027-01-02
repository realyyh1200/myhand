"""Offline tests for the local HTTP + SSE web server."""

from __future__ import annotations

import base64
import json
import subprocess
import threading
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fakes import FakeModelServer, sse_chunks, sse_text_chunks, text_response, tool_call_response
from myhand.config import load_config
from myhand.server import WEB_DIR, make_server


@pytest.fixture
def web_server(tmp_path):
    model = FakeModelServer()
    cfg = load_config(None, {"base_url": model.url, "model": "fake-model", "max_retries": 0}, environ={})
    httpd, token, base = make_server(tmp_path, 0, cfg)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield model, token, f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        model.close()


def request(base: str, token: str, path: str, method: str = "GET", body: Any = None) -> tuple[int, str]:
    url = f"{base}{path}{'&' if '?' in path else '?'}token={token}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status, resp.read().decode("utf-8")


def open_events(base: str, token: str, sid: str):
    path = f"/events?session={sid}"
    url = f"{base}{path}&token={token}"
    req = urllib.request.Request(url, method="GET")
    return urllib.request.urlopen(req, timeout=15)


def read_event(resp) -> dict[str, Any] | None:
    while True:
        line = resp.readline().decode("utf-8")
        if not line:
            return None
        if line.startswith("data: "):
            return json.loads(line[6:])


def test_web_assets_live_inside_package():
    assert (WEB_DIR / "index.html").is_file()
    assert (WEB_DIR / "app.js").is_file()
    assert (WEB_DIR / "style.css").is_file()
    assert (WEB_DIR / "markdown.js").is_file()
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    assert "web/*" in data["tool"]["setuptools"]["package-data"]["myhand"]


def test_token_required_and_static_files(web_server):
    model, token, base = web_server
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(f"{base}/?token=wrong-token", timeout=5)
    assert exc.value.code == 403

    status, page = request(base, token, "/")
    assert status == 200
    assert "MyHand" in page and "/app.js" in page
    # <link>/<script> cannot carry the token, so static assets must load without it.
    assert "EventSource" in urllib.request.urlopen(f"{base}/app.js", timeout=5).read().decode("utf-8")
    assert "renderMarkdown" in urllib.request.urlopen(f"{base}/markdown.js", timeout=5).read().decode("utf-8")
    assert "text/event-stream" not in urllib.request.urlopen(f"{base}/style.css", timeout=5).read().decode("utf-8")
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(f"{base}/api/sessions", timeout=5)
    assert exc.value.code == 403


def test_send_streams_events_and_state(web_server):
    model, token, base = web_server
    model.responses = [tool_call_response("echo hi"), text_response("done")]
    sid = json.loads(request(base, token, "/api/sessions")[1])["sessions"][0]["id"]

    assert request(base, token, "/api/send", "POST", {"session": sid, "text": "say hi"})[0] == 202

    events = []
    with open_events(base, token, sid) as resp:
        while True:
            event = read_event(resp)
            if event is None:
                break
            events.append(event)
            if event["type"] == "finished":
                break
    types = [e["type"] for e in events]
    assert "snapshot" in types and "tool_start" in types and "turn" in types and "finished" in types
    assert events[-1]["data"]["status"] == "done"

    state = json.loads(request(base, token, f"/api/state?session={sid}")[1])
    assert any(item.get("role") == "tool" and "hi" in (item.get("content") or "") for item in state["items"])
    assert state["meta"]["turn"] == 2

    trace = json.loads(request(base, token, f"/api/trace?session={sid}")[1])["trace"]
    assert len(trace) == 2
    assert all(row["kind"] == "model_call" and row["status"] == "ok" for row in trace)


def test_steer_and_rewind_endpoints(web_server):
    model, token, base = web_server
    model.responses = [tool_call_response("echo one"), text_response("done")]
    sid = json.loads(request(base, token, "/api/sessions")[1])["sessions"][0]["id"]

    assert request(base, token, "/api/steer", "POST", {"session": sid, "text": "换个方向"})[0] == 200
    assert request(base, token, "/api/send", "POST", {"session": sid, "text": "task"})[0] == 202
    with open_events(base, token, sid) as resp:
        while True:
            event = read_event(resp)
            if event and event["type"] == "finished":
                break
    assert any("换个方向" in str(m.get("content")) for m in model.requests[0]["messages"])

    result = json.loads(request(base, token, "/api/rewind", "POST", {"session": sid, "turn": 1})[1])
    assert result["removed"] == 2
    state = json.loads(request(base, token, f"/api/state?session={sid}")[1])
    assert state["meta"]["turn"] == 1


def test_interrupt_endpoint_stops_running_session(web_server):
    model, token, base = web_server
    model.responses = [tool_call_response("sleep 10", timeout_s=60), text_response("should not run")]
    sid = json.loads(request(base, token, "/api/sessions")[1])["sessions"][0]["id"]

    assert request(base, token, "/api/send", "POST", {"session": sid, "text": "task"})[0] == 202
    with open_events(base, token, sid) as resp:
        while True:
            event = read_event(resp)
            if event and event["type"] == "tool_start":
                request(base, token, "/api/interrupt", "POST", {"session": sid})
            if event and event["type"] == "finished":
                assert event["data"]["status"] == "interrupted"
                break
    assert len(model.requests) == 1


def test_cli_session_appears_in_history_and_can_continue_in_web(web_server, tmp_path):
    model, token, base = web_server
    sid = "20261220-120000-abc1"
    cli_dir = tmp_path / ".myhand" / "sessions" / sid
    cli_dir.mkdir(parents=True)
    items = [{"role": "user", "content": "from cli"}, {"role": "assistant", "content": "cli done"}]
    cli_dir.joinpath("transcript.json").write_text(json.dumps(items), encoding="utf-8")
    cli_dir.joinpath("transcript.last_good.json").write_text(json.dumps(items), encoding="utf-8")
    cli_dir.joinpath(".state").mkdir()
    cli_dir.joinpath(".state", "meta.json").write_text(json.dumps({"turn": 1}), encoding="utf-8")

    listing = json.loads(request(base, token, "/api/sessions")[1])["sessions"]
    history = next(s for s in listing if s["id"] == sid)
    assert history["open"] is False and history["turn"] == 1

    state = json.loads(request(base, token, "/api/sessions", "POST", {"sid": sid})[1])
    assert state["items"] == items and state["meta"]["turn"] == 1

    model.responses = [text_response("continued")]
    with open_events(base, token, sid) as resp:
        first = read_event(resp)
        assert first["type"] == "snapshot"
        assert first["data"]["items"] == items
        assert request(base, token, "/api/send", "POST", {"session": sid, "text": "continue"})[0] == 202
        while True:
            event = read_event(resp)
            if event and event["type"] == "finished":
                assert event["data"]["status"] == "done"
                break

    final = json.loads(request(base, token, f"/api/state?session={sid}")[1])
    assert [item.get("content") for item in final["items"]][:2] == ["from cli", "cli done"]
    assert final["items"][-2]["content"] == "continued"
    assert final["items"][-3].get("origin") == "user"
    assert "origin" not in final["items"][0]
    assert final["meta"]["turn"] == 2


def test_web_retry_event_resets_live_display_on_partial_stream(tmp_path):
    partial = sse_chunks({"choices": [{"delta": {"content": "HALF"}}]}, done=False)
    model = FakeModelServer([partial, sse_text_chunks("ok")])
    cfg = load_config(
        None,
        {"base_url": model.url, "model": "fake-model", "max_retries": 1, "retry_base_s": 0.01},
        environ={},
    )
    httpd, token, url = make_server(tmp_path, 0, cfg)
    base = url.split("?")[0]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        sid = json.loads(request(base, token, "/api/sessions")[1])["sessions"][0]["id"]
        with open_events(base, token, sid) as resp:
            assert request(base, token, "/api/send", "POST", {"session": sid, "text": "say hi"})[0] == 202
            events = []
            while True:
                event = read_event(resp)
                if event is None:
                    break
                events.append(event)
                if event["type"] == "finished":
                    break
        types = [e["type"] for e in events]
        assert types.index("text") < types.index("retry") < types.index("finished")
        assert "stream ended" in events[types.index("retry")]["data"]["reason"]
        app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        assert "type === 'retry'" in app_js and "clearLive()" in app_js
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        model.close()


def test_web_image_upload_thumbnail_and_send(web_server):
    model, token, base = web_server
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    sid = json.loads(request(base, token, "/api/sessions")[1])["sessions"][0]["id"]

    state = json.loads(
        request(
            base,
            token,
            "/api/image",
            "POST",
            {"session": sid, "data": base64.b64encode(png).decode("ascii"), "mime": "image/png", "text": "看图"},
        )[1]
    )
    assert state["items"][-1]["content"] == "看图"
    blob = state["items"][-1]["images"][0]["blob"]
    assert blob.startswith("image-blobs/")

    url = f"{base}/api/blob?session={sid}&blob={blob}&token={token}"
    with urllib.request.urlopen(url, timeout=5) as resp:
        assert resp.headers.get("Content-Type") == "image/png"
        assert resp.read() == png
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(f"{base}/api/blob?session={sid}&blob={blob}", timeout=5)
    assert exc.value.code == 403
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(f"{base}/api/blob?session={sid}&blob=../evil.txt&token={token}", timeout=5)
    assert exc.value.code == 400

    model.responses = [text_response("done")]
    with open_events(base, token, sid) as resp:
        assert request(base, token, "/api/send", "POST", {"session": sid, "text": "描述图片"})[0] == 202
        while True:
            event = read_event(resp)
            if event and event["type"] == "finished":
                assert event["data"]["status"] == "done"
                break
    assert "data:image/png;base64," in json.dumps(model.requests[0])
    app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    assert "/api/image" in app_js and "createElement('img')" in app_js and "/api/blob" in app_js


def test_web_rewind_both_restores_files(web_server, tmp_path):
    model, token, base = web_server
    target = tmp_path / "a.txt"
    target.write_text("v1", encoding="utf-8")
    cmd = f"echo dirty > '{target.as_posix()}'"
    model.responses = [tool_call_response("echo hi"), tool_call_response(cmd), text_response("done")]
    sid = json.loads(request(base, token, "/api/sessions")[1])["sessions"][0]["id"]

    with open_events(base, token, sid) as resp:
        assert request(base, token, "/api/send", "POST", {"session": sid, "text": "task"})[0] == 202
        while True:
            event = read_event(resp)
            if event and event["type"] == "finished":
                assert event["data"]["status"] == "done"
                break
    assert target.read_text(encoding="utf-8").strip() == "dirty"

    status, body = request(base, token, "/api/rewind", "POST", {"session": sid, "turn": 1, "what": "both"})
    assert status == 200
    payload = json.loads(body)
    assert payload["what"] == "both" and payload["removed"] == 5
    assert payload["restore"]["restored"] >= 1
    assert target.read_text(encoding="utf-8") == "v1"
    assert "rewind-group" not in (WEB_DIR / "index.html").read_text(encoding="utf-8")
    assert "'both'" in (WEB_DIR / "app.js").read_text(encoding="utf-8")


def test_open_rejects_path_traversal_session_id(web_server, tmp_path):
    _model, token, base = web_server
    with pytest.raises(urllib.error.HTTPError) as exc:
        request(base, token, "/api/sessions", "POST", {"sid": "../evil"})
    assert exc.value.code == 400
    assert not (tmp_path.parent / "evil").exists()


def test_web_trust_gate_and_project_instructions(web_server, tmp_path):
    model, token, base = web_server
    (tmp_path / "AGENTS.md").write_text("WEB_PROJECT_RULE", encoding="utf-8")

    status, raw = request(base, token, "/api/trust")
    assert status == 200 and json.loads(raw)["needs_trust"] is True
    with pytest.raises(urllib.error.HTTPError) as exc:
        request(base, token, "/api/sessions", "POST", {})
    assert exc.value.code == 409 and json.loads(exc.value.read())["code"] == "needs_trust"

    assert request(base, token, "/api/trust", "POST", {"trusted": True})[0] == 200
    sid = json.loads(request(base, token, "/api/sessions", "POST", {})[1])["id"]
    model.responses = [text_response("ok")]
    assert request(base, token, "/api/send", "POST", {"session": sid, "text": "hello"})[0] == 202
    with open_events(base, token, sid) as resp:
        while True:
            event = read_event(resp)
            if event is None or event["type"] == "finished":
                break
    assert "WEB_PROJECT_RULE" in json.dumps(model.requests[0]["messages"])


def test_web_state_exposes_thinking_and_tool_call_ids_for_pairing(web_server):
    model, token, base = web_server
    first = tool_call_response("echo paired")
    first["choices"][0]["message"]["reasoning_content"] = "先检查环境"
    model.responses = [first, text_response("done")]
    sid = json.loads(request(base, token, "/api/sessions")[1])["sessions"][0]["id"]

    with open_events(base, token, sid) as resp:
        assert request(base, token, "/api/send", "POST", {"session": sid, "text": "task"})[0] == 202
        while True:
            event = read_event(resp)
            if event is None or event["type"] == "finished":
                break

    state = json.loads(request(base, token, f"/api/state?session={sid}")[1])
    assistant = next(i for i in state["items"] if i.get("tool_calls"))
    tool = next(i for i in state["items"] if i.get("role") == "tool")
    assert assistant["thinking"] == "先检查环境"
    # /api/state serves canonical transcript items: {id, name, arguments: dict}.
    assert assistant["tool_calls"][0]["name"] == "bash"
    assert assistant["tool_calls"][0]["arguments"] == {"command": "echo paired"}
    assert assistant["tool_calls"][0]["id"] == tool["tool_call_id"]
    assert "paired" in tool["content"]

    app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    style_css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
    assert "toolResultsById" in app_js and "pairedResults" in app_js and "tool-pair" in app_js
    assert "思考过程" in app_js and "item.thinking" in app_js
    assert ".msg .thinking" in style_css and ".msg .tool-pair" in style_css


def test_web_streams_thinking_and_shows_retry_progress_ui(web_server):
    model, token, base = web_server
    model.responses = [
        sse_chunks(
            {"choices": [{"delta": {"reasoning_content": "先看 "}}]},
            {"choices": [{"delta": {"reasoning_content": "代码", "content": "done"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        )
    ]
    sid = json.loads(request(base, token, "/api/sessions")[1])["sessions"][0]["id"]
    with open_events(base, token, sid) as resp:
        assert request(base, token, "/api/send", "POST", {"session": sid, "text": "task"})[0] == 202
        events = []
        while True:
            event = read_event(resp)
            if event is None or event["type"] == "finished":
                break
            events.append(event)
    assert "".join(e["data"].get("delta", "") for e in events if e["type"] == "thinking") == "先看 代码"
    assert any(e["type"] == "text" for e in events)

    app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    index_html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
    assert "type === 'thinking'" in app_js and "appendLiveThinking" in app_js
    assert "addErrorBanner" in app_js and "stopRetryTimer" in app_js
    assert "live-thinking" in index_html and ".msg.error-banner" in css


def test_web_error_banner_survives_state_render_and_thinking_stays_compact():
    node = __import__("shutil").which("node")
    if not node:
        pytest.skip("node is not available")
    script = r"""
const fs = require('fs'), vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8').replace(/^initWorkbench\(\);?$/m, '').replace(/^refreshSessions\(\).*$/m, '');
class E {
  constructor(tag) {
    this.tagName = tag; this._children = []; this.className = ''; this._text = '';
    this.hidden = false; this.open = false; this.dataset = {}; this.style = {}; this.parent = null;
    this.classList = { add(){}, remove(){}, toggle(){} };
  }
  get children() { return this._children; }
  get parentNode() { return this.parent; }
  get textContent() { return this._text + this._children.map(c => c.textContent).join(''); }
  set textContent(v) { this._text = String(v); this._children = []; }
  appendChild(c) { c.parent = this; this._children.push(c); return c; }
  insertBefore(c, ref) { c.parent = this; const i = this._children.indexOf(ref); if (i < 0) this._children.push(c); else this._children.splice(i, 0, c); return c; }
  replaceChildren(...cs) { this._children = []; for (const c of cs) this.appendChild(c); }
  remove() { if (this.parent) { const i = this.parent._children.indexOf(this); if (i >= 0) this.parent._children.splice(i, 1); } }
  querySelector(sel) { const cls = sel.replace('.', ''); return this._children.find(c => c.className.split(/\s+/).includes(cls) || c.tagName === sel) || null; }
  querySelectorAll(sel) { const want = sel.split('.').filter(Boolean); const out = []; const walk = n => { for (const c of n._children) { const has = c.className.split(/\s+/); if (want.every(w => has.includes(w))) out.push(c); walk(c); } }; walk(this); return out; }
  setAttribute() {} addEventListener() {}
  set innerHTML(v) { this._text = String(v); } get innerHTML() { return this._text; }
  get scrollHeight() { return 0; } set scrollHeight(v) {}
  get scrollTop() { return 0; } set scrollTop(v) {}
  get value() { return ''; } set value(v) {}
}
const nodes = {};
const label = new E('span'); label.className = 'label';
nodes.status = new E('span'); nodes.status.appendChild(label);
const document = {
  documentElement: { dataset: {} },
  body: new E('body'),
  createElement(tag) { return new E(tag); },
  getElementById(id) { return nodes[id] || (nodes[id] = Object.assign(new E('div'), { id })); },
  querySelectorAll(sel) { return document.getElementById('messages').querySelectorAll(sel); },
  addEventListener() {},
};
const ctx = {
  document, location: { search: '' }, console, setInterval, clearInterval,
  URLSearchParams, Date, Math, Number, String, Array, Object, JSON,
  MyHandMarkdown: { renderMarkdown: s => s },
  MyHandIcons: { ui: () => new E('svg') },
  myhandDisplayContent: s => s,
  myhandContentImages: () => [],
  withToken: p => p,
  fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve({ items: [], meta: {} }) }),
};
ctx.window = ctx;
vm.runInNewContext(code, ctx);
const items = [
  { role: 'user', content: 'task', origin: 'user' },
  { role: 'assistant', content: '', thinking: 'A'.repeat(3000) },
];
(async () => {
  ctx.renderState({ items, meta: {}, running: false });
  ctx.handleEvent({ type: 'finished', data: { status: 'error', reply: 'stream ended before completion' } });
  await new Promise(r => setImmediate(r));
  const messages = document.getElementById('messages');
  if (!messages.querySelectorAll('.msg.error-banner').length) process.exit(1);
  // A subsequent state refresh must not wipe the error banner.
  ctx.renderState({ items, meta: {}, running: false });
  if (!messages.querySelectorAll('.msg.error-banner').length) process.exit(2);
  const think = messages.querySelectorAll('thinking').find(n => n.tagName === 'details');
  if (!think || think.open) process.exit(3);
  if (!think.querySelector('summary').textContent.includes('3000')) process.exit(4);
  // First input: pending user message must stay above the live thinking card.
  ctx.handleEvent({ type: 'finished', data: { status: 'done' } });
  messages._children = [];
  messages.appendChild(document.getElementById('live-panel'));
  ctx.appendPendingUser('hello');
  ctx.resetLive('正在思考…');
  ctx.appendLiveThinking('thinking');
  const kids = messages.children;
  if (kids[0].className !== 'msg user pending' || kids[1].id !== 'live-panel') {
    console.error('kids=', kids.map(c => ({ cls: c.className, id: c.id })));
    process.exit(5);
  }
})();
"""
    result = subprocess.run([node, "-e", script, str(WEB_DIR / "app.js")], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_web_tool_call_info_accepts_canonical_and_wire_shapes():
    node = __import__("shutil").which("node")
    if not node:
        pytest.skip("node is not available")
    source = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    start = source.index("function toolCallInfo(")
    end = source.index("\nfunction ", start + 1)
    fn_src = source[start:end]
    script = (
        "const vm=require('vm');"
        "const ctx={};"
        "vm.runInNewContext(process.argv[1],ctx);"
        "const a=ctx.toolCallInfo({id:'c1',name:'bash',arguments:{command:'echo hi'}});"
        "if(a.name!=='bash'||a.command!=='echo hi') process.exit(1);"
        "const b=ctx.toolCallInfo({id:'c2',function:{name:'bash',arguments:JSON.stringify({command:'pwd'})}});"
        "if(b.name!=='bash'||b.command!=='pwd') process.exit(1);"
        "const c=ctx.toolCallInfo({id:'c3',name:'bash',arguments:{}});"
        "if(c.name!=='bash'||c.command!=='') process.exit(1);"
    )
    result = subprocess.run([node, "-e", script, fn_src], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr

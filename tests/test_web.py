"""Offline tests for the local HTTP + SSE web server."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from typing import Any

import pytest

from fakes import FakeModelServer, text_response, tool_call_response
from myhand.config import load_config
from myhand.server import make_server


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

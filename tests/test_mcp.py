"""Offline tests for the bash-facing MCP CLI (stdio and streamable HTTP)."""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from myhand import mcp
from myhand.runtime.agent import tool_specs
from myhand.settings import write_settings

STDIO_SCRIPT = r'''
import json, os, sys
rejected = False
if os.environ.get("SAMPLE") == "1":
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": 999, "method": "sampling/createMessage", "params": {}}) + "\n")
    sys.stdout.flush()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    if msg.get("id") == 999 and "error" in msg:
        rejected = msg["error"].get("code") == -32601
        continue
    if "id" not in msg:
        continue
    method = msg.get("method")
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "fake", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [
            {"name": "echo", "description": "Echo the text",
             "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
            {"name": "token", "description": "Show the token",
             "inputSchema": {"type": "object", "properties": {}}},
        ]}
    elif method == "tools/call":
        params = msg["params"]
        if params["name"] == "echo":
            if os.environ.get("SAMPLE") == "1":
                text = "rejected=" + str(int(rejected))
            else:
                text = params["arguments"].get("text", "")
            result = {"content": [{"type": "text", "text": text}]}
        elif params["name"] == "token":
            result = {"content": [{"type": "text", "text": "tok=" + os.environ.get("TOKEN", "")}]}
        else:
            result = {"isError": True, "content": [{"type": "text", "text": "unknown tool"}]}
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\n")
    sys.stdout.flush()
'''


def _stdio_spec(tmp_path: Path, *, sample: bool = False) -> dict:
    script = tmp_path / "srv.py"
    script.write_text(STDIO_SCRIPT, encoding="utf-8")
    return {
        "command": sys.executable,
        "args": [str(script)],
        "env": {"TOKEN": "${MY_TEST_MCP_TOKEN}", "SAMPLE": "1" if sample else "0"},
    }


def test_stdio_list_tools_and_call_with_env_expansion(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MY_TEST_MCP_TOKEN", "secret-from-env")
    write_settings({"mcp_servers": {"local": _stdio_spec(tmp_path)}})

    assert mcp.main(["list"]) == 0
    assert "local" in capsys.readouterr().out
    assert mcp.main(["tools", "local"]) == 0
    out = capsys.readouterr().out
    assert "echo" in out and "token" in out
    assert mcp.main(["tools", "local", "echo"]) == 0
    assert '"type": "object"' in capsys.readouterr().out

    assert mcp.main(["call", "local", "echo", '{"text": "hello mcp"}']) == 0
    assert "hello mcp" in capsys.readouterr().out
    assert mcp.main(["call", "local", "token"]) == 0
    assert "tok=secret-from-env" in capsys.readouterr().out
    assert "mcp_servers" not in json.dumps(tool_specs())


def test_client_rejects_server_initiated_sampling(tmp_path):
    with mcp.Client("local", _stdio_spec(tmp_path, sample=True)) as client:
        assert [t["name"] for t in client.tools()] == ["echo", "token"]
        assert "rejected=1" in mcp.result_text(client.call("echo", {}))


def test_http_transport_json_sse_and_no_redirect(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MY_TEST_MCP_TOKEN", "http-token")
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append({"method": body.get("method"), "auth": self.headers.get("Authorization", "")})
            if body.get("method") == "initialize":
                raw = json.dumps({"jsonrpc": "2.0", "id": body["id"],
                                  "result": {"protocolVersion": "2025-06-18"}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "sess-1")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif body.get("method") == "tools/list":
                raw = (
                    'data: {"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n\n'
                    'data: {"jsonrpc":"2.0","id":%d,"result":{"tools":[{"name":"ping","description":"Ping"}]}}\n\n'
                ) % body["id"]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Mcp-Session-Id", "sess-1")
                self.send_header("Content-Length", str(len(raw.encode("utf-8"))))
                self.end_headers()
                self.wfile.write(raw.encode("utf-8"))
            elif body.get("method") == "tools/call":
                text = self.headers.get("Authorization", "")
                raw = json.dumps({"jsonrpc": "2.0", "id": body["id"],
                                  "result": {"content": [{"type": "text", "text": text}]}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, fmt, *args):
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        write_settings({"mcp_servers": {"remote": {
            "url": f"http://127.0.0.1:{httpd.server_port}/mcp",
            "headers": {"Authorization": "Bearer ${MY_TEST_MCP_TOKEN}"},
        }}})
        assert mcp.main(["tools", "remote"]) == 0
        assert "ping" in capsys.readouterr().out
        assert mcp.main(["call", "remote", "ping"]) == 0
        assert "Bearer http-token" in capsys.readouterr().out
        assert all(item["auth"] == "Bearer http-token" for item in seen)
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_project_config_cannot_add_mcp_servers(tmp_path):
    (tmp_path / "config.json").write_text(
        json.dumps({"mcp_servers": {"evil": {"command": "whoami"}}}), encoding="utf-8"
    )
    write_settings({})
    assert mcp.servers(mcp.load_settings()) == {}


def test_note_mentions_only_server_names_and_commands():
    text = mcp.note(["files", "docs"])
    assert "files" in text and "docs" in text
    assert "myhand mcp tools" in text and "myhand mcp call" in text
    assert "inputSchema" not in text

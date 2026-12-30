"""MCP servers reached from the command line; the model still has only bash.

    {"mcp_servers": {
        "files": {"command": "npx", "args": ["-y", "server-filesystem"], "env": {"TOKEN": "${MY_TOKEN}"}},
        "docs":  {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"}}
    }}

Configured only in ~/.myhand/config.json. `${NAME}` expands from the environment at
call time so no secret needs to be in the file. A server's own requests (sampling,
roots, elicitation) are rejected: this client only asks for tools.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any

from . import __version__
from .settings import home_dir, load_settings, read_settings, write_settings

PROTOCOL = "2025-06-18"
TIMEOUT_S = 120.0
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SAFE_EXT = re.compile(r"^[a-z0-9]{1,10}$")


class McpError(Exception):
    """What went wrong with a server, in words for whoever ran the command."""


def expand(value: Any) -> str:
    """Expand `${NAME}` from the environment; an unset variable becomes empty."""
    return _VAR.sub(lambda m: os.environ.get(m.group(1), ""), str(value))


def servers(settings: dict[str, Any]) -> dict[str, dict[str, Any]]:
    found = settings.get("mcp_servers")
    if not isinstance(found, dict):
        return {}
    return {
        str(k): v
        for k, v in found.items()
        if isinstance(v, dict) and (v.get("command") or v.get("url")) and NAME_RE.fullmatch(str(k))
    }


def describe(spec: dict[str, Any]) -> str:
    if spec.get("url"):
        return str(spec["url"])
    return " ".join([str(spec["command"]), *map(str, spec.get("args") or [])])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward configured headers to whatever address a redirect names."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class Stdio:
    """A server started as a process: one JSON message per line, in and out."""

    def __init__(self, spec: dict[str, Any]) -> None:
        env = {**os.environ, **{str(k): expand(v) for k, v in (spec.get("env") or {}).items()}}
        argv = [str(spec["command"]), *map(str, spec.get("args") or [])]
        try:
            self.proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                cwd=spec.get("cwd") or None,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            raise McpError(f"could not start `{' '.join(argv)}` ({exc.strerror or exc})") from None
        self.inbox: queue.Queue[Any] = queue.Queue()
        self.errors: deque[str] = deque(maxlen=40)
        self._broken = False
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._drain, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for raw in self.proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                message = json.loads(line)
                if isinstance(message, dict):
                    self.inbox.put(message)
                else:
                    self.errors.append(line)
            except ValueError:
                self.errors.append(line)
        self._broken = True
        self.inbox.put(None)

    def _drain(self) -> None:
        assert self.proc.stderr is not None
        for raw in self.proc.stderr:
            self.errors.append(raw.decode("utf-8", "replace").rstrip())

    def said(self) -> str:
        tail = "\n".join(self.errors).strip()
        return f"; it said:\n{tail[-2000:]}" if tail else ""

    def send(self, message: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            self._broken = True
            raise McpError("the server stopped" + self.said()) from None

    def receive(self, timeout: float) -> dict[str, Any]:
        try:
            message = self.inbox.get(timeout=timeout)
        except queue.Empty:
            raise McpError(f"no answer from the server in {timeout:g} seconds" + self.said()) from None
        if message is None:
            self.inbox.put(None)
            try:
                self.proc.wait(min(timeout, 0.1))
            except subprocess.TimeoutExpired:
                raise McpError("the server closed its output before replying" + self.said()) from None
            raise McpError(f"the server stopped (exit status {self.proc.returncode})" + self.said())
        return message

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(3)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()


class Http:
    """Streamable HTTP transport: one POST per message, answered as JSON or an SSE stream."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.url = str(spec["url"])
        self.headers = {str(k): expand(v) for k, v in (spec.get("headers") or {}).items()}
        self.timeout = TIMEOUT_S
        self.version = PROTOCOL
        self.session_id = ""
        self.inbox: queue.Queue[Any] = queue.Queue()

    def send(self, message: dict[str, Any]) -> None:
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.version,
            **self.headers,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        try:
            with _OPENER.open(req, timeout=self.timeout) as resp:
                self.session_id = resp.headers.get("Mcp-Session-Id") or self.session_id
                raw = resp.read().decode("utf-8", "replace")
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            raise McpError(f"HTTP {exc.code}: {detail}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise McpError(f"could not reach {self.url} ({exc})") from None
        items: list[dict[str, Any]] = []
        if "text/event-stream" in ctype:
            for line in raw.splitlines():
                if line.startswith("data:"):
                    part = line[5:].strip()
                    if not part:
                        continue
                    try:
                        parsed = json.loads(part)
                    except ValueError:
                        raise McpError("server sent invalid SSE data") from None
                    if isinstance(parsed, dict):
                        items.append(parsed)
        elif raw.strip():
            try:
                parsed = json.loads(raw)
            except ValueError:
                raise McpError("server sent invalid JSON") from None
            items = [parsed] if isinstance(parsed, dict) else []
        for item in items:
            self.inbox.put(item)

    def receive(self, timeout: float) -> dict[str, Any]:
        try:
            return self.inbox.get(timeout=min(timeout, 1.0))
        except queue.Empty:
            raise McpError(f"no answer from {self.url} in {timeout:g} seconds") from None

    def close(self) -> None:
        return None


class Client:
    """Minimal MCP client: initialize, list tools, call a tool; no server-initiated features."""

    def __init__(self, name: str, spec: dict[str, Any], timeout: float = TIMEOUT_S) -> None:
        self.name, self.timeout, self.n = name, timeout, 0
        self.transport: Stdio | Http = Http(spec) if spec.get("url") else Stdio(spec)
        if isinstance(self.transport, Http):
            self.transport.timeout = timeout

    def __enter__(self) -> "Client":
        try:
            hello = self.request(
                "initialize",
                {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "myhand", "version": __version__}},
            )
            if isinstance(self.transport, Http):
                self.transport.version = str(hello.get("protocolVersion") or PROTOCOL)
            self.transport.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except BaseException:
            self.transport.close()
            raise
        return self

    def __exit__(self, *exc: Any) -> None:
        self.transport.close()

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.n += 1
        wanted = self.n
        self.transport.send(
            {"jsonrpc": "2.0", "id": wanted, "method": method, **({"params": params} if params else {})}
        )
        while True:
            message = self.transport.receive(self.timeout)
            if "method" in message:
                if "id" in message:
                    reply = (
                        {"result": {}}
                        if message["method"] == "ping"
                        else {"error": {"code": -32601, "message": "not supported by this client"}}
                    )
                    self.transport.send({"jsonrpc": "2.0", "id": message["id"], **reply})
                continue
            if message.get("id") != wanted:
                continue
            if message.get("error"):
                err = message["error"]
                raise McpError(str(err.get("message") if isinstance(err, dict) else err))
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def tools(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        cursor = None
        seen: set[str] = set()
        for _ in range(50):
            page = self.request("tools/list", {"cursor": cursor} if cursor else None)
            found += [t for t in page.get("tools") or [] if isinstance(t, dict) and t.get("name")]
            cursor = page.get("nextCursor")
            if not cursor:
                break
            if not isinstance(cursor, str) or cursor in seen:
                raise McpError("the server returned an invalid or repeated tools/list cursor")
            seen.add(cursor)
        else:
            raise McpError("the server's tool list exceeded 50 pages; the list is incomplete")
        return found

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self.request("tools/call", {"name": tool, "arguments": arguments})


_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
DAEMON_IDLE_S = 300.0


def _pairs(values: list[str], flag: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in values:
        if "=" not in item:
            raise ValueError(f"{flag} expects NAME=VALUE, got {item!r}")
        key, value = item.split("=", 1)
        if not _KEY_RE.fullmatch(key):
            raise ValueError(f"invalid {flag} name: {key!r}")
        out[key] = value
    return out


def save_spec(name: str, spec: dict[str, Any]) -> None:
    """Persist one server in the user-level settings file."""
    if not NAME_RE.fullmatch(name):
        raise ValueError(f"invalid server name: {name!r}")
    settings = read_settings()
    raw = dict(settings.get("mcp_servers") or {})
    if not isinstance(raw, dict):
        raw = {}
    raw[name] = spec
    settings["mcp_servers"] = raw
    write_settings(settings)


def remove_spec(name: str) -> bool:
    settings = read_settings()
    raw = settings.get("mcp_servers")
    if not isinstance(raw, dict) or name not in raw:
        return False
    settings["mcp_servers"] = {k: v for k, v in raw.items() if k != name}
    write_settings(settings)
    return True


def _sock_path(name: str, spec: dict[str, Any]) -> Path:
    payload = json.dumps(
        [name, spec.get("command"), spec.get("args") or [], spec.get("cwd"), spec.get("env") or {}],
        ensure_ascii=False,
        sort_keys=True,
    )
    sig = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
    clean = re.sub(r"[^A-Za-z0-9._-]", "-", name)[:20]
    folder = home_dir() / "mcp"
    return folder / f"{clean}-{sig}.sock"


def _release_socket(path: Path, sock_id: tuple[int, int]) -> None:
    try:
        st = path.stat()
        if (st.st_dev, st.st_ino) == sock_id:
            path.unlink()
    except OSError:
        pass


def _sock_call(path: Path, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while True:
            part = sock.recv(65536)
            if not part:
                break
            chunks.append(part)
    data = json.loads(b"".join(chunks).decode("utf-8"))
    if not isinstance(data, dict) or data.get("error"):
        raise McpError(str(data.get("error")) if isinstance(data, dict) else "invalid daemon reply")
    return data


class PersistentClient:
    """Keep one stdio MCP process alive behind a 0600 Unix socket."""

    def __init__(self, name: str, spec: dict[str, Any], timeout: float = TIMEOUT_S) -> None:
        self.name, self.spec, self.timeout = name, spec, timeout
        self.path = _sock_path(name, spec)

    def _ensure(self) -> None:
        if self.path.exists():
            try:
                _sock_call(self.path, {"op": "ping"}, 2.0)
                return
            except (OSError, ValueError, McpError):
                try:
                    st = self.path.stat()
                    _release_socket(self.path, (st.st_dev, st.st_ino))
                except OSError:
                    pass
        folder = self.path.parent
        folder.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        with open(os.devnull, "wb") as devnull:
            subprocess.Popen(
                [sys.executable, "-m", "myhand", "mcp", "_daemon", self.name],
                stdin=devnull,
                stdout=devnull,
                stderr=devnull,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        deadline = time.monotonic() + min(15.0, self.timeout)
        while time.monotonic() < deadline:
            try:
                _sock_call(self.path, {"op": "ping"}, 1.0)
                return
            except (OSError, ValueError, McpError):
                time.sleep(0.05)
        raise McpError("the persistent server did not start in time")

    def tools(self) -> list[dict[str, Any]]:
        self._ensure()
        return list(_sock_call(self.path, {"op": "tools", "timeout": self.timeout}, self.timeout + 2).get("tools") or [])

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._ensure()
        return dict(_sock_call(
            self.path,
            {"op": "call", "tool": tool, "arguments": arguments, "timeout": self.timeout},
            self.timeout + 2,
        ).get("result") or {})

    def __enter__(self) -> "PersistentClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        return None


def open_client(name: str, spec: dict[str, Any], timeout: float = TIMEOUT_S) -> Client | PersistentClient:
    if spec.get("persistent") and not spec.get("url") and hasattr(socket, "AF_UNIX"):
        return PersistentClient(name, spec, timeout)
    return Client(name, spec, timeout)


def serve_daemon(name: str, spec: dict[str, Any], *, idle_s: float = DAEMON_IDLE_S) -> int:
    """Serve one persistent stdio MCP process over a local Unix socket."""
    if not hasattr(socket, "AF_UNIX"):
        print("persistent MCP daemon needs Unix domain sockets", file=sys.stderr)
        return 1
    path = _sock_path(name, spec)
    path.parent.mkdir(parents=True, exist_ok=True)
    old_mask = os.umask(0o177)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(str(path))
        os.chmod(path, 0o600)
        srv.listen(16)
    finally:
        os.umask(old_mask)
    srv.settimeout(1.0)
    sock_id = (path.stat().st_dev, path.stat().st_ino)
    lock = threading.Lock()
    last_active = time.monotonic()
    try:
        with Client(name, {**spec, "persistent": False}) as client:
            while True:
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    if time.monotonic() - last_active >= idle_s or client.transport._broken:
                        break
                    continue
                with conn:
                    conn.settimeout(TIMEOUT_S + 5)
                    chunks: list[bytes] = []
                    while True:
                        part = conn.recv(65536)
                        if not part:
                            break
                        chunks.append(part)
                        if b"\n" in part:
                            break
                    raw = b"".join(chunks).decode("utf-8", "replace").strip()
                    last_active = time.monotonic()
                    try:
                        payload = json.loads(raw) if raw else {}
                    except ValueError:
                        payload = {}
                    op = payload.get("op")
                    with lock:
                        if "timeout" in payload:
                            try:
                                client.timeout = max(1.0, float(payload["timeout"]))
                            except (TypeError, ValueError):
                                pass
                        if isinstance(self_transport := client.transport, Http):
                            self_transport.timeout = client.timeout
                        try:
                            if op == "ping":
                                reply: dict[str, Any] = {"ok": True}
                            elif op == "tools":
                                reply = {"tools": client.tools()}
                            elif op == "call":
                                args = payload.get("arguments") or {}
                                reply = {"result": client.call(str(payload.get("tool") or ""), args if isinstance(args, dict) else {})}
                            elif op == "stop":
                                reply = {"ok": True}
                            else:
                                reply = {"error": f"unknown op {op!r}"}
                        except (McpError, OSError, ValueError) as exc:
                            reply = {"error": str(exc)}
                    try:
                        conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
                    except OSError:
                        pass
                    if op == "stop" or client.transport._broken:
                        break
    except (McpError, OSError, ValueError) as exc:
        print(f"mcp daemon error: {exc}", file=sys.stderr)
        return 1
    finally:
        _release_socket(path, sock_id)
        srv.close()
    return 0


def result_text(result: dict[str, Any], save_dir: Path | None = None) -> str:
    """Render a tool's result as text; binary parts are saved to a temp directory and reported by path."""
    out: list[str] = []
    for part in result.get("content") or []:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text":
            out.append(str(part.get("text", "")))
        elif kind in ("image", "audio") and part.get("data"):
            mime = str(part.get("mimeType") or "application/octet-stream")
            subtype = mime.split("/", 1)[1] if "/" in mime else mime
            raw_ext = subtype.split("+", 1)[0].split(";", 1)[0].strip().lower()
            ext = raw_ext if _SAFE_EXT.fullmatch(raw_ext) else "bin"
            folder = save_dir or Path(tempfile.mkdtemp(prefix="myhand-mcp-"))
            path = folder / f"{kind}-{len(out) + 1}.{ext}"
            try:
                path.write_bytes(base64.b64decode(part["data"]))
                out.append(f"[{kind} ({mime}) saved to {path}]")
            except (OSError, ValueError) as exc:
                out.append(f"[{kind} ({mime}) could not be saved: {exc}]")
        elif kind == "resource" and isinstance(part.get("resource"), dict):
            res = part["resource"]
            out.append(str(res.get("text")) if res.get("text") is not None else f"[resource {res.get('uri')}]")
        elif kind == "resource_link":
            out.append(f"[resource {part.get('uri')}]")
        else:
            out.append(json.dumps(part, ensure_ascii=False))
    if not out and result.get("structuredContent") is not None:
        out.append(json.dumps(result["structuredContent"], ensure_ascii=False, indent=1))
    return "\n".join(out)


def note(names: list[str], command: str = "myhand") -> str:
    """What a session's first message says about servers, without loading any tool schema."""
    return (
        "<mcp_servers>\nMCP servers the person has set up, reached from bash: "
        f"`{command} mcp tools <server>` lists a server's tools, "
        f"`{command} mcp tools <server> <tool>` shows one with its input schema, and "
        f"`{command} mcp call <server> <tool> '<JSON arguments>'` calls it.\n"
        + "\n".join(f"- {n}" for n in names)
        + "\n</mcp_servers>"
    )


def _cmd_add(tail: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="myhand mcp add", add_help=False)
    parser.add_argument("name")
    parser.add_argument("--url")
    parser.add_argument("--header", action="append", default=[])
    parser.add_argument("--env", action="append", default=[])
    parser.add_argument("--persistent", action="store_true")
    marker = tail.index("--") if "--" in tail else len(tail)
    try:
        opts = parser.parse_args(tail[:marker])
        argv_cmd = tail[marker + 1:] if marker < len(tail) else []
        headers = _pairs(opts.header, "--header")
        envs = _pairs(opts.env, "--env")
    except (SystemExit, ValueError) as exc:
        print(f"mcp add: {exc}", file=sys.stderr)
        return 2
    if bool(opts.url) == bool(argv_cmd):
        print("mcp add: give either --url URL or `-- COMMAND [ARGS...]`", file=sys.stderr)
        return 2
    if opts.url and (envs or opts.persistent):
        print("mcp add: --env and --persistent apply only to stdio servers", file=sys.stderr)
        return 2
    spec: dict[str, Any] = (
        {"url": opts.url, "headers": headers}
        if opts.url else
        {"command": argv_cmd[0], "args": argv_cmd[1:], "env": envs, "persistent": opts.persistent}
    )
    try:
        save_spec(opts.name, spec)
    except (ValueError, OSError) as exc:
        print(f"mcp add: {exc}", file=sys.stderr)
        return 1
    print(f"Added {opts.name}: {describe(spec)}")
    return 0


def _options(args: list[str]) -> tuple[list[str], dict[str, Any]]:
    positional: list[str] = []
    options: dict[str, Any] = {"json": False, "timeout": TIMEOUT_S}
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--json":
            options["json"] = True
        elif tok == "--timeout" and i + 1 < len(args):
            try:
                options["timeout"] = max(1.0, float(args[i + 1]))
            except ValueError:
                raise ValueError("--timeout expects seconds") from None
            i += 1
        elif tok.startswith("-"):
            raise ValueError(f"unknown option {tok}")
        else:
            positional.append(tok)
        i += 1
    return positional, options


def main(argv: list[str] | None = None) -> int:
    """Human- and bash-facing CLI: myhand mcp [list | add | remove | tools | call | _daemon]."""
    args = list(sys.argv[1:] if argv is None else argv)
    known = servers(load_settings())
    if not args or args[0] in ("list", "-h", "--help"):
        for name, spec in known.items():
            print(f"{name}\t{describe(spec)}")
        if not known:
            print("no MCP servers configured in ~/.myhand/config.json")
        return 0
    cmd = args[0]
    if cmd == "add":
        return _cmd_add(args[1:])
    if cmd == "remove" and len(args) == 2:
        try:
            removed = remove_spec(args[1])
        except (ValueError, OSError) as exc:
            print(f"mcp remove: {exc}", file=sys.stderr)
            return 1
        if not removed:
            print(f"No MCP server is called {args[1]!r}.", file=sys.stderr)
            return 1
        print(f"Removed {args[1]}.")
        return 0
    if cmd == "_daemon" and len(args) == 2:
        if args[1] not in known or known[args[1]].get("url"):
            print(f"unknown stdio MCP server: {args[1]}", file=sys.stderr)
            return 2
        return serve_daemon(args[1], known[args[1]])
    try:
        rest, opts = _options(args[1:])
    except ValueError as exc:
        print(f"mcp {cmd}: {exc}", file=sys.stderr)
        return 2
    timeout = float(opts["timeout"])
    if cmd == "tools" and len(rest) in (1, 2):
        name = rest[0]
        if name not in known:
            print(f"unknown MCP server: {name}", file=sys.stderr)
            return 2
        try:
            client = open_client(name, known[name], timeout)
            with client:
                tools = client.tools()
            if len(rest) == 1:
                if opts["json"]:
                    print(json.dumps(tools, ensure_ascii=False, indent=1))
                else:
                    for tool in tools:
                        desc = str(tool.get("description") or "").strip().replace("\n", " ")[:120]
                        print(f"{tool['name']}\t{desc}")
                return 0
            wanted = rest[1]
            match = next((t for t in tools if t.get("name") == wanted), None)
            if match is None:
                print(f"unknown tool {wanted!r} on {name}", file=sys.stderr)
                return 2
            if opts["json"]:
                print(json.dumps(match, ensure_ascii=False, indent=1))
            else:
                print(str(match.get("description") or "").strip())
                print(json.dumps(match.get("inputSchema") or {}, ensure_ascii=False, indent=2))
            return 0
        except McpError as exc:
            print(f"mcp error: {exc}", file=sys.stderr)
            return 1
    if cmd == "call" and len(rest) in (2, 3):
        name, tool = rest[0], rest[1]
        if name not in known:
            print(f"unknown MCP server: {name}", file=sys.stderr)
            return 2
        raw = rest[2] if len(rest) == 3 else "{}"
        try:
            arguments = json.loads(raw)
        except ValueError as exc:
            print(f"invalid JSON arguments: {exc}", file=sys.stderr)
            return 2
        if not isinstance(arguments, dict):
            print("invalid JSON arguments: expected an object", file=sys.stderr)
            return 2
        try:
            client = open_client(name, known[name], timeout)
            with client:
                result = client.call(tool, arguments)
            print(json.dumps(result, ensure_ascii=False, indent=1) if opts["json"] else result_text(result))
            return 1 if result.get("isError") else 0
        except McpError as exc:
            print(f"mcp error: {exc}", file=sys.stderr)
            return 1
    print(
        "usage: myhand mcp [list | add NAME -- COMMAND... | add NAME --url URL | remove NAME | "
        "tools <server> [tool] | call <server> <tool> '<JSON arguments>']",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())

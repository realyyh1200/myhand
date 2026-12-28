"""Local HTTP + SSE control server for the native JS web interface."""

from __future__ import annotations

import hmac
import json
import queue
import re
import secrets
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import Config
from .control import Controller
from .runtime.agent import Agent
from .runtime.providers import Provider, get_provider

WEB_DIR = Path(__file__).resolve().parent / "web"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/markdown.js": ("markdown.js", "application/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
MAX_BODY = 1024 * 1024
# <link>/<script> tags cannot carry the URL token; these assets hold no session data.
PUBLIC_STATIC = {"/app.js", "/markdown.js", "/style.css"}
SID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class Session:
    """One controller plus its event history and SSE subscribers."""

    def __init__(self, sid: str) -> None:
        self.id = sid
        self.controller: Controller | None = None
        self.history: list[dict[str, Any]] = []
        self.subscribers: list[queue.Queue[dict[str, Any]]] = []
        self.lock = threading.Lock()

    def emit(self, event_type: str, data: Any) -> None:
        event = {"type": event_type, "data": data}
        with self.lock:
            self.history.append(event)
            subscribers = list(self.subscribers)
        for sub in subscribers:
            sub.put(event)

    def subscribe(self) -> tuple[queue.Queue[dict[str, Any]], list[dict[str, Any]]]:
        sub: queue.Queue[dict[str, Any]] = queue.Queue()
        with self.lock:
            self.subscribers.append(sub)
            snapshot = list(self.history)
        return sub, snapshot

    def unsubscribe(self, sub: queue.Queue[dict[str, Any]]) -> None:
        with self.lock:
            if sub in self.subscribers:
                self.subscribers.remove(sub)

    def state(self) -> dict[str, Any]:
        assert self.controller is not None
        agent = self.controller.agent
        return {
            "id": self.id,
            "running": self.controller.running,
            "meta": dict(agent.meta),
            "items": agent.items,
            "transcript_path": str(agent.transcript_path),
        }


class Hub:
    """Owns sessions and dispatches control operations."""

    def __init__(self, base_dir: Path, config: Config) -> None:
        self.base_dir = base_dir
        self.config = config
        self.sessions: dict[str, Session] = {}
        self.lock = threading.Lock()

    def _provider(self) -> Provider:
        cfg = self.config
        return get_provider(cfg.provider)(
            cfg.base_url,
            cfg.model,
            api_key=cfg.api_key,
            timeout_s=cfg.request_timeout_s,
            stall_s=cfg.stall_timeout_s,
            max_retries=cfg.max_retries,
            retry_base_s=cfg.retry_base_s,
        )

    @staticmethod
    def _check_sid(sid: str) -> None:
        if not SID_RE.fullmatch(sid):
            raise ValueError(f"invalid session id: {sid!r}")

    def sessions_dir(self) -> Path:
        return self.base_dir / ".myhand" / "sessions"

    def create(self, sid: str | None = None) -> Session:
        with self.lock:
            sid = sid or f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
            self._check_sid(sid)
            if sid in self.sessions:
                raise ValueError(f"session {sid} already exists")
            session = Session(sid)
            cfg = self.config
            agent = Agent(
                self.sessions_dir() / sid,
                self._provider(),
                max_turns=cfg.max_turns,
                max_cost_usd=cfg.max_cost_usd,
                default_timeout_s=cfg.bash_timeout_s,
                output_max_chars=cfg.output_max_chars,
                pricing=cfg.pricing or None,
                observer=lambda event, data, s=session: s.emit(event, data),
            )
            # A CLI-created session already has a transcript on disk; show it before the first send.
            if (self.sessions_dir() / sid / "transcript.json").exists() or agent.last_good_path.exists():
                agent.start("")
            session.controller = Controller(agent)
            self.sessions[sid] = session
            return session

    def open(self, sid: str) -> Session:
        """Open an existing session (from memory or disk), e.g. one started by the CLI."""
        self._check_sid(sid)
        with self.lock:
            existing = self.sessions.get(sid)
        return existing if existing is not None else self.create(sid)

    def get(self, sid: str | None) -> Session:
        with self.lock:
            if sid is None:
                return next(iter(self.sessions.values()))
            if sid not in self.sessions:
                raise KeyError(f"unknown session: {sid}")
            return self.sessions[sid]

    def disk_sessions(self) -> list[dict[str, Any]]:
        """Summarise session directories created by the CLI or previous web runs."""
        root = self.sessions_dir()
        if not root.is_dir():
            return []
        found: list[dict[str, Any]] = []
        for path in root.iterdir():
            if not path.is_dir() or not SID_RE.fullmatch(path.name):
                continue
            transcript = path / "transcript.json"
            last_good = path / "transcript.last_good.json"
            if not transcript.exists() and not last_good.exists():
                continue
            meta_path = path / ".state" / "meta.json"
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if not isinstance(meta, dict):
                    meta = {}
            except (OSError, ValueError):
                meta = {}
            updated = 0.0
            for candidate in (transcript, last_good):
                if candidate.exists():
                    updated = max(updated, candidate.stat().st_mtime)
            found.append({"id": path.name, "turn": meta.get("turn", 0), "updated": updated})
        found.sort(key=lambda item: item["updated"], reverse=True)
        return found

    def list_sessions(self) -> list[dict[str, Any]]:
        with self.lock:
            sessions = [dict(s.state(), open=True) for s in self.sessions.values()]
        opened = {s["id"] for s in sessions}
        sessions.extend(dict(item, open=False) for item in self.disk_sessions() if item["id"] not in opened)
        return sessions

    def send(self, sid: str, text: str) -> None:
        session = self.get(sid)
        controller = session.controller
        assert controller is not None
        if controller.running:
            session.emit("finished", {"status": "error", "reply": "session is busy"})
            return

        def worker() -> None:
            try:
                status, reply = controller.send(text)
            except Exception as exc:  # noqa: BLE001
                status, reply = "error", str(exc)
            session.emit("finished", {"status": status, "reply": reply})

        threading.Thread(target=worker, daemon=True).start()

    def interrupt(self, sid: str) -> None:
        session = self.get(sid)
        assert session.controller is not None
        session.controller.interrupt()

    def steer(self, sid: str, text: str) -> None:
        session = self.get(sid)
        assert session.controller is not None
        session.controller.steer(text)

    def rewind(self, sid: str, turn: int) -> int:
        session = self.get(sid)
        assert session.controller is not None
        removed = session.controller.rewind(turn)
        session.emit("state", session.state())
        return removed


def make_server(cwd: Path, port: int, config: Config) -> tuple[ThreadingHTTPServer, str, str]:
    """Start a 127.0.0.1-only server; return (httpd, token, url)."""
    token = secrets.token_urlsafe(16)
    hub = Hub(cwd, config)
    hub.create()

    class Handler(BaseHTTPRequestHandler):
        def _query(self) -> dict[str, list[str]]:
            return parse_qs(urlparse(self.path).query)

        def _authorized(self) -> bool:
            provided = (self._query().get("token") or [""])[0]
            if not hmac.compare_digest(provided, token):
                self.send_error(403, "forbidden")
                return False
            return True

        def _json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length > MAX_BODY:
                raise ValueError("body too large")
            data = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if not isinstance(data, dict):
                raise ValueError("expected JSON object")
            return data

        def _write_event(self, event: dict[str, Any]) -> None:
            data = json.dumps(event, ensure_ascii=False).encode("utf-8")
            self.wfile.write(b"data: " + data + b"\n\n")
            self.wfile.flush()

        def _stream(self, session: Session) -> None:
            sub, history = session.subscribe()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self._write_event({"type": "snapshot", "data": session.state()})
                for event in history:
                    self._write_event(event)
                while True:
                    try:
                        self._write_event(sub.get(timeout=10))
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                session.unsubscribe(sub)

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path not in PUBLIC_STATIC and not self._authorized():
                return
            query = self._query()
            try:
                if path == "/events":
                    self._stream(hub.get((query.get("session") or [None])[0]))
                elif path == "/api/sessions":
                    self._json(200, {"sessions": hub.list_sessions()})
                elif path == "/api/state":
                    self._json(200, hub.get((query.get("session") or [None])[0]).state())
                elif path in STATIC_FILES:
                    name, content_type = STATIC_FILES[path]
                    body = (WEB_DIR / name).read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_error(404, "not found")
            except (KeyError, OSError, ValueError) as exc:
                self._json(404, {"error": str(exc)})

        def do_POST(self) -> None:
            if not self._authorized():
                return
            path = urlparse(self.path).path
            try:
                body = self._read_body()
                if path == "/api/sessions":
                    sid = body.get("sid")
                    session = hub.open(str(sid)) if sid is not None else hub.create()
                    self._json(201, session.state())
                elif path == "/api/send":
                    hub.send(str(body.get("session")), str(body.get("text") or ""))
                    self._json(202, {"ok": True})
                elif path == "/api/interrupt":
                    hub.interrupt(str(body.get("session")))
                    self._json(200, {"ok": True})
                elif path == "/api/steer":
                    hub.steer(str(body.get("session")), str(body.get("text") or ""))
                    self._json(200, {"ok": True})
                elif path == "/api/rewind":
                    removed = hub.rewind(str(body.get("session")), int(body["turn"]))
                    self._json(200, {"removed": removed})
                else:
                    self.send_error(404, "not found")
            except (KeyError, ValueError, TypeError, RuntimeError) as exc:
                self._json(400, {"error": str(exc)})

        def log_message(self, fmt: str, *args: Any) -> None:
            # Default logging would write the token from the URL into stderr.
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{httpd.server_port}/?token={token}"
    return httpd, token, url

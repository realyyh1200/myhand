"""Local HTTP + SSE control server for the native JS web interface."""

from __future__ import annotations

import base64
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
from urllib.parse import parse_qs, quote, urlparse

from . import __version__, attachments, config_api, export, hooks, html_preview, questions, suggestions, trust, usercommands, workbench, workbench_state
from .config import Config
from .control import Controller
from .runtime.agent import Agent
from .runtime.images import BLOB_RE, freeze_image
from .runtime.osutil import SessionLocked
from .runtime.providers import PROVIDERS, Provider, get_provider

WEB_DIR = Path(__file__).resolve().parent / "web"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/markdown.js": ("markdown.js", "application/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/workbench.js": ("workbench.js", "application/javascript; charset=utf-8"),
    "/workbench.css": ("workbench.css", "text/css; charset=utf-8"),
    "/panels.js": ("panels.js", "application/javascript; charset=utf-8"),
    "/panels.css": ("panels.css", "text/css; charset=utf-8"),
    "/terminal.js": ("terminal.js", "application/javascript; charset=utf-8"),
    "/timeline.js": ("timeline.js", "application/javascript; charset=utf-8"),
    "/i18n.js": ("i18n.js", "application/javascript; charset=utf-8"),
    "/state.js": ("state.js", "application/javascript; charset=utf-8"),
    "/suggestions.js": ("suggestions.js", "application/javascript; charset=utf-8"),
    "/file-icons.js": ("file-icons.js", "application/javascript; charset=utf-8"),
    "/icons.js": ("icons.js", "application/javascript; charset=utf-8"),
    "/file-icons.css": ("file-icons.css", "text/css; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}
MAX_BODY = 1024 * 1024
MAX_IMAGE_BODY = 12 * 1024 * 1024
# <link>/<script> tags cannot carry the URL token; these assets hold no session data.
PUBLIC_STATIC = {p for p in STATIC_FILES if p not in ("/", "/index.html")} | {"/api/workbench/bootstrap.js"}
SID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
EXT_MIMES = {".png": "image/png", ".jpg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
CONTEXT_END = "\n</context>\n\n"
NEW_SESSION_TITLE = "新建会话"


def display_items(items: list[dict[str, Any]], context_prefix: str = "") -> list[dict[str, Any]]:
    """Hide the injected context block from the human UI without changing the model transcript."""
    if not items:
        return items
    first = items[0]
    content = first.get("content")
    if first.get("role") != "user" or not isinstance(content, str):
        return items
    visible = content
    if context_prefix and visible.startswith(context_prefix):
        visible = visible[len(context_prefix):]
    elif visible.startswith("<context>\n<environment>\n"):
        end = visible.find(CONTEXT_END)
        if end >= 0:
            visible = visible[end + len(CONTEXT_END):]
    if visible == content:
        return items
    shown = dict(first)
    shown["content"] = visible
    return [shown, *items[1:]]


def clip_title(line: str, limit: int = 80) -> str:
    """End an overlong first line at a word with an ellipsis."""
    if len(line) <= limit:
        return line
    cut = line[:limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:-") + "…"


def session_title(items: list[dict[str, Any]] | None, explicit: str = "") -> str:
    """Human-facing title: explicit rename, else the person's first words, else '新建会话'."""
    if explicit and explicit.strip():
        return explicit.strip()
    for item in items or []:
        if item.get("role") != "user":
            continue
        content = item.get("content")
        text = content if isinstance(content, str) else ""
        # The injected context block precedes the person's first words in the transcript.
        text = text.rsplit("</context>", 1)[-1].strip()
        if text:
            return clip_title(text.splitlines()[0].strip())
    return NEW_SESSION_TITLE


class Session:
    """One controller plus its event history and SSE subscribers."""

    def __init__(self, sid: str) -> None:
        self.id = sid
        self.controller: Controller | None = None
        self.history: list[dict[str, Any]] = []
        self.subscribers: list[queue.Queue[dict[str, Any]]] = []
        self.questions = questions.Questions()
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
            "title": session_title(agent.items, agent.meta.get("title", "")),
            "items": display_items(agent.items, agent.context_prefix),
            "transcript_path": str(agent.transcript_path),
        }


class Hub:
    """Owns sessions and dispatches control operations."""

    def __init__(self, base_dir: Path, config: Config) -> None:
        self.base_dir = base_dir
        self.config = config
        self.sessions: dict[str, Session] = {}
        self.workbench = workbench.Workbench(self)
        self.html_previews = html_preview.HtmlPreviews()
        self.lock = threading.Lock()

    def close(self) -> None:
        self.workbench.close()
        self.html_previews.close()

    def set_max_cost_usd(self, limit: float | None) -> float | None:
        """Apply a user-level cost ceiling to new and currently open sessions."""
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit <= 0:
                raise ValueError("max_cost_usd must be a positive number or null")
            limit = float(limit)
        if any(s.controller is not None and s.controller.running for s in self.sessions.values()):
            raise RuntimeError("stop the running task before changing the cost limit")
        self.config.max_cost_usd = limit
        for session in self.sessions.values():
            if session.controller is not None:
                session.controller.set_max_cost_usd(limit)
        return limit

    def reload_config(self, cfg: Config) -> None:
        """Apply GUI-saved configuration to new and currently idle sessions."""
        if any(s.controller is not None and s.controller.running for s in self.sessions.values()):
            raise RuntimeError("stop the running task before changing model configuration")
        self.config = cfg
        for session in self.sessions.values():
            if session.controller is None:
                continue
            agent = session.controller.agent
            agent.provider = self._provider()
            agent.max_turns = cfg.max_turns
            agent.max_cost_usd = cfg.max_cost_usd
            agent.default_timeout_s = cfg.bash_timeout_s
            agent.output_max_chars = cfg.output_max_chars
            agent.pricing = cfg.pricing or None
            agent.api_key_env = cfg.api_key_env
            agent.progress_updates = cfg.progress_updates
            agent.context_window = cfg.context_window
            agent.compaction = dict(cfg.compaction or {})
            agent.cache_keepalive_s = cfg.cache_keepalive_s
            agent.cache_keepalive_max = cfg.cache_keepalive_max
            agent.provider_name = cfg.provider

    def _provider(self) -> Provider:
        cfg = self.config
        return get_provider(cfg.provider)(
            cfg.base_url,
            cfg.model,
            api_key=cfg.api_key,
            **cfg.transport_settings(),
            settings=cfg.request_settings(),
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
                workdir=cfg.workdir or str(self.base_dir),
                context_prefix=trust.context_block(
                    self.base_dir,
                    project=trust.trust(self.base_dir) is True,
                    mcp_names=trust.server_names(),
                ),
                shell_env_policy=cfg.shell_environment_policy or None,
                api_key_env=cfg.api_key_env,
                interactive=True,
                progress_updates=cfg.progress_updates,
                context_window=cfg.context_window,
                compaction_cfg=cfg.compaction,
                provider_name=cfg.provider,
                cache_keepalive_s=cfg.cache_keepalive_s,
                cache_keepalive_max=cfg.cache_keepalive_max,
            )
            hooks.attach(agent, self.base_dir)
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
            items: list[dict[str, Any]] = []
            for candidate in (transcript, last_good):
                if not candidate.exists():
                    continue
                updated = max(updated, candidate.stat().st_mtime)
                if not items:
                    try:
                        loaded = json.loads(candidate.read_text(encoding="utf-8"))
                        if isinstance(loaded, list):
                            items = loaded
                    except (OSError, ValueError):
                        pass
            found.append({
                "id": path.name,
                "turn": meta.get("turn", 0),
                "updated": updated,
                "title": session_title(items, meta.get("title", "")),
                "meta": meta,
            })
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
        if text.strip().startswith("/"):
            expanded = usercommands.expand(
                self.base_dir, text, trust.trust(self.base_dir) is True, usercommands.HARNESS_COMMANDS
            )
            if expanded is None:
                session.emit("finished", {"status": "error", "reply": f"no command {text.strip().split()[0]}"})
                return
            text = expanded
        else:
            text = usercommands.expand_inline(
                self.base_dir, text, trust.trust(self.base_dir) is True, usercommands.HARNESS_COMMANDS
            )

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

    def switch_model(
        self,
        sid: str,
        model: str | None = None,
        *,
        provider: str | None = None,
        base_url: str | None = None,
    ) -> dict[str, str]:
        session = self.get(sid)
        controller = session.controller
        assert controller is not None
        state = controller.switch_model(model, provider=provider, base_url=base_url)
        session.emit("state", session.state())
        return state

    def rewind(self, sid: str, turn: int, what: str = "conversation", *, before: bool = False) -> tuple[int, dict[str, int] | None]:
        session = self.get(sid)
        assert session.controller is not None
        removed = session.controller.rewind(turn, what, before=before)
        session.emit("state", session.state())
        return removed, session.controller.last_restore

    def add_image(self, sid: str, raw: bytes, mime: str, text: str) -> Session:
        """Freeze an uploaded image into the session and append it as a user message."""
        session = self.get(sid)
        controller = session.controller
        assert controller is not None
        if controller.running:
            raise RuntimeError("session is busy")
        with session.lock:
            agent = controller.agent
            ref = freeze_image(raw, agent.session, mime=mime or None, max_bytes=self.config.image_max_bytes)
            agent.load_transcript_if_edited()
            agent.items.append({"role": "user", "content": text.strip() or "[image]", "images": [ref], "origin": "user"})
            agent.save_transcript()
            state = session.state()
        session.emit("state", state)
        return session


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

        def _raw(self, status: int, body: bytes, content_type: str, headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _query_one(self, query: dict[str, list[str]], key: str, default: str = "") -> str:
            return (query.get(key) or [default])[0]

        def _session_workdir(self, sid: str) -> Path:
            agent = hub.get(sid).controller.agent
            return Path(agent.workdir or hub.base_dir).resolve()

        def _read_body(self, limit: int = MAX_BODY) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length > limit:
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
                if path == "/api/ping":
                    active = any(
                        s.subscribers or (s.controller is not None and s.controller.running)
                        for s in hub.sessions.values()
                    )
                    self._json(200, {"ok": True, "version": __version__, "active": active})
                elif path == "/api/shutdown":
                    self._json(200, {"ok": True})
                    threading.Thread(target=httpd.shutdown, daemon=True).start()
                elif path == "/events":
                    self._stream(hub.get((query.get("session") or [None])[0]))
                elif path == "/api/sessions":
                    self._json(200, {"sessions": hub.list_sessions()})
                elif path == "/api/trust":
                    level = trust.trust(hub.base_dir)
                    self._json(
                        200,
                        {
                            "trust": "trusted" if level is True else "untrusted" if level is False else None,
                            "project": trust.project_key(hub.base_dir),
                            "needs_trust": level is None and trust.has_project_files(hub.base_dir),
                        },
                    )
                elif path == "/api/state":
                    self._json(200, hub.get((query.get("session") or [None])[0]).state())
                elif path == "/api/config":
                    self._json(200, config_api.overview(hub.config))
                elif path == "/api/model":
                    session = hub.get((query.get("session") or [None])[0])
                    assert session.controller is not None
                    provider = session.controller.agent.provider
                    current = getattr(provider, "model", "")
                    self._json(
                        200,
                        {
                            "provider": session.controller.agent._provider_name(),
                            "model": current,
                            "base_url": getattr(provider, "base_url", ""),
                            "providers": sorted(PROVIDERS),
                            "models": config_api.suggested_models(
                                session.controller.agent._provider_name(),
                                getattr(provider, "base_url", ""),
                                current,
                            ),
                            "running": session.controller.running,
                        },
                    )
                elif path == "/api/trace":
                    session = hub.get((query.get("session") or [None])[0])
                    assert session.controller is not None
                    self._json(200, {"trace": session.controller.agent.trace.read()})
                elif path == "/api/blob":
                    sid = (query.get("session") or [""])[0]
                    blob = (query.get("blob") or [""])[0]
                    Hub._check_sid(sid)
                    if not BLOB_RE.fullmatch(blob):
                        raise ValueError("invalid image blob")
                    content_type = EXT_MIMES[Path(blob).suffix]
                    body = (hub.sessions_dir() / sid / blob).read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif path == "/api/workbench/bootstrap.js":
                    values = json.dumps(workbench_state.read(), ensure_ascii=True).replace("<", "\\u003c")
                    self._raw(200, ("window.myhandSavedState=" + values + ";").encode("utf-8"),
                              "text/javascript; charset=utf-8")
                elif path.startswith("/api/workbench/"):
                    action = path[len("/api/workbench/"):]
                    data = {k: v[0] for k, v in query.items()}
                    self._json(200, hub.workbench.get(action, data))
                elif path.startswith("/api/preview/"):
                    target = hub.html_previews.get(path[len("/api/preview/"):])
                    if target is None:
                        raise KeyError("preview not found")
                    self._raw(200, target.read_bytes()[:2 * attachments.TEXT_MAX], "text/html; charset=utf-8",
                              {"Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data: blob:"})
                elif path == "/api/commands":
                    self._json(200, hub.workbench.get("commands"))
                elif path == "/api/search":
                    self._json(200, hub.workbench.get("search", {"q": self._query_one(query, "q")}))
                elif path == "/api/files":
                    self._json(200, hub.workbench.get("files-search", {
                        "session": self._query_one(query, "session"), "q": self._query_one(query, "q"),
                    }))
                elif path.startswith("/api/sessions/"):
                    parts = path[len("/api/sessions/"):].split("/")
                    if len(parts) != 2:
                        raise KeyError("not found")
                    sid, action = parts
                    Hub._check_sid(sid)
                    session = hub.get(sid)
                    assert session.controller is not None
                    agent = session.controller.agent
                    sdir, workdir = agent.session, self._session_workdir(sid)
                    if action == "changes":
                        self._json(200, session.controller.changes(
                            self._query_one(query, "commit") or None, self._query_one(query, "to") or None))
                    elif action == "context":
                        self._json(200, session.controller.context())
                    elif action == "rewind-preview":
                        raw = self._query_one(query, "n", "-1")
                        self._json(200, session.controller.rewind_preview(
                            int(raw) if raw.lstrip("-").isdigit() else -1))
                    elif action == "suggestions":
                        self._json(200, {"suggestion": suggestions.Suggestions(sdir).saved()
                                         or {"turn": 0, "status": "empty", "text": ""}})
                    elif action == "questions":
                        self._json(200, {"questions": session.questions.snapshot()})
                    elif action == "export":
                        fmt = self._query_one(query, "format", "html")
                        if fmt not in ("md", "markdown", "html"):
                            raise ValueError("invalid export format")
                        md = fmt in ("md", "markdown")
                        text = export.export_markdown(sdir) if md else export.export_html(sdir)
                        ext = "md" if md else "html"
                        self._raw(200, text.encode("utf-8"),
                                  "text/markdown; charset=utf-8" if md else "text/html; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="myhand-{sid}.{ext}"',
                                   "Content-Security-Policy": "sandbox"})
                    elif action in ("file-info", "file-preview", "download", "pdf", "file"):
                        target = attachments.linked_file(sdir, self._query_one(query, "path"), workdir=workdir)
                        if action == "file-info":
                            self._json(200, attachments.linked_file_info(target))
                        elif action == "file-preview":
                            info = attachments.file_preview(target)
                            if info["kind"] == "html":
                                info["preview_url"] = hub.html_previews.url(target)
                            self._json(200, info)
                        elif action == "download":
                            if target.stat().st_size > attachments.DOWNLOAD_MAX:
                                raise ValueError("file too large")
                            self._raw(200, target.read_bytes(), "application/octet-stream", {
                                "Content-Disposition": "attachment; filename*=UTF-8''" + quote(target.name, safe=""),
                                "Content-Security-Policy": "sandbox; default-src 'none'; frame-ancestors 'none'",
                            })
                        elif action == "pdf":
                            info = attachments.file_preview(target)
                            if info["kind"] != "pdf":
                                raise ValueError("not a PDF")
                            self._raw(200, target.read_bytes()[:30_000_001], "application/pdf",
                                      {"Content-Disposition": "inline",
                                       "Content-Security-Policy": "sandbox; frame-ancestors 'self'"})
                        else:
                            ext = target.suffix.lower()
                            if ext not in attachments.IMAGE_MIMES or target.stat().st_size > attachments.IMAGE_MAX:
                                raise ValueError("unsupported image")
                            self._raw(200, target.read_bytes(), attachments.IMAGE_MIMES[ext])
                    else:
                        self.send_error(404, "not found")
                elif path in STATIC_FILES:
                    name, content_type = STATIC_FILES[path]
                    body = (WEB_DIR / name).read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    # Local server: always revalidate so UI edits show up on refresh.
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_error(404, "not found")
            except (ValueError, workbench.WorkbenchError) as exc:
                self._json(getattr(exc, "status", 400), {"error": str(exc)})
            except (KeyError, OSError) as exc:
                self._json(404, {"error": str(exc)})

        def do_POST(self) -> None:
            if not self._authorized():
                return
            path = urlparse(self.path).path
            try:
                body = self._read_body(MAX_IMAGE_BODY if path == "/api/image" else MAX_BODY)
                if path == "/api/image":
                    raw = base64.b64decode(str(body.get("data") or ""), validate=True)
                    session = hub.add_image(
                        str(body.get("session") or ""),
                        raw,
                        str(body.get("mime") or ""),
                        str(body.get("text") or ""),
                    )
                    self._json(201, session.state())
                elif path == "/api/trust":
                    trusted = bool(body["trusted"])
                    trust.set_trust(hub.base_dir, trusted)
                    self._json(200, {"ok": True, "trust": trusted})
                elif path == "/api/sessions":
                    if trust.trust(hub.base_dir) is None and trust.has_project_files(hub.base_dir):
                        self._json(
                            409,
                            {
                                "error": "Do you trust the files in this folder?",
                                "code": "needs_trust",
                                "project": trust.project_key(hub.base_dir),
                            },
                        )
                        return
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
                elif path == "/api/config":
                    settings, cfg = config_api.validate_merged(body)
                    try:
                        hub.reload_config(cfg)
                    except RuntimeError as exc:
                        raise workbench.WorkbenchError(409, str(exc)) from None
                    config_api.commit(settings, cfg)
                    self._json(200, config_api.overview(hub.config))
                elif path == "/api/config/check":
                    _settings, cfg = config_api.validate_merged(body) if body else (None, hub.config)
                    self._json(200, config_api.check(cfg))
                elif path == "/api/model":
                    model = body.get("model")
                    provider = body.get("provider")
                    base_url = body.get("base_url")
                    state = hub.switch_model(
                        str(body.get("session")),
                        None if model is None else str(model),
                        provider=None if provider is None else str(provider),
                        base_url=None if base_url is None else str(base_url),
                    )
                    self._json(200, {"ok": True, **state})
                elif path == "/api/rewind":
                    what = str(body.get("what") or "conversation")
                    before = bool(body.get("before"))
                    removed, restore = hub.rewind(str(body.get("session")), int(body["turn"]), what, before=before)
                    self._json(200, {"removed": removed, "what": what, "before": before, "restore": restore})
                elif path.startswith("/api/workbench/"):
                    action = path[len("/api/workbench/"):]
                    self._json(200, hub.workbench.post(action, body))
                elif path.startswith("/api/sessions/"):
                    parts = path[len("/api/sessions/"):].split("/")
                    if len(parts) != 2:
                        raise KeyError("not found")
                    sid, action = parts
                    Hub._check_sid(sid)
                    session = hub.get(sid)
                    assert session.controller is not None
                    agent = session.controller.agent
                    if action == "questions":
                        ok = session.questions.answer(str(body.get("key") or ""), body.get("answers"))
                        self._json(200, {"ok": ok, "questions": session.questions.snapshot()})
                    elif action == "file-action":
                        target = attachments.linked_file(
                            agent.session, str(body.get("path") or ""), workdir=self._session_workdir(sid))
                        op = str(body.get("action") or "")
                        url = (hub.html_previews.url(target)
                               if op == "browser" and target.suffix.lower() in attachments.HTML_FILES else "")
                        attachments.file_action(
                            target, op, editor=str(body.get("editor") or "code"), browser_url=url)
                        self._json(200, {"ok": True, "preview_url": url})
                    else:
                        self.send_error(404, "not found")
                else:
                    self.send_error(404, "not found")
            except SessionLocked as exc:
                self._json(409, {"error": str(exc)})
            except workbench.WorkbenchError as exc:
                self._json(exc.status, {"error": str(exc)})
            except (KeyError, ValueError, TypeError, RuntimeError) as exc:
                self._json(400, {"error": str(exc)})

        def log_message(self, fmt: str, *args: Any) -> None:
            # Default logging would write the token from the URL into stderr.
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    original_close = httpd.server_close

    def close_all() -> None:
        original_close()
        hub.close()

    httpd.server_close = close_all  # type: ignore[method-assign]
    url = f"http://127.0.0.1:{httpd.server_port}/?token={token}"
    return httpd, token, url

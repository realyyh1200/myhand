"""Background local web server: one service per user home, with idle shutdown."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import __version__
from .config import Config
from .settings import home_dir

DEFAULT_IDLE_S = 600.0
START_TIMEOUT_S = 15.0
_LOG_MAX = 5_000_000
_STATE_FILE = "web.json"
_LOG_FILE = "web.log"


def state_path() -> Path:
    return home_dir() / _STATE_FILE


def build_id() -> str:
    """Fingerprint package files so a code upgrade replaces the running daemon."""
    digest = hashlib.sha256()
    if getattr(sys, "frozen", False):
        # In a PyInstaller bundle the .py files live inside the PYZ archive; the
        # executable and packaged web assets are the only readable fingerprint.
        digest.update(b"frozen:" + __version__.encode("utf-8"))
        try:
            stat = Path(sys.executable).stat()
            digest.update(f"{stat.st_size}:{stat.st_mtime_ns}".encode("ascii"))
        except OSError:
            digest.update(sys.executable.encode("utf-8"))
    else:
        root = Path(__file__).resolve().parent
        for folder in (root, root / "web"):
            if not folder.is_dir():
                continue
            for path in sorted(folder.iterdir()):
                if path.is_file() and path.suffix in {".py", ".js", ".css", ".html", ".md"}:
                    digest.update(path.name.encode("utf-8"))
                    try:
                        digest.update(path.read_bytes())
                    except OSError:
                        pass
    return digest.hexdigest()[:12]


def read_state() -> dict[str, Any] | None:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_state(data: dict[str, Any]) -> None:
    home = home_dir()
    home.mkdir(parents=True, exist_ok=True)
    body = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
    path = state_path()
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, body)
    finally:
        os.close(fd)
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _clear_state(expected_pid: int | None = None) -> None:
    current = read_state()
    if current is None or (expected_pid is not None and current.get("pid") != expected_pid):
        return
    try:
        state_path().unlink()
    except OSError:
        pass


def _with_token(url: str, token: str) -> str:
    return url if "token=" in url else url + ("&" if "?" in url else "?") + "token=" + token


def _endpoint(url: str, path: str) -> str:
    return url.split("?", 1)[0].rstrip("/") + path


def _get(url: str, token: str, timeout: float = 2.0) -> dict[str, Any] | None:
    try:
        req = urllib.request.Request(_with_token(url, token))
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except (OSError, ValueError, urllib.error.HTTPError):
        return None


def _post(url: str, token: str, body: dict[str, Any] | None = None, timeout: float = 2.0) -> bool:
    try:
        raw = json.dumps(body or {}).encode("utf-8")
        req = urllib.request.Request(
            _with_token(url, token),
            data=raw,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
            return True
    except (OSError, ValueError, urllib.error.HTTPError):
        return False


def _rotate_log() -> Path:
    home = home_dir()
    home.mkdir(parents=True, exist_ok=True)
    path = home / _LOG_FILE
    try:
        if path.is_file() and path.stat().st_size > _LOG_MAX:
            path.replace(home / f"{_LOG_FILE}.1")
    except OSError:
        pass
    return path


def _busy(url: str, token: str) -> bool:
    info = _get(_endpoint(url, "/api/sessions"), token)
    if not info:
        return False
    return any(bool(item.get("running")) for item in info.get("sessions") or [])


def ensure(cwd: Path, cfg: Config, *, idle_s: float = DEFAULT_IDLE_S) -> dict[str, Any]:
    """Reuse a live daemon on the same build, or start one detached."""
    build = build_id()
    current = read_state()
    if current:
        url, token = str(current.get("url") or ""), str(current.get("token") or "")
        if url and token and _get(_endpoint(url, "/api/ping"), token):
            if current.get("build") == build:
                return {"url": url, "version": __version__, "reused": True, "stale": False}
            busy = _busy(url, token)
            _get(_endpoint(url, "/api/shutdown"), token)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and _get(_endpoint(url, "/api/ping"), token):
                time.sleep(0.05)
            if busy:
                return {
                    "url": url,
                    "version": __version__,
                    "reused": True,
                    "stale": True,
                }
    env = os.environ.copy()
    env["MYHAND_WEB_IDLE_S"] = str(idle_s)
    log = _rotate_log()
    cmd = [sys.executable]
    if not getattr(sys, "frozen", False):
        cmd += ["-m", "myhand"]
    cmd += ["web", "--daemon", "--port", "0", "--no-open"]
    with log.open("ab") as fh:
        subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=fh,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline:
        started = read_state()
        url, token = str((started or {}).get("url") or ""), str((started or {}).get("token") or "")
        if url and token and (started or {}).get("build") == build and _get(_endpoint(url, "/api/ping"), token):
            return {"url": url, "version": __version__, "reused": False, "stale": False}
        time.sleep(0.05)
    raise RuntimeError("the background web server did not start in time; see " + str(log))


def serve(cwd: Path, cfg: Config, port: int = 0, *, idle_s: float | None = None) -> int:
    """Serve the local web interface until shutdown, idle timeout or Ctrl-C."""
    from .server import make_server

    if idle_s is None:
        idle_s = float(os.environ.get("MYHAND_WEB_IDLE_S") or DEFAULT_IDLE_S)
    httpd, token, url = make_server(cwd, port, cfg)
    state = {
        "url": url,
        "token": token,
        "pid": os.getpid(),
        "build": build_id(),
        "version": __version__,
        "started": time.time(),
    }
    _write_state(state)
    last_active = time.monotonic()

    def idle_watch() -> None:
        nonlocal last_active
        while True:
            time.sleep(1.0)
            try:
                info = _get(_endpoint(url, "/api/ping"), token, timeout=1.0)
                if info and info.get("active"):
                    last_active = time.monotonic()
            except (OSError, ValueError, urllib.error.HTTPError):
                pass
            if idle_s > 0 and time.monotonic() - last_active >= idle_s:
                threading.Thread(target=httpd.shutdown, daemon=True).start()
                return

    watcher = threading.Thread(target=idle_watch, daemon=True)
    watcher.start()
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        _clear_state(os.getpid())
        httpd.server_close()
    return 0

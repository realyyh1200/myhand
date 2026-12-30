"""The person's workbench: files, Git, terminals and UI state; never part of model context."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

from . import __version__, attachments, tui, workbench_state
from .runtime.safepath import OutsideRoot, check_within
from .settings import home_dir, read_settings, write_settings
from .terminals import Terminal

GIT = ["git", "-c", "credential.interactive=false"]
READ_ONLY_GIT = [*GIT, "-c", "core.pager=cat", "-c", "diff.external=", "-c", "core.fsmonitor=false"]
MAX_FILES = 2000
MAX_DIFF = 400_000
MAX_TERMINALS = 12
SID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class WorkbenchError(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


def inside(base: Path, rel: str | None = None) -> Path:
    try:
        target = (base / (rel or "")).resolve()
        return check_within(base.resolve(), target, allow_root=True)
    except (OutsideRoot, OSError):
        raise WorkbenchError(400, "path outside workspace") from None


def run_git(args: list[str], cwd: Path, *, readonly: bool = True, timeout: float = 20.0) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        proc = subprocess.run(
            [*(READ_ONLY_GIT if readonly else GIT), *args],
            cwd=str(cwd), env=env, capture_output=True, text=True, errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorkbenchError(400, f"git error: {exc}") from None
    return proc.stdout + (("\n" + proc.stderr) if proc.returncode and proc.stderr else "")


class Workbench:
    """Human-side backend for the Web workbench."""

    def __init__(self, hub: Any) -> None:
        self.hub = hub
        self.terminals: dict[str, Terminal] = {}
        self.lock = threading.RLock()

    def close(self) -> None:
        with self.lock:
            for term in list(self.terminals.values()):
                term.close()
            self.terminals.clear()

    def terminals_running(self) -> bool:
        with self.lock:
            return bool(self.terminals)

    def _session(self, sid: str | None) -> tuple[Path, Path]:
        if sid is None or sid == "":
            return self.hub.sessions_dir(), self.hub.base_dir.resolve()
        if not SID_RE.fullmatch(str(sid)):
            raise WorkbenchError(400, "invalid session id")
        session = self.hub.sessions_dir() / str(sid)
        if not session.is_dir():
            if sid not in self.hub.sessions:
                raise WorkbenchError(404, "session not found")
            session.mkdir(parents=True, exist_ok=True)
        state = session / ".state" / "meta.json"
        workdir = self.hub.base_dir
        try:
            meta = json.loads(state.read_text(encoding="utf-8"))
            if meta.get("workdir"):
                workdir = Path(str(meta["workdir"]))
        except (OSError, ValueError):
            pass
        return session, workdir.resolve()

    def _files(self, root: Path, rel: str = "", *, changed_only: bool = False) -> dict[str, Any]:
        base = inside(root, rel)
        if not base.is_dir():
            raise WorkbenchError(404, "directory not found")
        changed: set[str] = set()
        if changed_only and (root / ".git").exists():
            changed = {line[3:].strip() for line in run_git(["status", "--porcelain"], root).splitlines()
                       if len(line) > 3}
        items: list[dict[str, Any]] = []
        for entry in sorted(base.iterdir()):
            if entry.name.startswith(".") and entry.name != ".gitignore" and not rel:
                continue
            if entry.is_symlink():
                continue
            subrel = (Path(rel) / entry.name).as_posix() if rel else entry.name
            if changed_only and subrel not in changed and not any(c.startswith(subrel + "/") for c in changed):
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            items.append({
                "name": entry.name, "path": subrel, "dir": entry.is_dir(),
                "size": 0 if entry.is_dir() else st.st_size, "mtime": st.st_mtime,
            })
            if len(items) >= MAX_FILES:
                break
        return {"path": rel, "items": items, "truncated": len(items) >= MAX_FILES}

    def _git(self, cwd: Path) -> dict[str, Any]:
        if not (cwd / ".git").exists() and not run_git(["rev-parse", "--is-inside-work-tree"], cwd.parent).strip():
            return {"repo": False}
        branch = run_git(["branch", "--show-current"], cwd).strip()
        status = [line for line in run_git(["status", "--porcelain"], cwd).splitlines() if line.strip()]
        commits = [line for line in run_git(["log", "--oneline", "-20"], cwd).splitlines() if line.strip()]
        branches = [line.strip().lstrip("* ") for line in run_git(["branch"], cwd).splitlines() if line.strip()]
        remotes = [line for line in run_git(["remote", "-v"], cwd).splitlines() if line.strip()]
        return {
            "repo": True, "branch": branch, "status": status, "commits": commits,
            "branches": branches, "remotes": remotes,
        }

    def _terminals(self, sid: str | None, data: dict[str, Any]) -> dict[str, Any]:
        after = int(data.get("after") or 0)
        owner = sid or ""
        with self.lock:
            terms = [t.read(after) for t in self.terminals.values() if not owner or t.owner == owner]
        return {"terminals": terms}

    def _tasks(self) -> dict[str, Any]:
        from .server import session_title

        rows: list[dict[str, Any]] = []
        for sid, session in list(self.hub.sessions.items()):
            ctrl = session.controller
            state = session.state()
            rows.append({
                "id": sid, "running": bool(ctrl and ctrl.running),
                "title": state.get("title") or session_title(state.get("items"), state.get("meta", {}).get("title", "")),
                "turn": state.get("meta", {}).get("turn", 0),
            })
        return {"tasks": rows}

    def _usage(self) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        root = self.hub.sessions_dir()
        if root.is_dir():
            for entry in root.iterdir():
                meta = entry / ".state" / "meta.json"
                if not meta.is_file():
                    continue
                try:
                    data = json.loads(meta.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                rows.append({
                    "id": entry.name,
                    "calls": int(data.get("model_calls") or 0),
                    "input": int(data.get("input_tokens") or 0),
                    "cached": int(data.get("cached_tokens") or 0),
                    "output": int(data.get("output_tokens") or 0),
                    "cost": float(data.get("cost_usd") or 0.0),
                })
        rows.sort(key=lambda r: -r["input"])
        return {"usage": rows}

    def _settings(self) -> dict[str, Any]:
        saved = read_settings()
        return {
            "theme": saved.get("theme") or "auto",
            "progress_updates": saved.get("progress_updates"),
            "next_question": saved.get("next_question"),
            "editor": saved.get("editor") or "code",
            "max_cost_usd": self.hub.config.max_cost_usd,
        }

    def _commands(self) -> dict[str, Any]:
        from . import repl
        return {
            "commands": [
                {"name": "/" + n, "group": group, "about": about}
                for n, (group, about, _fn) in repl.COMMANDS.items()
            ]
        }

    def _search(self, q: str) -> dict[str, Any]:
        needle = str(q or "").strip().lower()
        hits: list[dict[str, Any]] = []
        root = self.hub.sessions_dir()
        if needle and root.is_dir():
            for entry in root.iterdir():
                transcript = entry / "transcript.json"
                if not transcript.is_file():
                    continue
                try:
                    items = json.loads(transcript.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(items, list):
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    content = str(item.get("content") or "")
                    if needle in content.lower():
                        hits.append({
                            "session": entry.name,
                            "role": item.get("role", ""),
                            "snippet": content[:240],
                        })
                        break
        return {"hits": hits[:50]}

    def _trash(self) -> dict[str, Any]:
        folder = home_dir() / "trash"
        rows: list[dict[str, Any]] = []
        if folder.is_dir():
            for entry in folder.iterdir():
                try:
                    st = entry.stat()
                except OSError:
                    continue
                rows.append({"name": entry.name, "path": str(entry), "size": st.st_size, "mtime": st.st_mtime})
        rows.sort(key=lambda r: -r["mtime"])
        return {"items": rows[:100]}

    def get(self, action: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        data = data or {}
        if action == "state":
            return {"state": workbench_state.read()}
        if action == "health":
            home = home_dir()
            return {
                "version": __version__, "pid": os.getpid(), "build": __version__,
                "home": str(home), "directory": str(self.hub.base_dir),
                "terminals": len(self.terminals),
                "disk_bytes": sum(p.stat().st_size for p in home.rglob("*") if p.is_file()) if home.is_dir() else 0,
            }
        if action == "shortcuts":
            return {"shortcuts": [{"key": k, "description": v} for k, v in tui.SHORTCUTS]}
        if action == "tasks":
            return self._tasks()
        if action == "usage":
            return self._usage()
        if action == "settings":
            return self._settings()
        if action == "commands":
            return self._commands()
        if action == "search":
            return self._search(data.get("q"))
        if action == "trash":
            return self._trash()
        if action == "files-search":
            _session, workdir = self._session(data.get("session"))
            q = str(data.get("q") or "").strip().lower()
            hits: list[str] = []
            if q:
                for base, dirs, names in os.walk(workdir):
                    dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", "__pycache__", ".venv")]
                    for name in names:
                        if q in name.lower():
                            rel = Path(base, name).relative_to(workdir).as_posix()
                            hits.append(rel)
                            if len(hits) >= 40:
                                return {"files": hits, "truncated": True}
            return {"files": hits, "truncated": False}
        if action == "terminals":
            return self._terminals(data.get("session"), data)
        if action == "appearance":
            settings = read_settings()
            return {"theme": settings.get("theme") or "auto"}
        sid = data.get("session")
        if action in ("files", "git", "git-diff", "git-commit"):
            _session, workdir = self._session(sid)
            if action == "files":
                return self._files(workdir, str(data.get("path") or ""),
                                   changed_only=bool(data.get("changed")))
            if action == "git":
                return self._git(workdir)
            if action == "git-diff":
                diff = run_git(["diff", "--", str(data.get("path") or "")], workdir)
                return {"diff": diff[:MAX_DIFF], "truncated": len(diff) > MAX_DIFF}
            return {"commits": self._git(workdir)["commits"]}
        raise WorkbenchError(404, f"unknown workbench action {action!r}")

    def post(self, action: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        data = data or {}
        if action == "state":
            changes = data.get("changes") or {}
            return {"state": workbench_state.patch(
                changes, str(data.get("client") or ""), int(data.get("seq") or 0)
            )}
        if action == "appearance":
            settings = read_settings()
            theme = str(data.get("theme") or "auto")
            if theme not in ("auto", "dark", "light"):
                raise WorkbenchError(400, "invalid theme")
            settings["theme"] = theme
            write_settings(settings)
            return {"theme": theme}
        if action == "settings":
            settings = read_settings()
            allowed = {
                "theme": ("auto", "dark", "light"),
                "progress_updates": (None, True, False),
                "next_question": (None, True, False),
                "max_cost_usd": None,
            }
            changes: dict[str, Any] = {}
            for key, value in data.items():
                if key not in allowed:
                    raise WorkbenchError(400, f"unsupported setting: {key}")
                if key != "max_cost_usd" and value not in allowed[key]:
                    raise WorkbenchError(400, f"unsupported setting: {key}")
                changes[key] = value
            if "max_cost_usd" in changes:
                try:
                    changes["max_cost_usd"] = self.hub.set_max_cost_usd(changes["max_cost_usd"])
                except ValueError as exc:
                    raise WorkbenchError(400, str(exc)) from None
                except RuntimeError as exc:
                    raise WorkbenchError(409, str(exc)) from None
            settings.update(changes)
            write_settings(settings)
            return self._settings()
        if action == "terminal":
            op = str(data.get("op") or "")
            sid = data.get("session") or ""
            with self.lock:
                if op == "start":
                    _session, workdir = self._session(sid or None)
                    owned = [t for t in self.terminals.values() if t.owner == sid]
                    if len(owned) >= MAX_TERMINALS:
                        raise WorkbenchError(400, f"at most {MAX_TERMINALS} terminals per session")
                    term = Terminal(
                        workdir, sid, name=str(data.get("name") or "")[:60],
                        rows=int(data.get("rows") or 30), cols=int(data.get("cols") or 100),
                        shell_env_policy=self.hub.config.shell_environment_policy or None,
                    )
                    self.terminals[term.id] = term
                    if data.get("command"):
                        term.write(str(data["command"]).strip() + "\r")
                    return {"terminal": term.read(0)}
                tid = str(data.get("id") or "")
                term = self.terminals.get(tid)
                if term is None:
                    raise WorkbenchError(404, "terminal not found")
                if op == "input":
                    term.write(str(data.get("data") or ""))
                    return {"ok": True}
                if op == "resize":
                    term.resize(int(data.get("rows") or 30), int(data.get("cols") or 100))
                    return {"ok": True}
                if op == "close":
                    term.close()
                    self.terminals.pop(tid, None)
                    return {"ok": True}
        if action == "git":
            _session, workdir = self._session(data.get("session"))
            op = str(data.get("op") or "")
            allowed = {
                "stage": ["add", "--", "."], "unstage": ["reset"],
                "commit": ["commit", "-m", ""], "fetch": ["fetch"], "pull": ["pull"],
            }
            if op not in allowed:
                raise WorkbenchError(400, "unsupported git operation")
            args = list(allowed[op])
            if op == "commit":
                msg = str(data.get("message") or "").strip()
                if not msg:
                    raise WorkbenchError(400, "commit message required")
                args[-1] = msg
            return {"output": run_git(args, workdir, readonly=False)}
        if action in ("restore", "put-back"):
            path = Path(str(data.get("path") or "")).expanduser().resolve()
            trash = home_dir() / "trash"
            try:
                check_within(trash, path)
            except OutsideRoot:
                raise WorkbenchError(400, "not in trash") from None
            target = Path(str(data.get("to") or "")).expanduser().resolve()
            if target.exists():
                raise WorkbenchError(400, "destination already exists")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(target))
            return {"ok": True, "to": str(target)}
        if action == "file-action":
            session, workdir = self._session(data.get("session"))
            path = attachments.linked_file(session, str(data.get("path") or ""), workdir=workdir)
            op = str(data.get("action") or "")
            browser_url = ""
            if op == "browser" and path.suffix.lower() in attachments.HTML_FILES:
                browser_url = self.hub.html_previews.url(path)
            attachments.file_action(path, op, editor=str(data.get("editor") or "code"), browser_url=browser_url)
            return {"ok": True, "preview_url": browser_url}
        raise WorkbenchError(404, f"unknown workbench action {action!r}")

"""Private git-backed snapshots for reversible file rewinds (FreeHand style).

A private git repository under `~/.myhand/snapshots/` has its work tree set to
the user's `workdir` via `--git-dir` + `--work-tree`. Each turn records a
"before" commit and an "after" commit in the session's `snapshots.json`.
Rewinding computes each turn's diff and takes those changes back newest-first,
preserving unrelated edits and refusing to overwrite conflicting ones.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path, PurePath
from typing import Any, Callable, Iterator

try:
    from .osutil import SessionLock
except ImportError:
    # Task containers copy runtime/*.py flat, with no parent package.
    from osutil import SessionLock

TIMEOUT_S = 30
MAX_FILE_BYTES = 1024 * 1024
ALWAYS_LEFT_OUT = (
    ".venv/", "venv/", "node_modules/", "__pycache__/", "*.pyc",
    ".mypy_cache/", ".pytest_cache/", ".ruff_cache/", ".tox/",
    ".DS_Store", ".myhand/", "dist/", "build/",
)
GIT = (
    "git", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false",
    "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false",
)
IDENTITY = ["-c", "user.name=myhand", "-c", "user.email=myhand@localhost"]
INDEX_NAME = "snapshots.json"


class SnapshotError(RuntimeError):
    """A snapshot or restore could not be completed safely."""


class SnapshotConflict(SnapshotError):
    """Someone changed the same lines a turn changed; nothing was restored."""

    def __init__(self, paths: list[str]) -> None:
        self.paths = paths
        shown = ", ".join(paths[:10]) + (f" and {len(paths) - 10} more" if len(paths) > 10 else "")
        super().__init__(f"{shown} changed after the agent edited them; nothing was restored")


def store_for(workdir: Path, home: str | Path | None = None) -> Path:
    """The private snapshot repository shared by every session working in `workdir`."""
    root = Path(home) if home else Path(os.environ.get("MYHAND_HOME") or (Path.home() / ".myhand"))
    resolved = workdir.resolve()
    key = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]
    return root / "snapshots" / f"{resolved.name or 'root'}-{key}"


def _at_root(folder: PurePath) -> bool:
    return folder.is_absolute() and folder.parent == folder


def _literal(path: str) -> str:
    return "".join("\\" + ch if ch in "!#[]*?\\" else ch for ch in path)


class SnapshotStore:
    """Owns the private git repository and one session's checkpoint index."""

    def __init__(self, workdir: str | Path, state_dir: str | Path, *, home: str | Path | None = None) -> None:
        self.workdir = Path(workdir).resolve()
        self.index = Path(state_dir) / INDEX_NAME
        self.git_dir = store_for(self.workdir, home)
        self.disabled: str | None = None
        self.overwritten: tuple[str, list[str]] | None = None
        self._thread_lock = threading.RLock()
        self._file_lock = SessionLock(self.git_dir / "myhand.lock")
        resolved = self.workdir.resolve()
        if resolved == Path.home().resolve() or _at_root(resolved):
            self.disabled = f"undo is disabled when working directly in {resolved}"
            self._permanent_disabled = True
        else:
            self._permanent_disabled = False

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with self._thread_lock:
            acquired = False
            for _ in range(30):
                if self._file_lock.acquire():
                    acquired = True
                    break
                time.sleep(0.05)
            if not acquired:
                raise SnapshotError("snapshot repository is busy")
            try:
                stale = self.git_dir / "index.lock"
                if stale.exists():
                    try:
                        stale.unlink()
                    except OSError:
                        pass
                yield
            finally:
                self._file_lock.release()

    def _command(self, *args: str) -> list[str]:
        return [
            *GIT, *IDENTITY,
            f"--git-dir={self.git_dir}",
            f"--work-tree={self.workdir}",
            *args,
        ]

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        with self._locked():
            try:
                out = subprocess.run(
                    self._command(*args),
                    cwd=self.workdir,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=TIMEOUT_S,
                    env=env,
                )
            except FileNotFoundError as exc:
                self.disabled = "git is not installed"
                raise SnapshotError("git is not installed") from exc
            except subprocess.TimeoutExpired as exc:
                self.disabled = "snapshot timed out"
                raise SnapshotError("snapshot timed out") from exc
        if check and out.returncode != 0:
            raise SnapshotError((out.stderr or out.stdout).strip()[:500])
        return out

    def _bytes(self, *args: str) -> bytes:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        with self._locked():
            try:
                out = subprocess.run(
                    self._command(*args), cwd=self.workdir,
                    capture_output=True, timeout=TIMEOUT_S, env=env,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise SnapshotError(f"git {' '.join(args)} failed: {exc}") from exc
        if out.returncode != 0:
            raise SnapshotError(out.stderr.decode("utf-8", errors="replace").strip()[:500])
        return out.stdout

    def _borrow_objects(self) -> None:
        """Read-only borrow of the project's git objects when workdir is a git repo."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        try:
            out = subprocess.run(
                [*GIT, "rev-parse", "--git-common-dir"], cwd=self.workdir,
                capture_output=True, text=True, timeout=TIMEOUT_S, env=env,
            )
        except (OSError, subprocess.SubprocessError):
            return
        common = out.stdout.strip() if out.returncode == 0 else ""
        objects = (self.workdir / common).resolve() / "objects" if common else None
        if objects and objects.is_dir() and objects.resolve() != (self.git_dir / "objects").resolve():
            info = self.git_dir / "objects" / "info"
            info.mkdir(parents=True, exist_ok=True)
            (info / "alternates").write_text(str(objects) + "\n", encoding="utf-8", newline="\n")

    def _ensure_init(self) -> None:
        if (self.git_dir / "HEAD").exists():
            return
        self.git_dir.mkdir(parents=True, exist_ok=True)
        self._git("init", "-q")
        info = self.git_dir / "info"
        info.mkdir(exist_ok=True)
        with open(info / "exclude", "a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(ALWAYS_LEFT_OUT) + "\n")
        (self.git_dir / "workdir").write_text(str(self.workdir) + "\n", encoding="utf-8")
        self._borrow_objects()

    def _leave_out_large(self) -> None:
        """Permanently exclude untracked files over MAX_FILE_BYTES (once out, always out)."""
        raw = self._git("ls-files", "--others", "--exclude-standard", "-z").stdout
        big = []
        for path in raw.split("\0"):
            if not path:
                continue
            try:
                if (self.workdir / path).stat().st_size > MAX_FILE_BYTES:
                    big.append(path)
            except OSError:
                continue
        if big:
            with open(self.git_dir / "info" / "exclude", "a", encoding="utf-8", newline="\n") as fh:
                for path in big:
                    fh.write("/" + _literal(path) + "\n")

    def _commit(self, message: str) -> str:
        with self._locked():
            self._ensure_init()
            self._leave_out_large()
            self._git("add", "-A", "--", ".")
            self._git("commit", "-q", "--allow-empty", "--no-verify", "-m", message)
            return self._git("rev-parse", "HEAD").stdout.strip()

    def _entries(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self.index.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _save_entries(self, entries: list[dict[str, Any]]) -> None:
        tmp = self.index.with_name(f".{INDEX_NAME}.{os.getpid()}.tmp")
        try:
            tmp.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            os.replace(tmp, self.index)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def checkpoint_async(
        self,
        label: str,
        then: Callable[[str | None], None],
        *,
        after: threading.Event | None = None,
        turn: int | None = None,
    ) -> threading.Event:
        """Take a checkpoint in the background so the first model call does not wait."""
        done = threading.Event()

        def run() -> None:
            try:
                if after is not None:
                    after.wait()
                commit: str | None = None
                try:
                    commit = self.checkpoint(label, turn=turn)
                finally:
                    then(commit)
            finally:
                done.set()

        threading.Thread(target=run, name="myhand-snapshot", daemon=True).start()
        return done

    def checkpoint(self, label: str, *, turn: int | None = None) -> str | None:
        """Commit the current files as the 'before' checkpoint of a turn."""
        if self._permanent_disabled:
            return None
        try:
            commit = self._commit(f"before: {label[:200]}")
        except SnapshotError as exc:
            self.disabled = str(exc)
            return None
        self.disabled = None
        with self._locked():
            entries = self._entries()
            entries.append({"commit": commit, "label": label[:200], "time": time.time(), "turn": turn})
            self._save_entries(entries)
        return commit

    def capture(self, turn: int) -> int:
        """Synchronous checkpoint for `turn` (compatibility helper); returns skipped count."""
        self.checkpoint(f"turn {turn}", turn=turn)
        return 0

    def finish(self, commit: str | None, *, end: str | None = None, turn: int | None = None) -> None:
        """Record the 'after' commit of a turn so its diff can be attributed later."""
        if not commit:
            return
        with self._locked():
            if end is None:
                try:
                    end = self._commit(f"after: turn {turn}")
                except SnapshotError:
                    end = commit
            entries = self._entries()
            for entry in entries:
                if entry.get("commit") == commit:
                    entry.update(end=end, end_time=time.time())
                    if turn is not None:
                        entry["turn"] = turn
            self._save_entries(entries)

    def available_turns(self) -> list[int]:
        return sorted({int(e["turn"]) for e in self._entries() if e.get("turn") is not None})

    def _pairs(self, raw: str) -> list[tuple[str, str]]:
        parts = raw.split("\0")
        return [(parts[i], parts[i + 1]) for i in range(0, len(parts) - 1, 2)]

    def _tree(self, commit: str, paths: set[str]) -> dict[str, tuple[str, str]]:
        found: dict[str, tuple[str, str]] = {}
        ordered = sorted(paths)
        for start in range(0, len(ordered), 100):
            group = ordered[start:start + 100]
            raw = self._git("ls-tree", "-r", "-z", "--full-tree", commit, "--", *group).stdout
            for row in raw.split("\0"):
                if not row:
                    continue
                meta, _, path = row.partition("\t")
                if path in paths:
                    mode, _, oid = meta.split(" ")
                    found[path] = (mode, oid)
        return found

    def _text(self, version: Any) -> bytes | None:
        if isinstance(version, bytes):
            return version if b"\0" not in version else None
        if isinstance(version, tuple):
            return self._blob(version)
        return None

    def _blob(self, version: tuple[str, str]) -> bytes | None:
        if version[0] not in {"100644", "100755"}:
            return None
        data = self._bytes("cat-file", "blob", version[1])
        return data if b"\0" not in data else None

    def _merge_text(self, ours: Any, base: Any, theirs: Any) -> bytes | None:
        texts = [self._text(v) for v in (ours, base, theirs)]
        if any(t is None for t in texts):
            return None
        with tempfile.TemporaryDirectory(prefix="myhand-merge-") as tmp:
            names = []
            for name, data in zip(("current", "turn-end", "turn-start"), texts):
                path = Path(tmp) / name
                path.write_bytes(data or b"")
                names.append(str(path))
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            with self._locked():
                out = subprocess.run(
                    [*GIT, "merge-file", "-p", *names], capture_output=True, timeout=TIMEOUT_S, env=env
                )
            return out.stdout if out.returncode == 0 else None

    def _plan(self, targets: list[dict[str, Any]], now: str) -> list[tuple[str, str, Any]]:
        owned: set[str] = set()
        for entry in targets:
            raw = self._git(
                "diff", "--name-status", "--no-renames", "-z", entry["commit"], entry["end"]
            ).stdout
            owned.update(path for _, path in self._pairs(raw))
        trees = {
            commit: self._tree(commit, owned)
            for commit in {now, *(e[key] for e in targets for key in ("commit", "end"))}
        }
        steps: list[tuple[str, str, Any]] = []
        for path in sorted(owned):
            result = trees[now].get(path)
            how = "restore"
            for entry in reversed(targets):
                before = trees[entry["commit"]].get(path)
                after = trees[entry["end"]].get(path)
                if before == after:
                    continue
                if result == after:
                    result = before
                    continue
                merged = self._merge_text(result, after, before)
                if merged is None:
                    how, result = "conflict", trees[targets[0]["commit"]].get(path)
                    break
                result, how = merged, "kept"
            if result != trees[now].get(path):
                steps.append((path, how, result))
        return steps

    def _safe_target(self, path: str) -> bool:
        rel = Path(path)
        if rel.is_absolute() or ".." in rel.parts:
            return False
        if any(part in {".git", ".myhand", ".venv", "node_modules"} or part.endswith(".egg-info")
               for part in rel.parts):
            return False
        cur = self.workdir
        for part in rel.parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                return False
        target = self.workdir / rel
        if target.is_symlink():
            return False
        if target.is_dir():
            if (target / ".git").exists():
                return False
            return not any(target.iterdir())
        return True

    def _prune_empty(self) -> None:
        if not self.workdir.is_dir():
            return
        dirs = sorted(
            (p for p in self.workdir.rglob("*") if p.is_dir() and not p.is_symlink()),
            key=lambda p: len(p.parts),
            reverse=True,
        )
        for path in dirs:
            rel = path.relative_to(self.workdir)
            if any(part in {".git", ".myhand", ".venv", "node_modules"} or part.endswith(".egg-info")
                   for part in rel.parts):
                continue
            try:
                if not any(path.iterdir()):
                    path.rmdir()
            except OSError:
                pass

    def _apply(self, steps: list[tuple[str, str, Any]], *, force: bool = False, now: str) -> list[tuple[str, str]]:
        conflicts = [path for path, how, _ in steps if how == "conflict"]
        if conflicts and not force:
            raise SnapshotConflict(conflicts)
        changes: list[tuple[str, str]] = []
        for path, _how, result in steps:
            if not self._safe_target(path):
                raise SnapshotError(f"refusing to restore unsafe path: {path}")
            target = self.workdir / path
            if result is None:
                if target.is_file():
                    target.unlink()
                    changes.append(("D", path))
            else:
                data = self._blob(result) if isinstance(result, tuple) else result
                if data is None:
                    raise SnapshotError(f"cannot restore non-regular file: {path}")
                if target.is_dir():
                    target.rmdir()
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                changes.append(("M", path))
        self._prune_empty()
        self.overwritten = (now, conflicts) if conflicts else None
        return changes

    def restore(self, turn: int, *, force: bool = False) -> dict[str, Any]:
        """Take back the file changes of `turn` and every later turn, newest-first."""
        with self._locked():
            entries = self._entries()
            if turn <= 0:
                # Rewind to before turn 1: take back every recorded turn.
                at = 0
            else:
                exact = next((i for i, e in enumerate(entries) if e.get("turn") == turn), None)
                if exact is not None:
                    at = exact
                else:
                    candidates = [
                        i for i, e in enumerate(entries)
                        if e.get("turn") is not None and int(e["turn"]) <= turn
                    ]
                    if not candidates:
                        raise SnapshotError(f"no file snapshot available at or before turn {turn}")
                    at = candidates[-1]
            targets = [e for e in entries[at:] if e.get("end")]
            if not targets:
                raise SnapshotError(f"no completed file snapshot for turn {turn}")
            now = self._commit("before safe restore")
            steps = self._plan(targets, now)
            changes = self._apply(steps, force=force, now=now)
            self._save_entries(entries[:at])
            return {
                "restored": sum(1 for status, _ in changes if status == "M"),
                "removed": sum(1 for status, _ in changes if status == "D"),
                "skipped": 0,
                "snapshot_turn": 0 if turn <= 0 else targets[0].get("turn"),
                "changes": changes,
            }

    def restore_to(self, turn: int, *, force: bool = False) -> dict[str, Any]:
        return self.restore(turn, force=force)

    def changes(self, commit: str | None = None, to: str | None = None) -> dict[str, Any]:
        """Files changed between two checkpoints (defaults: first 'before' and latest 'after')."""
        entries = self._entries()
        if commit is None:
            commit = next((e["commit"] for e in entries if e.get("commit")), None)
        if to is None:
            to = next((e["end"] for e in reversed(entries) if e.get("end")), None)
        if not commit or not to:
            return {"files": [], "from": commit, "to": to}
        try:
            raw = self._git("diff", "--name-status", "-z", commit, to, check=False).stdout
        except SnapshotError as exc:
            return {"files": [], "from": commit, "to": to, "error": str(exc)}
        rows = raw.split("\0")
        files: list[dict[str, str]] = []
        for i in range(0, len(rows) - 1, 3):
            status, path = rows[i], rows[i + 1]
            if path:
                files.append({"status": status[:1], "path": path})
        return {"files": files, "from": commit, "to": to}

    def diff(self, path: str, commit: str | None = None, to: str | None = None) -> str:
        entries = self._entries()
        commit = commit or next((e["commit"] for e in entries if e.get("commit")), None)
        to = to or next((e["end"] for e in reversed(entries) if e.get("end")), None)
        if not commit or not to:
            return ""
        try:
            return self._git("diff", commit, to, "--", path, check=False).stdout[:400_000]
        except SnapshotError:
            return ""

    def rewind_preview(self, turn: int) -> dict[str, Any]:
        """Which recorded file changes would be undone when rewinding to *turn*."""
        entries = self._entries()
        if turn <= 0:
            at = 0
        else:
            exact = next((i for i, e in enumerate(entries) if e.get("turn") == turn), None)
            if exact is not None:
                at = exact
            else:
                candidates = [i for i, e in enumerate(entries)
                              if e.get("turn") is not None and int(e["turn"]) <= turn]
                at = candidates[-1] if candidates else len(entries)
        targets = [e for e in entries[at:] if e.get("end")]
        return {"turn": turn, "entries": len(targets), "available_turns": self.available_turns()}

    def summary(self) -> dict[str, Any]:
        return {"workdir": str(self.workdir), "turns": self.available_turns(), "disabled": self.disabled}

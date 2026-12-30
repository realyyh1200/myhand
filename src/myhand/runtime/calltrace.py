"""Append-only per-session logs for humans; never shown to the model.

CallTrace: metadata-only `log/trace.jsonl` (no credentials or message content).
Journal: human-facing event log `log/journal.jsonl` (compaction events with archive paths).
ContentTrace: content-addressed record of context edits, kept outside the session tree
(`trace_dir()`), so the model is never pointed at the context it removed.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any


class CallTrace:
    """Write one compact JSON line per model call to `log/trace.jsonl`."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def record(self, entry: dict[str, Any]) -> None:
        row = {"ts": round(time.time(), 3), **entry}
        line = json.dumps(row, ensure_ascii=False)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def read(self, limit: int = 50) -> list[dict[str, Any]]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in lines[-limit:]:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
        return out


def trace_dir(root: str | Path) -> Path:
    """Where the content trace lives: outside the session tree, never shown to the model."""
    root = Path(root)
    home = Path(os.environ.get("MYHAND_HOME") or (Path.home() / ".myhand"))
    if root.parent.name == "sessions":
        return home / "trace" / root.name
    return root.parent / f".{root.name}.trace"


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def blob_hash(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


class Journal:
    """Append-only human-facing event log inside a session (`log/journal.jsonl`)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def record(self, kind: str, turn: int, **fields: Any) -> dict[str, Any]:
        row = {"ts": round(time.time(), 3), "turn": turn, "kind": kind, **fields}
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return row

    def read(self) -> list[dict[str, Any]]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in lines:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
        return out


class ContentTrace:
    """Lossless, content-addressed record of what context edits removed and added.

    `blobs.jsonl` stores every distinct JSON value once, keyed by sha256 of its canonical JSON.
    `events.jsonl` records each edit with the hashes it removed, added and the list after it.
    """

    def __init__(self, directory: str | Path) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.blobs = self.dir / "blobs.jsonl"
        self.events = self.dir / "events.jsonl"
        self.seen: set[str] = set()
        self._lock = threading.Lock()
        if self.blobs.is_file():
            for line in self.blobs.read_text(encoding="utf-8").splitlines():
                if line.startswith('{"h":"'):
                    self.seen.add(line[6:70])

    def put(self, value: Any) -> str:
        text = _canonical(value)
        h = hashlib.sha256(text.encode("utf-8")).hexdigest()
        with self._lock:
            if h not in self.seen:
                with self.blobs.open("a", encoding="utf-8") as fh:
                    fh.write(f'{{"h":"{h}","v":{text}}}\n')
                self.seen.add(h)
        return h

    def edit(self, turn: int, when: str, old: list[dict[str, Any]], new: list[dict[str, Any]]) -> dict[str, Any]:
        before, after = [self.put(it) for it in old], [self.put(it) for it in new]
        in_before, in_after = set(before), set(after)
        rec = {
            "kind": "edit",
            "ts": round(time.time(), 3),
            "turn": turn,
            "when": when,
            "removed": [h for h in before if h not in in_after],
            "added": [h for h in after if h not in in_before],
            "after": after,
        }
        with self._lock:
            with self.events.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    def read_blobs(self) -> dict[str, Any]:
        return _read_field(self.blobs, "h", "v")

    def read_edits(self) -> list[dict[str, Any]]:
        return _read_records(self.events)


def _read_records(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _read_field(path: Path, key: str, value_field: str) -> dict[str, Any]:
    return {rec[key]: rec[value_field] for rec in _read_records(path)
            if isinstance(rec.get(key), str) and value_field in rec}


class RequestTrace:
    """Exact JSON request bodies sent to the model, kept outside the session tree.

    `bodies.jsonl` stores each distinct body once by sha256; `requests.jsonl` numbers
    every HTTP attempt so `myhand trace --request N` can rebuild what was sent.
    """

    def __init__(self, directory: str | Path) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.bodies = self.dir / "bodies.jsonl"
        self.requests_file = self.dir / "requests.jsonl"
        self._lock = threading.Lock()

    def record(self, turn: int, body: dict[str, Any]) -> int:
        canonical = _canonical(body)
        h = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with self._lock:
            try:
                seen = {line[6:70] for line in self.bodies.read_text(encoding="utf-8").splitlines()
                        if line.startswith('{"h":"')}
            except OSError:
                seen = set()
            if h not in seen:
                with self.bodies.open("a", encoding="utf-8") as fh:
                    fh.write(f'{{"h":"{h}","v":{canonical}}}\n')
            records = self.read()
            n = (max((int(r.get("n") or 0) for r in records), default=0) + 1)
            with self.requests_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(
                    {"n": n, "turn": turn, "hash": h, "ts": round(time.time(), 3)},
                    ensure_ascii=False,
                ) + "\n")
        return n

    def read(self) -> list[dict[str, Any]]:
        return _read_records(self.requests_file)

    def body(self, n: int) -> dict[str, Any] | None:
        rec = next((r for r in self.read() if r.get("n") == n), None)
        if rec is None:
            return None
        found = _read_field(self.bodies, "h", "v").get(str(rec.get("hash")))
        return found if isinstance(found, dict) else None

    def check(self, n: int) -> bool:
        body = self.body(n)
        rec = next((r for r in self.read() if r.get("n") == n), None)
        return bool(body is not None and rec is not None and blob_hash(body) == rec.get("hash"))

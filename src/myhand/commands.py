"""Human-facing CLI commands: sessions, status, doctor, stats, gc, check and trace."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import __version__, daemon, mcp, skills, stats, trust
from .config import Config
from .runtime.agent import find_bash
from .runtime.calltrace import ContentTrace, Journal, RequestTrace, blob_hash, trace_dir
from .runtime.providers import ModelError, get_provider
from .runtime.safepath import OutsideRoot, check_within, remove as safe_remove
from .runtime.snapshots import SnapshotStore
from .settings import SettingsError, home_dir, read_settings, settings_path

SID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
BLOB_RE = re.compile(r"image-blobs/[A-Za-z0-9._-]+")


def sessions_dir(cwd: Path, cfg: Config) -> Path:
    return Path(cfg.session_dir) if cfg.session_dir else cwd / ".myhand" / "sessions"


def find_session(root: Path, ident: str) -> Path | None:
    """Resolve an exact session id or a unique prefix, staying inside *root*."""
    if not SID_RE.fullmatch(ident) or not root.is_dir():
        return None
    try:
        check_within(root.parent, root)
    except OutsideRoot:
        return None
    entries = [p for p in root.iterdir() if p.is_dir() and SID_RE.fullmatch(p.name)]
    exact = [p for p in entries if p.name == ident]
    matches = exact or [p for p in entries if p.name.startswith(ident)]
    if len(matches) != 1:
        return None
    try:
        return check_within(root, matches[0])
    except OutsideRoot:
        return None


def latest_session(root: Path) -> Path | None:
    if not root.is_dir():
        return None
    entries = [p for p in root.iterdir() if p.is_dir() and (p / "transcript.json").is_file()]
    if not entries:
        return None
    return max(entries, key=lambda p: p.stat().st_mtime)


def target_session_root(args: Any, cwd: Path, cfg: Config) -> Path:
    """Session root for read-only commands: explicit --session wins over config/cwd."""
    explicit = getattr(args, "session", None)
    if explicit:
        return Path(explicit).expanduser().parent
    return sessions_dir(cwd, cfg)


def session_roots(cwd: Path, cfg: Config) -> list[Path]:
    """Directories that may hold sessions, in search order."""
    roots: list[Path] = []
    for item in (sessions_dir(cwd, cfg), home_dir() / "sessions"):
        if item not in roots:
            roots.append(item)
    return roots


def resolve_session(cwd: Path, cfg: Config, ident: str) -> Path | None:
    """Resolve a session ID or unique prefix across all known session roots."""
    if not SID_RE.fullmatch(ident):
        return None
    matches: list[Path] = []
    for base in session_roots(cwd, cfg):
        if not base.is_dir():
            continue
        for entry in base.iterdir():
            if entry.is_dir() and SID_RE.fullmatch(entry.name) and (entry / "transcript.json").is_file():
                matches.append(entry)
    exact = [p for p in matches if p.name == ident]
    hits = exact or [p for p in matches if p.name.startswith(ident)]
    return hits[0] if len(hits) == 1 else None


def recent_session(cwd: Path, cfg: Config) -> Path | None:
    """Most recently updated session in this directory, else in the shared home dir."""
    candidates = [p for root in session_roots(cwd, cfg) for p in (latest_session(root),) if p is not None]
    return max(candidates, key=lambda p: p.stat().st_mtime) if candidates else None


def fork_session(source: Path, cwd: Path, cfg: Config) -> Path:
    """Copy a session into a new directory so continuing starts a branch; original stays intact."""
    root = source.parent
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(3).hex()
    target = root / stamp
    target.mkdir(parents=True, exist_ok=False)
    for name in ("transcript.json", "config.json", "prompt.md"):
        item = source / name
        if item.is_file():
            shutil.copy2(item, target / name)
    for folder in ("image-blobs", "log"):
        item = source / folder
        if item.is_dir():
            shutil.copytree(item, target / folder)
    state = source / ".state" / "meta.json"
    if state.is_file():
        try:
            meta = json.loads(state.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        meta["status"] = "idle"
        meta["finish_summary"] = None
        meta["branch_of"] = source.name
        meta["updated"] = time.time()
        dest = target / ".state" / "meta.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


def session_info(path: Path) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    try:
        loaded = json.loads((path / ".state" / "meta.json").read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            meta = loaded
    except (OSError, ValueError):
        pass
    title = ""
    try:
        items = json.loads((path / "transcript.json").read_text(encoding="utf-8"))
        if isinstance(items, list):
            title = next((str(i.get("content") or "") for i in items if i.get("role") == "user"), "")
    except (OSError, ValueError):
        pass
    return {
        "id": path.name,
        "updated": path.stat().st_mtime,
        "meta": meta,
        "title": title.strip().splitlines()[0][:70] if title.strip() else "(untitled)",
    }


def _fmt_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _dir_bytes(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def _read_transcript(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads((path / "transcript.json").read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def export_markdown(path: Path) -> str:
    lines = [f"# Session {path.name}", ""]
    for item in _read_transcript(path):
        role = str(item.get("role") or "unknown")
        content = str(item.get("content") or "")
        lines.append(f"## {role}")
        lines.append("")
        if content:
            lines.append(content)
        for call in item.get("tool_calls") or []:
            if isinstance(call, dict):
                lines.append("```bash")
                lines.append(str((call.get("arguments") or {}).get("command") or ""))
                lines.append("```")
        lines.append("")
    return "\n".join(lines)


def export_html(path: Path) -> str:
    blocks: list[str] = []
    for item in _read_transcript(path):
        role = str(item.get("role") or "unknown")
        content = str(item.get("content") or "")
        if not content and not item.get("tool_calls"):
            continue
        cmd = ""
        for call in item.get("tool_calls") or []:
            if isinstance(call, dict):
                cmd = str((call.get("arguments") or {}).get("command") or "")
        body = html.escape(content)
        if cmd:
            body += f"\n<pre class=\"cmd\">$ {html.escape(cmd)}</pre>"
        cls = html.escape(role, quote=True)
        blocks.append(f'<div class="msg {cls}"><b>{html.escape(role)}</b><div>{body}</div></div>')
    css = (
        "body{font:15px/1.6 system-ui,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;"
        "color:#222;background:#fff}"
        "h1{font-size:1.3rem}.msg{border-left:3px solid #ccc;padding:.4rem .9rem;margin:.8rem 0;"
        "white-space:pre-wrap;word-break:break-word}.msg b{font-size:.75rem;text-transform:uppercase;"
        "letter-spacing:.06em;color:#666}"
        ".user{border-color:#2563eb}.assistant{border-color:#16a34a}.tool{border-color:#d97706}"
        ".harness{border-color:#999;color:#666;font-size:.85rem}.cmd{background:#f4f4f5;padding:.5rem;overflow:auto}"
    )
    return (
        "<!doctype html><html lang=\"zh\"><meta charset=\"utf-8\">"
        f"<title>Session {html.escape(path.name)}</title><style>{css}</style>"
        f"<h1>Session {html.escape(path.name)}</h1>{''.join(blocks)}</html>\n"
    )


def cmd_sessions(args: Any, cfg: Config, cwd: Path) -> int:
    root = sessions_dir(cwd, cfg)
    if args.action in ("export", "rm"):
        path = find_session(root, args.id or "")
        if path is None:
            print(f"no single session matches {args.id!r}", file=sys.stderr)
            return 1
        if args.action == "export":
            as_html = args.html or bool(args.output and args.output.lower().endswith((".html", ".htm")))
            text = export_html(path) if as_html else export_markdown(path)
            if args.output:
                Path(args.output).write_text(text, encoding="utf-8")
                print(f"Exported to {args.output}")
            else:
                print(text, end="")
            return 0
        if not args.yes:
            try:
                answer = input(f"Delete session {path.name}? [y/N] ").strip().lower()
            except EOFError:
                answer = ""
            if answer != "y":
                print("nothing was deleted (use -y)", file=sys.stderr)
                return 1
        try:
            safe_remove(root, path)
        except (OutsideRoot, OSError) as exc:
            print(f"could not delete session: {exc}", file=sys.stderr)
            return 1
        print(f"Deleted {path.name}")
        return 0

    roots = [root]
    if args.all:
        other = home_dir() / "sessions"
        if other != root and other.is_dir():
            roots.append(other)
    rows: list[tuple[Path, dict[str, Any]]] = []
    for base in roots:
        if not base.is_dir():
            continue
        for entry in base.iterdir():
            if entry.is_dir() and SID_RE.fullmatch(entry.name) and (entry / "transcript.json").is_file():
                rows.append((base, session_info(entry)))
    rows.sort(key=lambda pair: pair[1]["updated"], reverse=True)
    for base, info in rows[: args.limit]:
        meta = info["meta"]
        when = datetime.fromtimestamp(info["updated"]).strftime("%Y-%m-%d %H:%M")
        where = f"  {base}" if len(roots) > 1 else ""
        print(
            f"{info['id']}  {when}  {meta.get('model_calls', 0):>4} calls  "
            f"{meta.get('input_tokens', 0) / 1e6:>6.2f}M in  {info['title']}{where}"
        )
    if not rows:
        print("No sessions here yet.")
    return 0


def cmd_skills(args: Any, cfg: Config, cwd: Path) -> int:
    trusted = trust.trust(cwd) is True
    found = skills.skills(cwd, project=trusted)
    for item in found:
        flag = "" if item["model_invocation"] else "  (human only)"
        print(f"{item['name']}  {item['description'][:100]}{flag}\n    {item['path']}")
    if not found:
        print("No skills. A skill is a directory with a SKILL.md that opens with `name:` and `description:`, in:")
        for folder in skills.skill_dirs(cwd, project=trusted):
            print(f"  {folder}")
    if not trusted:
        print("This folder is not trusted, so its own skills are left out.")
    return 0


def cmd_status(cfg: Config, cwd: Path) -> int:
    try:
        settings = read_settings()
    except SettingsError:
        settings = {}
    print(f"provider: {cfg.provider}")
    print(f"model: {cfg.model}")
    print(f"base_url: {cfg.base_url}")
    print(f"api_key_env: {cfg.api_key_env} (set={bool(cfg.api_key)})")
    print(f"home: {home_dir()}")
    print(f"settings: {settings_path()}")
    print(f"workdir: {cfg.workdir or str(cwd)}")
    print(f"session: {sessions_dir(cwd, cfg)}")
    print(f"max_cost_usd: {cfg.max_cost_usd if cfg.max_cost_usd is not None else 'unset'}")
    print(f"pricing: {'configured' if cfg.pricing else 'unset (cost unknown)'}")
    level = trust.trust(cwd)
    print(f"trust: {'trusted' if level is True else 'untrusted' if level is False else 'undecided'}")
    names = list(mcp.servers(settings))
    print(f"mcp_servers: {', '.join(names) if names else 'none'}")
    return 0


def cmd_doctor(cfg: Config, cwd: Path) -> int:
    ok = True

    def row(passed: bool | None, label: str, detail: str) -> None:
        nonlocal ok
        if passed is False:
            ok = False
        mark = "✓" if passed is True else "!" if passed is None else "✗"
        print(f"  {mark} {label:<14} {detail}")

    print(f"MyHand doctor (Python {sys.version.split()[0]}, {sys.platform})")
    py = sys.version_info
    row(py >= (3, 13), "python", f"{py.major}.{py.minor}.{py.micro}" + ("" if py >= (3, 13) else " (need >=3.13)"))
    git = shutil.which("git")
    row(bool(git), "git", git or "not found (file snapshots disabled)")
    shell = find_bash()
    row(bool(shell), "bash", shell or "not found on PATH")
    try:
        read_settings()
        row(True, "settings", str(settings_path()))
    except SettingsError as exc:
        row(False, "settings", str(exc))
    local = (urlparse(cfg.base_url).hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}
    row(bool(cfg.api_key) or local, "credentials",
        f"configured via {cfg.api_key_env}" if cfg.api_key else
        "no API key set" + (" (local endpoint)" if local else ""))
    cfg_file = settings_path()
    if cfg_file.is_file() and os.name != "nt":
        mode = stat.S_IMODE(cfg_file.stat().st_mode)
        row((mode & 0o077) == 0, "permissions", f"config mode {oct(mode)}" +
            ("" if (mode & 0o077) == 0 else " (too open; chmod 600)"))
    home = home_dir().resolve()
    at_root = home.parent == home
    row(not at_root, "home", f"{home}" + (" (root/home disabled for snapshots)" if at_root else ""))
    work = cwd.resolve()
    bad_work = work == Path.home().resolve() or work.parent == work
    row(not bad_work, "workdir", f"{work}" + (" (snapshots disabled)" if bad_work else ""))
    try:
        store = SnapshotStore(work, home / ".state")
        row(store.disabled is None, "snapshots",
            str(store.git_dir) + (f" ({store.disabled})" if store.disabled else ""))
    except (OSError, RuntimeError) as exc:
        row(None, "snapshots", str(exc))
    level = trust.trust(cwd)
    row(None, "trust", "trusted" if level is True else "untrusted" if level is False else "undecided")
    size = _dir_bytes(home)
    row(None if size > 1_000_000_000 else True, "disk", f"{_fmt_bytes(size)} under {home}")
    return 0 if ok else 1


def cmd_stats(args: Any, cfg: Config, cwd: Path) -> int:
    days = max(0.0, float(args.days))
    override = Config(**{**vars(cfg), "session_dir": str(target_session_root(args, cwd, cfg))})
    by = stats.collect(days, cwd, override)
    rows = stats.report(by, bool(getattr(args, "by_model", False)))
    print(f"Token use in the last {days:g} days (MyHand sessions; Codex and Claude Code from their local logs)")
    print("\n".join(rows))
    if not by:
        print("Nothing recorded in this period.")
    return 0


def cmd_gc(args: Any, cfg: Config, cwd: Path) -> int:
    cutoff = time.time() - max(0.0, float(args.days)) * 86400.0
    dry = bool(args.dry_run)
    home = home_dir()
    roots = [sessions_dir(cwd, cfg), home / "sessions"]
    freed = 0
    actions: list[str] = []

    def remove_safe(base: Path, path: Path, label: str) -> None:
        nonlocal freed
        try:
            check_within(base, path)
        except (OutsideRoot, OSError):
            actions.append(f"  skipped {label}: outside root or reached through a link")
            return
        size = _dir_bytes(path)
        freed += size
        actions.append(f"  {'would remove' if dry else 'removed'} {label} ({_fmt_bytes(size)})")
        if not dry:
            try:
                safe_remove(base, path)
            except (OutsideRoot, OSError) as exc:
                actions.append(f"  could not remove {label}: {exc}")

    referenced: set[str] = set()
    seen: set[Path] = set()
    session_ids: set[str] = set()
    for base in roots:
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            if not entry.is_dir() or entry in seen:
                continue
            seen.add(entry)
            session_ids.add(entry.name)
            try:
                meta = entry / ".state" / "meta.json"
                mtime = meta.stat().st_mtime if meta.is_file() else entry.stat().st_mtime
            except OSError:
                continue
            outputs = entry / "log" / "outputs"
            if outputs.is_dir() and mtime < cutoff:
                remove_safe(base, outputs, f"sessions/{entry.name}/log/outputs")
            for blob in BLOB_RE.findall(json.dumps(_read_transcript(entry))):
                referenced.add(Path(blob).name)
            blobs = entry / "image-blobs"
            if blobs.is_dir():
                for item in blobs.iterdir():
                    if item.name not in referenced and item.stat().st_mtime < cutoff:
                        remove_safe(base, item, f"sessions/{entry.name}/image-blobs/{item.name}")

    trace_root = home / "trace"
    if trace_root.is_dir():
        for entry in sorted(trace_root.iterdir()):
            if entry.is_dir() and entry.name not in session_ids and entry.stat().st_mtime < cutoff:
                remove_safe(trace_root, entry, f"trace/{entry.name} (orphaned)")

    snaps = home / "snapshots"
    if snaps.is_dir():
        for repo in sorted(snaps.iterdir()):
            if repo.is_symlink() or not repo.is_dir() or not (repo / "HEAD").is_file():
                continue
            wf = repo / "workdir"
            target = Path(wf.read_text(encoding="utf-8", errors="replace").strip()) if wf.is_file() else None
            if target is not None and not target.exists() and repo.stat().st_mtime < cutoff:
                remove_safe(home, repo, f"snapshots/{repo.name} (missing workdir)")
                continue
            if not dry and shutil.which("git"):
                subprocess.run(
                    ["git", f"--git-dir={repo}", "gc", "--auto", "--quiet"],
                    capture_output=True,
                    timeout=60,
                )
    if actions:
        print("\n".join(actions))
        print(f"{'Would free' if dry else 'Freed'} {_fmt_bytes(freed)}.")
    else:
        print(f"Nothing to clean (threshold: {args.days:g} days).")
    return 0


def cmd_web(args: Any, cfg: Config, cwd: Path) -> int:
    """Local web interface: direct, JSON, or a reusable background daemon."""
    if getattr(args, "daemon", False):
        return daemon.serve(cwd, cfg, args.port)
    if getattr(args, "background", False):
        try:
            print(json.dumps(daemon.ensure(cwd, cfg)), flush=True)
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0
    from .server import make_server

    try:
        httpd, token, url = make_server(cwd, args.port, cfg)
    except OSError as exc:
        print(f"Could not listen on 127.0.0.1:{args.port} ({exc}).", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"url": url, "version": __version__}), flush=True)
    else:
        print(f"MyHand {__version__} is at {url}\n仅监听本机，持有此地址才能访问。Ctrl-C 停止。", flush=True)
        if not getattr(args, "no_open", False):
            try:
                import webbrowser
                webbrowser.open(url)
            except OSError:
                pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def cmd_update() -> int:
    """Upgrade with the tool that installed MyHand, or explain how to pull a checkout."""
    import site
    import sysconfig

    here = Path(__file__).resolve()
    if not str(here).startswith(sysconfig.get_paths().get("purelib", "") + os.sep) and not any(
        str(here).startswith(str(Path(p).resolve()) + os.sep) for p in site.getsitepackages()
    ):
        print("MyHand is running from a source checkout; update it with `git pull`.")
        return 0
    if sys.platform == "win32":
        print("Windows 下请关闭正在运行的 MyHand 会话后，使用安装时的方式更新（uv tool upgrade myhand 或 pip install --upgrade）。")
        return 0
    dist_dir = None
    try:
        from importlib.metadata import distribution

        dist = distribution("myhand")
        if dist._path is not None:
            dist_dir = Path(dist._path)
    except Exception:
        pass
    receipt = dist_dir / "uv-receipt.toml" if dist_dir else None
    pipx_meta = dist_dir / "pipx_metadata.json" if dist_dir else None
    if receipt is not None and receipt.is_file():
        cmd = ["uv", "tool", "upgrade", "myhand"]
    elif pipx_meta is not None and pipx_meta.is_file():
        cmd = ["pipx", "upgrade", "myhand"]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "myhand"]
    print("Running: " + " ".join(cmd), flush=True)
    try:
        return int(subprocess.call(cmd))
    except OSError as exc:
        print(f"could not run updater: {exc}", file=sys.stderr)
        return 1


def cmd_check(cfg: Config) -> int:
    provider = get_provider(cfg.provider)(
        cfg.base_url,
        cfg.model,
        api_key=cfg.api_key,
        **cfg.transport_settings(),
    )
    try:
        provider.send("ping", [{"role": "user", "content": "ping"}], [])
    except (ModelError, OSError, ValueError) as exc:
        print(f"check failed: {exc}", file=sys.stderr)
        return 1
    print(f"check ok: {cfg.provider} / {cfg.model} at {cfg.base_url}")
    return 0


def cmd_trace(args: Any, cfg: Config, cwd: Path) -> int:
    root = target_session_root(args, cwd, cfg)
    path = find_session(root, args.id or "") if args.id else latest_session(root)
    if path is None:
        print("no session found", file=sys.stderr)
        return 1
    content = ContentTrace(trace_dir(path))
    requests_trace = RequestTrace(trace_dir(path))
    request_no = getattr(args, "request", None)
    if request_no is not None:
        records = requests_trace.read()
        known = {int(r.get("n") or 0) for r in records}
        if request_no not in known:
            hi = max(known, default=0)
            print(f"No request {request_no}; this session has 1 to {hi}.", file=sys.stderr)
            return 1
        body = requests_trace.body(request_no)
        text = json.dumps(body, ensure_ascii=False, indent=1) + "\n"
        output = getattr(args, "output", None)
        if output:
            Path(output).write_text(text, encoding="utf-8")
            suffix = "" if requests_trace.check(request_no) else " (it does NOT match the recorded hash)"
            print(f"Request {request_no} written to {output}{suffix}")
        else:
            print(text, end="")
        return 0
    if getattr(args, "show", None):
        blobs = content.read_blobs()
        matches = sorted(h for h in blobs if h.startswith(args.show))
        if not matches:
            print(f"no content blob matching {args.show!r}", file=sys.stderr)
            return 1
        if len(matches) > 1:
            print(f"ambiguous hash prefix {args.show!r}: {len(matches)} matches", file=sys.stderr)
            return 1
        print(json.dumps(blobs[matches[0]], ensure_ascii=False, indent=2))
        return 0
    if getattr(args, "verify", False):
        blobs = content.read_blobs()
        bad = [h for h, v in blobs.items() if blob_hash(v) != h]
        refs = set()
        for edit in content.read_edits():
            refs.update(edit.get("removed") or [])
            refs.update(edit.get("added") or [])
            refs.update(edit.get("after") or [])
        missing = sorted(refs - set(blobs))
        req_records = requests_trace.read()
        bad_requests = [r.get("n") for r in req_records if not requests_trace.check(int(r.get("n") or 0))]
        print(f"{len(blobs)} blobs, {len(content.read_edits())} edits, "
              f"{len(bad)} bad hashes, {len(missing)} missing refs, "
              f"{len(bad_requests)} bad requests of {len(req_records)}")
        return 1 if bad or missing or bad_requests else 0
    if getattr(args, "compactions", False):
        events = [e for e in Journal(path / "log" / "journal.jsonl").read() if e.get("kind") == "compaction"]
        if not events:
            print("no compactions recorded")
            return 0
        for event in events:
            print(
                f"turn {event.get('turn', '?')}  {event.get('old_items', '?')} -> {event.get('new_items', '?')} items  "
                f"saved ~{event.get('saved_tokens', '?')} tokens  {event.get('archive', '')}"
            )
        return 0
    trace = path / "log" / "trace.jsonl"
    if not trace.is_file():
        print("no trace recorded")
        return 0
    for line in trace.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            print(line)
            continue
        status = item.get("status") or ""
        error = f" ({item.get('error')})" if item.get("error") else ""
        latency = item.get("latency_s")
        print(
            f"turn {item.get('turn', '?')}  {item.get('kind', 'model_call')}  {status}  "
            f"{item.get('model', '')}  {latency}s  attempts={item.get('attempts', 1)}{error}"
        )
    return 0

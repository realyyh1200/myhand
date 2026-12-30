"""Headless CLI entry point: progress on stderr, final summary on stdout."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .config import ConfigError, load_config
from .control import Controller
from .runtime.agent import Agent
from .runtime.osutil import SessionLocked
from .runtime.providers import ModelError, get_provider
from . import usercommands
from .usercommands import HARNESS_COMMANDS

REPL_HELP = (
    "命令：/image <路径> [说明] 发图 · /steer <文字> 插话 · /interrupt 停止 · "
    "/rewind <轮次> [both] 仅对话回退或连文件一起回退 · "
    "/model [名称] [--provider chat|anthropic] [--base-url URL] 切换模型 · /help 帮助 · /exit 退出"
)


def _same_tty() -> bool:
    """Whether stdout and stderr land in the same interactive terminal."""
    try:
        return sys.stdout.isatty() and sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


class _Terminal:
    """Show progress and streamed text on one stream, printing each reply only once."""

    def __init__(self, json_out: Any = None, session: Path | None = None) -> None:
        self.streaming = False
        self.streamed = ""
        self.last_status = ""
        self.json_out = json_out
        self.session = session

    def emit(self, event_type: str, **data: Any) -> None:
        if self.json_out is not None:
            self.json_out.write(json.dumps({"type": event_type, **data}, ensure_ascii=False) + "\n")
            self.json_out.flush()

    def emit_session(self) -> None:
        if self.json_out is not None and self.session is not None:
            self.emit("session", id=self.session.name, path=str(self.session), schema=1)

    def reset(self) -> None:
        self.streamed = ""
        self.last_status = ""

    def __call__(self, event: str, data: dict[str, Any]) -> None:
        if self.json_out is not None:
            if event == "text":
                self.emit("text", delta=data["delta"])
            else:
                self.emit(event, **data)
            return
        if event == "text":
            delta = data["delta"]
            self.streamed += delta
            print(delta, end="", file=sys.stderr, flush=True)
            self.streaming = not delta.endswith("\n")
            return
        if self.streaming:
            print(file=sys.stderr)
            self.streaming = False
        if event == "turn":
            # Every turn is still recorded in transcript.json; show only the
            # final status line once the task finishes, to keep the terminal calm.
            self.last_status = data["status_line"]
        elif event == "tool_start":
            print(f"$ {data['command']}", file=sys.stderr, flush=True)
        elif event == "rollback":
            print(f"[harness] {data['reason']}", file=sys.stderr, flush=True)
        elif event == "repair":
            print(f"[harness] added {data['added']} missing tool results", file=sys.stderr, flush=True)
        elif event == "crash_recovery":
            print(f"[harness] recovered: {data['reason']}", file=sys.stderr, flush=True)
        elif event == "compaction":
            archived = f"; archived to {data['archive']}" if data.get("archive") else ""
            print(f"[harness] compacted context: removed {data['removed']} items{archived}", file=sys.stderr, flush=True)
        elif event == "retry":
            # Discard the half-written text from the failed attempt.
            self.streamed = ""
            print(f"[harness] retrying after partial stream: {data['reason']}", file=sys.stderr, flush=True)

    def show_result(self, status: str, reply: str, *, interactive: bool) -> None:
        if self.json_out is not None:
            self.emit("result", status=status, summary=reply)
            return
        if self.last_status:
            print(self.last_status, file=sys.stderr, flush=True)
            self.last_status = ""
        if status == "done":
            already_streamed = reply == self.streamed
            if interactive:
                # The reply was already printed live on stderr; only fill in a gap.
                if reply and not already_streamed:
                    print(reply, file=sys.stderr, flush=True)
            elif reply and (not already_streamed or not _same_tty()):
                # Headless keeps stdout as the result unless it shares a tty with stderr.
                print(reply, file=sys.stdout, flush=True)
            return
        detail = f": {reply}" if status == "error" and reply else ""
        print(f"stopped ({status}){detail}", file=sys.stderr, flush=True)


def _read_line() -> str | None:
    sys.stderr.write("myhand> ")
    sys.stderr.flush()
    try:
        line = sys.stdin.readline()
    except KeyboardInterrupt:
        sys.stderr.write("\n")
        return None
    return line if line else None


def _parse_model_args(text: str) -> tuple[str | None, dict[str, str | None]]:
    """Parse the arguments of `/model` without argparse's process exit."""
    tokens = text.split()
    model: str | None = None
    opts: dict[str, str | None] = {"provider": None, "base_url": None}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in {"--provider", "--base-url"}:
            key = "provider" if tok == "--provider" else "base_url"
            if i + 1 >= len(tokens):
                raise ValueError(f"{tok} 缺少参数")
            opts[key] = tokens[i + 1]
            i += 2
        elif tok.startswith("-"):
            raise ValueError(f"未知选项 {tok}")
        elif model is None:
            model = tok
            i += 1
        else:
            raise ValueError("只能指定一个模型名称")
    if opts["provider"] is not None and opts["provider"] not in {"chat", "anthropic"}:
        raise ValueError("provider 必须是 chat 或 anthropic")
    return model, opts


def _run_interactive(
    controller: Controller,
    term: _Terminal,
    *,
    cwd: Path,
    project: bool,
    cfg: Any,
    session: Path,
    image_max_bytes: int = 4_000_000,
    spawn: Callable[[Path], Controller] | None = None,
) -> int:
    from . import repl

    if sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("MYHAND_TUI", "1") != "0":
        from . import tui

        return tui.run_tui(
            controller, term, cfg=cfg, cwd=cwd, project=project, session=session,
            image_max_bytes=image_max_bytes, spawn=spawn,
        )

    shell = repl.Repl(
        controller,
        cfg=cfg,
        cwd=cwd,
        project=project,
        session=session,
        image_max_bytes=image_max_bytes,
        spawn=spawn or (lambda _path: controller),
    )
    shell.print_help()
    while True:
        raw = _read_line()
        if raw is None:
            print(file=sys.stderr)
            return 0
        task = shell.run_line(raw)
        if shell.quit:
            return 0
        if task is None:
            continue
        if task.startswith("/"):
            expanded = usercommands.expand(cwd, task, project, repl.HARNESS_COMMANDS | set(repl.COMMANDS))
            if expanded is None:
                print(f"No command {task.split()[0]}", file=sys.stderr, flush=True)
                continue
            task = expanded
        controller = shell.controller
        controller.last_error = None
        term.reset()
        thread = controller.send_async(task)
        try:
            while thread.is_alive():
                thread.join(timeout=0.1)
        except KeyboardInterrupt:
            controller.interrupt()
            while thread.is_alive():
                thread.join(timeout=0.1)
        if controller.last_error is not None:
            print(f"run error: {controller.last_error}", file=sys.stderr, flush=True)
            continue
        status, reply = controller.last_result or ("error", "no result")
        term.show_result(status, reply, interactive=True)


def _add_common_args(parser: argparse.ArgumentParser, *, suppress: bool = False) -> None:
    """Options accepted both before and after a subcommand."""
    d = argparse.SUPPRESS if suppress else None
    parser.add_argument("--provider", default=d, choices=["chat", "anthropic"], help="Model provider protocol")
    parser.add_argument("--config", default=d, help="Path to a config JSON file")
    parser.add_argument("--session", default=d, help="Session directory")
    parser.add_argument("--workdir", default=d, help="Directory for file snapshots")
    parser.add_argument("--model", default=d, help="Override the model name")
    parser.add_argument("--base-url", "--api-base", dest="base_url", default=d,
                        help="Override the API base URL (--api-base alias)")
    parser.add_argument("--api-key-env", default=d, help="Environment variable holding the API key")
    parser.add_argument("--effort", dest="reasoning_effort", default=d,
                        choices=["none", "off", "low", "medium", "high", "xhigh", "max"],
                        help="Override reasoning effort for this session")
    parser.add_argument("--max-turns", type=int, default=d, help="Override max turns")
    parser.add_argument("--max-cost", dest="max_cost_usd", type=float, default=d,
                        help="Stop the loop when accumulated cost exceeds this USD amount")
    parser.add_argument("--stall-timeout", type=float, default=d,
                        help="Seconds without stream data before retrying")
    parser.add_argument("--cache-keepalive", type=float, default=d,
                        help="Refresh Anthropic prompt cache every N seconds while bash runs")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="myhand", description="MyHand coding agent")
    parser.add_argument("--version", action="version", version=f"myhand {__version__}")
    parser.add_argument("-p", "--prompt", metavar="TASK",
                        help="Run headless with TASK; `-p -` reads it from standard input")
    parser.add_argument("--json", action="store_true", help="With -p: one JSON event per line on stdout")
    parser.add_argument("-c", "--continue", dest="cont", action="store_true",
                        help="Continue the latest session in this directory")
    parser.add_argument("--resume", nargs="?", const="", metavar="SESSION",
                        help="Resume a session by ID (prefix), or the latest one if omitted")
    parser.add_argument("--fork", "--fork-session", dest="fork", action="store_true",
                        help="With -c/--resume, copy the session into a new branch before continuing")
    _add_common_args(parser)
    parser.add_argument("--web", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, default=0, help="Port for --web (default: any free one)")

    common = argparse.ArgumentParser(add_help=False)
    _add_common_args(common, suppress=True)
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("sessions", parents=[common], help="list, export or delete sessions")
    p.add_argument("action", nargs="?", choices=["list", "export", "rm"], default="list")
    p.add_argument("id", nargs="?", help="session ID (a unique prefix is enough)")
    p.add_argument("--all", action="store_true", help="list sessions from every directory")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("-o", "--output", help="export: write to this file instead of stdout (.html for a web page)")
    p.add_argument("--html", action="store_true", help="export: a self-contained web page instead of Markdown")
    p.add_argument("-y", "--yes", action="store_true", help="rm: do not ask")
    sub.add_parser("skills", parents=[common], help="list the skills a session here is told about")
    sub.add_parser("status", parents=[common], help="show configuration, trust and MCP settings")
    sub.add_parser("doctor", parents=[common], help="offline environment and security self-check (no API calls)")
    p = sub.add_parser("web", parents=[common], help="local web interface, served to this machine only")
    p.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (default: any free one)")
    p.add_argument("--no-open", action="store_true", help="print the address instead of opening a browser")
    p.add_argument("--json", action="store_true", help="print the address as one JSON line and open nothing")
    p.add_argument("--background", action="store_true", help="reuse or start a background web daemon")
    p.add_argument("--daemon", action="store_true", help=argparse.SUPPRESS)
    p = sub.add_parser("stats", parents=[common], help="token use from MyHand and local Codex / Claude Code logs")
    p.add_argument("--days", type=float, default=7, help="period in days (default 7)")
    p.add_argument("--by-model", action="store_true", help="one row per model")
    p = sub.add_parser("update", parents=[common], help="upgrade MyHand with the tool that installed it")
    p = sub.add_parser("gc", parents=[common], help="reclaim disk space under ~/.myhand")
    p.add_argument("--days", type=float, default=30, help="only touch items older than N days (default 30)")
    p.add_argument("--dry-run", action="store_true", help="show what would be removed without deleting")
    sub.add_parser("check", parents=[common], help="live check of the configured provider")
    p = sub.add_parser("trace", parents=[common], help="show model calls, request bodies or compaction records")
    p.add_argument("id", nargs="?", help="session ID (a unique prefix; default: latest)")
    p.add_argument("--request", type=int, metavar="N", help="print the full JSON body of request N")
    p.add_argument("-o", "--output", help="with --request: write the body to this file")
    p.add_argument("--compactions", action="store_true", help="list compaction archives and their index")
    p.add_argument("--show", metavar="HASH", help="print a lost item from the content trace by hash prefix")
    p.add_argument("--verify", action="store_true", help="verify content-trace blob hashes and edit references")
    p = sub.add_parser("mcp", parents=[common], help="MCP servers: list, add, remove, tools, call")
    p.add_argument("argv", nargs=argparse.REMAINDER)
    return parser


def main(argv: list[str] | None = None) -> int:
    given = list(sys.argv[1:] if argv is None else argv)
    args = _build_parser().parse_args(given)

    if args.command == "mcp":
        from . import mcp

        return mcp.main(args.argv)
    if args.json and args.prompt is None and args.command != "web":
        print("--json must be used with -p", file=sys.stderr)
        return 2

    overrides = {
        "provider": args.provider,
        "model": args.model,
        "base_url": args.base_url,
        "api_key_env": args.api_key_env,
        "reasoning_effort": args.reasoning_effort,
        "max_turns": args.max_turns,
        "max_cost_usd": args.max_cost_usd,
        "stall_timeout_s": args.stall_timeout,
        "cache_keepalive_s": args.cache_keepalive,
        "workdir": args.workdir,
    }
    try:
        cfg = load_config(args.config, overrides, require_key=args.command is None or args.command == "check")
    except (ConfigError, OSError, ValueError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        if args.json:
            print(json.dumps({"type": "result", "status": "error", "summary": str(exc)}, ensure_ascii=False),
                  flush=True)
        return 2

    cwd = Path.cwd().resolve()
    from . import commands

    if args.command is not None:
        handlers = {
            "sessions": lambda: commands.cmd_sessions(args, cfg, cwd),
            "skills": lambda: commands.cmd_skills(args, cfg, cwd),
            "status": lambda: commands.cmd_status(cfg, cwd),
            "doctor": lambda: commands.cmd_doctor(cfg, cwd),
            "stats": lambda: commands.cmd_stats(args, cfg, cwd),
            "gc": lambda: commands.cmd_gc(args, cfg, cwd),
            "check": lambda: commands.cmd_check(cfg),
            "trace": lambda: commands.cmd_trace(args, cfg, cwd),
            "web": lambda: commands.cmd_web(args, cfg, cwd),
            "update": commands.cmd_update,
        }
        return handlers[args.command]()

    if args.web:
        legacy = argparse.Namespace(
            port=args.port, json=False, no_open=False, background=False, daemon=False
        )
        return commands.cmd_web(legacy, cfg, cwd)

    from . import hooks, trust, usercommands

    decided = trust.trust(cwd)
    if args.prompt is None and decided is None and trust.has_project_files(cwd):
        sys.stderr.write(f"是否信任 {cwd} 并加载 AGENTS.md？[y/N] ")
        sys.stderr.flush()
        answer = sys.stdin.readline().strip().lower()
        trust.set_trust(cwd, answer in {"y", "yes"})
    elif args.prompt is not None and decided is not True and trust.has_project_files(cwd):
        print("[harness] 目录未受信任，已忽略 AGENTS.md；交互运行 myhand 并选择信任后可加载",
              file=sys.stderr, flush=True)
    trusted = trust.trust(cwd) is True
    context_prefix = trust.context_block(
        cwd,
        project=trusted,
        mcp_names=trust.server_names(),
    )

    session = Path(args.session) if args.session else None
    if session is None and args.resume:
        session = commands.resolve_session(cwd, cfg, args.resume)
        if session is None:
            print(f"no single session matches {args.resume!r} (see `myhand sessions --all`)",
                  file=sys.stderr)
            return 2
    elif session is None and (args.resume is not None or args.cont):
        session = commands.recent_session(cwd, cfg)
        if session is None:
            print("no earlier session in this directory; starting a new one", file=sys.stderr)
    if session is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        session = cwd / ".myhand" / "sessions" / stamp
    forked_from: str | None = None
    if args.fork:
        resuming = args.resume is not None or args.cont
        if resuming and (session / "transcript.json").is_file():
            original = session
            session = commands.fork_session(original, cwd, cfg)
            forked_from = original.name
            print(f"Forked {original.name} into {session.name}.", file=sys.stderr, flush=True)
        else:
            print("--fork only applies with -c or --resume", file=sys.stderr, flush=True)
    if not args.json:
        print(f"session: {session}", file=sys.stderr, flush=True)
    provider = get_provider(cfg.provider)(
        cfg.base_url,
        cfg.model,
        api_key=cfg.api_key,
        **cfg.transport_settings(),
        settings=cfg.request_settings(),
    )

    term = _Terminal(json_out=sys.stdout if args.json else None, session=session)
    term.emit_session()

    def make_controller(path: Path) -> Controller:
        agent = Agent(
            path,
            provider,
            max_turns=cfg.max_turns,
            max_cost_usd=cfg.max_cost_usd,
            default_timeout_s=cfg.bash_timeout_s,
            output_max_chars=cfg.output_max_chars,
            pricing=cfg.pricing or None,
            observer=term,
            workdir=args.workdir or cfg.workdir or str(cwd),
            context_prefix=context_prefix,
            shell_env_policy=cfg.shell_environment_policy or None,
            api_key_env=cfg.api_key_env,
            interactive=args.prompt is None,
            progress_updates=cfg.progress_updates,
            context_window=cfg.context_window,
            compaction_cfg=cfg.compaction,
            provider_name=cfg.provider,
            cache_keepalive_s=cfg.cache_keepalive_s,
            cache_keepalive_max=cfg.cache_keepalive_max,
        )
        hooks.attach(agent, cwd)
        return Controller(agent)

    controller = make_controller(session)
    agent = controller.agent
    if forked_from:
        agent.meta.update(agent._read_meta())
        agent.meta["branch_of"] = forked_from
        agent.save_meta()
    if args.prompt is None:
        return _run_interactive(
            controller,
            term,
            cwd=cwd,
            project=trusted,
            cfg=cfg,
            session=session,
            image_max_bytes=cfg.image_max_bytes,
            spawn=lambda path: (setattr(term, "session", path), make_controller(path))[1],
        )
    prompt = sys.stdin.read() if args.prompt.strip() == "-" else args.prompt.strip()
    if not prompt.strip():
        print("empty task", file=sys.stderr)
        term.emit("result", status="error", summary="empty task")
        return 2
    if prompt.startswith("/"):
        expanded = usercommands.expand(cwd, prompt, trusted, HARNESS_COMMANDS)
        if expanded is None:
            name = prompt.split()[0]
            print(f"no command {name}", file=sys.stderr)
            term.emit("result", status="error", summary=f"no command {name}")
            return 2
        prompt = expanded
    else:
        prompt = usercommands.expand_inline(cwd, prompt, trusted, HARNESS_COMMANDS)
    try:
        status, reply = agent.run(prompt.strip())
    except SessionLocked as exc:
        print(f"session busy: {exc}", file=sys.stderr)
        term.emit("result", status="error", summary=str(exc))
        return 2
    except (ModelError, OSError, RuntimeError, ValueError) as exc:
        if term.streaming:
            print(file=sys.stderr)
        print(f"run error: {exc}", file=sys.stderr)
        term.emit("result", status="error", summary=str(exc))
        return 1
    if term.streaming:
        print(file=sys.stderr)
    term.show_result(status, reply, interactive=False)
    if status != "done" and not args.json:
        print(f"session: {session}", file=sys.stderr)
    return 0 if status == "done" else 1


if __name__ == "__main__":
    sys.exit(main())

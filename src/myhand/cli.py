"""Headless CLI entry point: progress on stderr, final summary on stdout."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import ConfigError, load_config
from .control import Controller
from .runtime.agent import Agent
from .runtime.providers import ModelError, get_provider

REPL_HELP = "命令：/steer <文字> 插话 · /interrupt 停止 · /rewind <轮次> 仅对话回退 · /help 帮助 · /exit 退出"


def _read_line() -> str | None:
    sys.stderr.write("myhand> ")
    sys.stderr.flush()
    try:
        line = sys.stdin.readline()
    except KeyboardInterrupt:
        sys.stderr.write("\n")
        return None
    return line if line else None


def _run_interactive(controller: Controller) -> int:
    print("MyHand 交互模式 · " + REPL_HELP, file=sys.stderr, flush=True)
    while True:
        raw = _read_line()
        if raw is None:
            print(file=sys.stderr)
            return 0
        line = raw.strip()
        if not line:
            continue
        if line in {"/exit", "/quit"}:
            return 0
        if line == "/help":
            print(REPL_HELP, file=sys.stderr, flush=True)
            continue
        if line.startswith("/steer "):
            controller.steer(line[len("/steer "):])
            print("已排队插话", file=sys.stderr, flush=True)
            continue
        if line == "/interrupt":
            controller.interrupt()
            continue
        if line.startswith("/rewind "):
            try:
                removed = controller.rewind(int(line[len("/rewind "):].strip()))
                print(f"已仅对话回退，移除 {removed} 项（文件未恢复）", file=sys.stderr, flush=True)
            except (ValueError, RuntimeError) as exc:
                print(f"回退失败：{exc}", file=sys.stderr, flush=True)
            continue

        controller.last_error = None
        thread = controller.send_async(line)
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
        if status == "done":
            print(reply)
        else:
            print(f"stopped ({status})", file=sys.stderr, flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="myhand", description="Minimal coding agent (learning project)")
    parser.add_argument("-p", "--prompt", help="Run headless with the given task")
    parser.add_argument("--provider", choices=["chat", "anthropic"], help="Model provider protocol")
    parser.add_argument("--config", help="Path to a config JSON file")
    parser.add_argument("--session", help="Session directory (default: .myhand/sessions/<timestamp>)")
    parser.add_argument("--model", help="Override the model name")
    parser.add_argument("--base-url", help="Override the OpenAI-compatible base URL")
    parser.add_argument("--max-turns", type=int, help="Override max turns")
    parser.add_argument("--stall-timeout", type=float, help="Seconds without stream data before retrying")
    parser.add_argument("--web", action="store_true", help="Start the local web interface")
    parser.add_argument("--port", type=int, default=8765, help="Port for --web (default: 8765)")
    args = parser.parse_args(argv)

    overrides = {
        "provider": args.provider,
        "model": args.model,
        "base_url": args.base_url,
        "max_turns": args.max_turns,
        "stall_timeout_s": args.stall_timeout,
    }
    try:
        cfg = load_config(args.config, overrides)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    if args.web:
        from .server import make_server

        httpd, _, url = make_server(Path.cwd(), args.port, cfg)
        print(f"MyHand web: {url}", flush=True)
        print("按 Ctrl+C 停止服务", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
        return 0

    if args.session:
        session = Path(args.session)
    elif cfg.session_dir:
        session = Path(cfg.session_dir)
    else:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        session = Path.cwd() / ".myhand" / "sessions" / stamp
    print(f"session: {session}", file=sys.stderr, flush=True)
    provider = get_provider(cfg.provider)(
        cfg.base_url,
        cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.request_timeout_s,
        stall_s=cfg.stall_timeout_s,
        max_retries=cfg.max_retries,
        retry_base_s=cfg.retry_base_s,
    )

    streaming = False

    def observer(event: str, data: dict[str, Any]) -> None:
        nonlocal streaming
        if event == "text":
            print(data["delta"], end="", file=sys.stderr, flush=True)
            streaming = not data["delta"].endswith("\n")
            return
        if streaming:
            print(file=sys.stderr)
            streaming = False
        if event == "turn":
            print(data["status_line"], file=sys.stderr, flush=True)
        elif event == "tool_start":
            print(f"$ {data['command']}", file=sys.stderr, flush=True)
        elif event == "rollback":
            print(f"[harness] {data['reason']}", file=sys.stderr, flush=True)
        elif event == "repair":
            print(f"[harness] removed {data['removed']} unpaired tool messages", file=sys.stderr, flush=True)
        elif event == "crash_recovery":
            print(f"[harness] recovered: {data['reason']}", file=sys.stderr, flush=True)
        elif event == "compaction":
            print(f"[harness] compacted context: removed {data['removed']} items", file=sys.stderr, flush=True)

    agent = Agent(
        session,
        provider,
        max_turns=cfg.max_turns,
        max_cost_usd=cfg.max_cost_usd,
        default_timeout_s=cfg.bash_timeout_s,
        output_max_chars=cfg.output_max_chars,
        pricing=cfg.pricing or None,
        observer=observer,
    )
    if args.prompt is None:
        return _run_interactive(Controller(agent))
    prompt = args.prompt.strip()
    if not prompt:
        print("empty task", file=sys.stderr)
        return 2
    try:
        status, reply = agent.run(prompt)
    except (ModelError, OSError, RuntimeError, ValueError) as exc:
        if streaming:
            print(file=sys.stderr)
        print(f"run error: {exc}", file=sys.stderr)
        return 1
    if streaming:
        print(file=sys.stderr)
    if status == "done":
        print(reply)
        return 0
    print(f"stopped ({status}); session: {session}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

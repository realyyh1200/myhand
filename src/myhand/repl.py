"""Non-UI REPL behaviour: 20+ slash commands, `@` index/completion and `!`/`!!` shell runs."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import commands, inputs, mcp, trust, usercommands
from .config import Config
from .control import Controller
from .runtime.images import freeze_image
from .settings import read_settings, write_settings
from .usercommands import HARNESS_COMMANDS

EFFORTS = ("none", "off", "low", "medium", "high", "xhigh", "max")
BUSY_OK = {
    "help", "status", "usage", "thinking", "skills", "diff", "copy", "quit", "exit",
    "interrupt", "steer", "history", "budget",
}
ALIASES = {
    "q": "quit",
    "clear": "new",
    "branch": "fork",
    "ls": "history",
}


class Repl:
    """Text REPL state shared by slash commands and local shell runs."""

    def __init__(
        self,
        controller: Controller,
        *,
        cfg: Config,
        cwd: Path,
        project: bool,
        session: Path,
        image_max_bytes: int,
        spawn: Callable[[Path], Controller],
    ) -> None:
        self.controller = controller
        self.cfg = cfg
        self.cwd = cwd
        self.project = project
        self.session = session
        self.image_max_bytes = image_max_bytes
        self.spawn = spawn
        self.quit = False
        self.index = inputs.FileIndex(inputs.file_search_roots(cwd, self._extra_dirs()))
        inputs.install_completer(
            self.index,
            commands=lambda: sorted(set(COMMANDS) | set(ALIASES) | HARNESS_COMMANDS),
        )

    def _extra_dirs(self) -> list[Path]:
        settings = read_settings()
        extra = (settings.get("additional_directories") or {}).get(trust.project_key(self.cwd)) or []
        return [Path(str(item)) for item in extra if isinstance(item, str)]

    def err(self, text: str) -> None:
        print(text, file=sys.stderr, flush=True)

    def set_controller(self, controller: Controller, session: Path) -> None:
        self.controller = controller
        self.session = session
        self.index = inputs.FileIndex(inputs.file_search_roots(self.cwd, self._extra_dirs()))
        inputs.install_completer(
            self.index,
            commands=lambda: sorted(set(COMMANDS) | set(ALIASES) | HARNESS_COMMANDS),
        )

    def print_help(self) -> None:
        groups: dict[str, list[str]] = {}
        for name, (group, about, _fn) in COMMANDS.items():
            groups.setdefault(group, []).append(name)
        self.err("MyHand 交互模式 · " + " · ".join(f"{g}: {', '.join('/' + n for n in v)}" for g, v in groups.items()))
        self.err("别名：" + "  ".join(f"/{a}→/{b}" for a, b in ALIASES.items()))
        self.err("@路径 补全文件路径（仅插入文本）；!命令 共享输出，!!命令 不共享")
        extra = usercommands.available(self.cwd, self.project, HARNESS_COMMANDS | set(COMMANDS))
        if extra:
            self.err("用户命令：" + "  ".join(f"/{c['name']}" for c in extra))

    def run_line(self, raw: str) -> str | None:
        """Handle /commands, ! / !! and @ expansion; return a task for the model or None."""
        if raw.startswith("!"):
            self.run_shell(raw)
            return None
        text = raw.strip()
        if not text:
            return None
        if text.startswith("/"):
            parts = text.split(maxsplit=1)
            name = parts[0][1:].lower()
            args = parts[1].strip() if len(parts) > 1 else ""
            name = ALIASES.get(name, name)
            entry = COMMANDS.get(name)
            if entry is None:
                # Not a harness command: pass through for /skill or a user's .md command.
                return text
            group, _about, handler = entry
            if self.controller.running and name not in BUSY_OK:
                self.err(f"/{name} 需等待当前任务结束后使用")
                return None
            try:
                handler(self, args)
            except (OSError, ValueError, RuntimeError, KeyError) as exc:
                self.err(f"/{name} 失败：{exc}")
                return None
            return "" if name == "image" else None
        return usercommands.expand_inline(self.cwd, text, self.project, HARNESS_COMMANDS | set(COMMANDS))

    def run_shell(self, raw: str) -> None:
        """`!cmd` shares output with the model; `!!cmd` only prints it."""
        share = not raw.startswith("!!")
        command = (raw[2:] if raw.startswith("!!") else raw[1:]).strip()
        if not command:
            return
        self.err(f"$ {command}")
        rc, output = inputs.run_shell(
            command,
            cwd=self.cwd,
            timeout_s=self.cfg.bash_timeout_s,
            max_chars=self.cfg.output_max_chars,
            shell_env_policy=self.cfg.shell_environment_policy or None,
            on_start=lambda proc: setattr(self.controller.agent, "_proc", proc),
        )
        if output:
            print(output, file=sys.stderr, end="" if output.endswith("\n") else "\n", flush=True)
        self.err(f"[exit {rc}]")
        if share:
            shared = f"我亲自执行了这条命令：\n$ {command}\n{output}\n[exit {rc}]"
            try:
                if self.controller.running:
                    self.controller.steer(shared)
                else:
                    self.controller.add_user_context(shared)
                self.err("模型会在下一步看到这条命令的输出（!! 运行则不共享）。")
            except RuntimeError as exc:
                self.err(f"未能共享输出：{exc}")


# --- command handlers -------------------------------------------------------


def _cmd_help(repl: Repl, args: str) -> None:
    repl.print_help()


def _cmd_exit(repl: Repl, args: str) -> None:
    repl.quit = True


def _cmd_new(repl: Repl, args: str) -> None:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(3).hex()
    target = repl.session.parent / stamp
    target.mkdir(parents=True, exist_ok=True)
    repl.set_controller(repl.spawn(target), target)
    repl.err(f"新会话：{target}")


def _cmd_fork(repl: Repl, args: str) -> None:
    target = commands.fork_session(repl.session, repl.cwd, repl.cfg)
    repl.set_controller(repl.spawn(target), target)
    repl.err(f"已分支到 {target.name}（原会话保留）")


def _cmd_resume(repl: Repl, args: str) -> None:
    ident = args.strip()
    target = commands.resolve_session(repl.cwd, repl.cfg, ident) if ident else commands.recent_session(repl.cwd, repl.cfg)
    if target is None:
        repl.err("no single session matches" + (f" {ident!r}" if ident else ""))
        return
    repl.set_controller(repl.spawn(target), target)
    repl.err(f"已恢复会话：{target.name}")


def _cmd_rename(repl: Repl, args: str) -> None:
    if not args.strip():
        repl.err("用法：/rename 新标题")
        return
    agent = repl.controller.agent
    agent.load_transcript_if_edited()
    agent.meta["title"] = args.strip()
    agent.save_meta()
    repl.err(f"标题：{args.strip()}")


def _cmd_status(repl: Repl, args: str) -> None:
    agent = repl.controller.agent
    meta = agent.meta
    repl.err(
        f"provider={agent._provider_name()}  model={getattr(agent.provider, 'model', '')}  "
        f"session={repl.session.name}  turns={meta.get('turn', 0)}"
    )
    repl.err(f"trust={'trusted' if repl.project else 'untrusted'}  mcp={', '.join(mcp.servers(read_settings())) or 'none'}")


def _cmd_usage(repl: Repl, args: str) -> None:
    meta = repl.controller.agent.meta
    repl.err(
        f"calls={meta.get('model_calls', 0)}  in={meta.get('input_tokens', 0)}  "
        f"cached={meta.get('cached_tokens', 0)}  out={meta.get('output_tokens', 0)}  "
        f"cost={meta.get('cost_usd') or 'unknown'}"
    )


def _cmd_diff(repl: Repl, args: str) -> None:
    work = Path(repl.cfg.workdir or repl.cwd)
    cmd = ["git", "diff"] + (["--", args.strip()] if args.strip() and args.strip() != "all" else [])
    try:
        proc = subprocess.run(cmd, cwd=str(work), capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        repl.err(f"git diff 不可用：{exc}")
        return
    repl.err(proc.stdout or proc.stderr or "(no changes)")


def _cmd_undo(repl: Repl, args: str) -> None:
    removed = repl.controller.rewind(1, "both")
    stats = repl.controller.last_restore or {}
    repl.err(
        f"已撤销上一轮对话与文件：移除 {removed} 项，"
        f"恢复 {stats.get('restored', 0)} 个文件、删除 {stats.get('removed', 0)} 个新文件"
    )


def _cmd_rewind(repl: Repl, args: str) -> None:
    parts = args.split()
    if not parts:
        repl.err("用法：/rewind <轮次> [both]")
        return
    turn = int(parts[0])
    what = parts[1] if len(parts) > 1 else "conversation"
    try:
        removed = repl.controller.rewind(turn, what)
    except (ValueError, RuntimeError) as exc:
        repl.err(f"回退失败：{exc}")
        return
    if what == "both":
        stats = repl.controller.last_restore or {}
        repl.err(
            f"已回退对话与文件，移除 {removed} 项；"
            f"恢复 {stats.get('restored', 0)} 个文件、删除 {stats.get('removed', 0)} 个新文件"
        )
    else:
        repl.err(f"已仅对话回退，移除 {removed} 项（文件未恢复）")


def _cmd_copy(repl: Repl, args: str) -> None:
    items = repl.controller.agent.items
    if args.strip() == "code":
        text = "\n\n".join(
            str((call.get("arguments") or {}).get("command") or "")
            for item in items for call in (item.get("tool_calls") or [])
            if isinstance(call, dict)
        ).strip()
    else:
        replies = [str(item.get("content") or "") for item in items if item.get("role") == "assistant"]
        if not replies:
            repl.err("还没有可复制的回复")
            return
        try:
            n = int(args.strip()) if args.strip() else 1
        except ValueError:
            repl.err("用法：/copy [倒数第 N 条 | code]")
            return
        text = replies[-n] if 1 <= n <= len(replies) else replies[-1]
    if not text:
        repl.err("没有可复制的内容")
        return
    if sys.platform == "win32" and shutil.which("clip"):
        subprocess.run(["clip"], input=text.encode("utf-8"), check=False)
        repl.err("已复制到剪贴板")
    elif shutil.which("pbcopy"):
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=False)
        repl.err("已复制到剪贴板")
    else:
        repl.err(text)


def _cmd_context(repl: Repl, args: str) -> None:
    agent = repl.controller.agent
    agent.load_transcript_if_edited()
    repl.err(f"transcript: {agent.transcript_path}  ({len(agent.items)} items)")
    if args.strip() == "edit":
        editor = os.environ.get("EDITOR") or os.environ.get("VISUAL")
        if editor:
            subprocess.run([editor, str(agent.transcript_path)], check=False)
            agent.load_transcript_if_edited()


def _cmd_thinking(repl: Repl, args: str) -> None:
    settings = getattr(repl.controller.agent.provider, "settings", {})
    full = args.strip().lower() == "full"
    settings["send_reasoning"] = "always" if full else "auto"
    settings["reasoning_summary"] = "auto" if full else None
    repl.err("推理内容：" + ("完整" if full else "自动"))


def _cmd_export(repl: Repl, args: str) -> None:
    target = args.strip()
    as_html = target.lower().endswith((".html", ".htm"))
    text = commands.export_html(repl.session) if as_html else commands.export_markdown(repl.session)
    if target and target != ".md":
        Path(target).write_text(text, encoding="utf-8")
        repl.err(f"已导出到 {target}")
    else:
        repl.err(text)


def _cmd_model(repl: Repl, args: str) -> None:
    from .cli import _parse_model_args

    try:
        model, opts = _parse_model_args(args)
        if model is None and not any(opts.values()):
            provider = repl.controller.agent.provider
            repl.err(
                f"当前模型：{getattr(provider, 'model', '')} ({repl.controller.agent._provider_name()}) · "
                "可选协议：chat, anthropic"
            )
            return
        state = repl.controller.switch_model(model, provider=opts["provider"], base_url=opts["base_url"])
    except (ValueError, RuntimeError, OSError) as exc:
        repl.err(f"切换失败：{exc}")
        return
    repl.err(f"已切换模型：{state['provider']} / {state['model']}")


def _cmd_effort(repl: Repl, args: str) -> None:
    level = args.strip() or None
    if level is not None:
        level = level.lower()
    repl.err("推理强度：" + str(repl.controller.set_effort(level)))


def _cmd_budget(repl: Repl, args: str) -> None:
    raw = args.strip().lower()
    agent = repl.controller.agent
    if not raw:
        state = "不设置" if agent.max_cost_usd is None else f"${agent.max_cost_usd:.2f}"
        known = agent.meta.get("cost_known", bool(agent.pricing))
        note = "" if known else "（未配置 pricing，无法核算成本）"
        repl.err(f"成本上限：{state} · 已用 ${agent.meta.get('cost_usd', 0.0):.4f}{note}")
        return
    if raw in ("off", "none", "clear", "0"):
        value = None
    else:
        try:
            value = float(raw)
        except ValueError:
            raise ValueError("用法：/budget <USD> 或 /budget off") from None
        if value <= 0:
            raise ValueError("成本上限必须为正数，或用 off 取消")
    repl.controller.set_max_cost_usd(value)
    settings = read_settings()
    settings["max_cost_usd"] = value
    write_settings(settings)
    repl.err("成本上限：" + ("不设置" if value is None else f"${value:.2f}"))


def _cmd_mcp(repl: Repl, args: str) -> None:
    parts = args.split() if args else ["list"]
    rc = mcp.main(parts)
    if rc:
        repl.err(f"mcp 退出码 {rc}")


def _cmd_skills(repl: Repl, args: str) -> None:
    commands.cmd_skills(None, repl.cfg, repl.cwd)


def _cmd_add_dir(repl: Repl, args: str) -> None:
    if not args.strip():
        repl.err("用法：/add-dir 目录")
        return
    path = Path(args.strip()).expanduser().resolve()
    if not path.is_dir():
        raise ValueError(f"not a directory: {path}")
    settings = read_settings()
    key = trust.project_key(repl.cwd)
    extra = settings.setdefault("additional_directories", {})
    current = [str(item) for item in (extra.get(key) or [])]
    if str(path) not in current:
        current.append(str(path))
    extra[key] = current
    write_settings(settings)
    repl.index = inputs.FileIndex(inputs.file_search_roots(repl.cwd, repl._extra_dirs()))
    repl.err(f"已加入 @ 查找目录：{path}")


def _cmd_remove_dir(repl: Repl, args: str) -> None:
    settings = read_settings()
    key = trust.project_key(repl.cwd)
    extra = settings.get("additional_directories") or {}
    current = [str(item) for item in (extra.get(key) or [])]
    target = str(Path(args.strip()).expanduser().resolve())
    if target not in current:
        repl.err(f"目录不在列表中：{target}")
        return
    extra[key] = [item for item in current if item != target]
    settings["additional_directories"] = extra
    write_settings(settings)
    repl.index = inputs.FileIndex(inputs.file_search_roots(repl.cwd, repl._extra_dirs()))
    repl.err(f"已移除 @ 查找目录：{target}")


def _cmd_history(repl: Repl, args: str) -> None:
    try:
        limit = max(1, int(args.strip())) if args.strip() else 10
    except ValueError:
        repl.err("用法：/history [条数]")
        return
    users = [(i, str(item.get("content") or "")) for i, item in enumerate(repl.controller.agent.items)
             if item.get("role") == "user"]
    for idx, text in users[-limit:]:
        repl.err(f"[{idx}] {text.strip().splitlines()[0][:100] if text.strip() else '(empty)'}")


def _cmd_image(repl: Repl, args: str) -> None:
    parts = args.split(maxsplit=1)
    if not parts:
        repl.err("用法：/image <路径> [说明]")
        return
    image_path = Path(parts[0])
    caption = parts[1] if len(parts) > 1 else ""
    ref = freeze_image(image_path.read_bytes(), repl.controller.agent.session, max_bytes=repl.image_max_bytes)
    agent = repl.controller.agent
    agent.load_transcript_if_edited()
    agent.items.append({"role": "user", "content": caption or f"[image: {image_path.name}]", "images": [ref], "origin": "user"})
    agent.save_transcript()
    repl.err(f"已加载图片：{image_path.name}")


def _cmd_steer(repl: Repl, args: str) -> None:
    if not args.strip():
        repl.err("用法：/steer <文字>")
        return
    repl.controller.steer(args)
    repl.err("已排队插话")


def _cmd_interrupt(repl: Repl, args: str) -> None:
    repl.controller.interrupt()


def _cmd_pwd(repl: Repl, args: str) -> None:
    repl.err(str(repl.cwd))


def _cmd_theme(repl: Repl, args: str) -> None:
    from . import style

    setting = args.strip().lower() or "auto"
    if setting not in style.THEMES:
        raise ValueError("theme must be auto, dark or light")
    settings = read_settings()
    settings["theme"] = setting
    write_settings(settings)
    repl.err("主题：" + setting + f"（实际 {style.detect(setting)}）")


def _cmd_shortcuts(repl: Repl, args: str) -> None:
    from . import tui

    for key, about in tui.SHORTCUTS:
        repl.err(f"  {key:<12} {about}")


COMMANDS: dict[str, tuple[str, str, Callable[[Repl, str], None]]] = {
    "help": ("会话", "显示命令帮助", _cmd_help),
    "exit": ("会话", "退出交互模式", _cmd_exit),
    "quit": ("会话", "退出交互模式", _cmd_exit),
    "new": ("会话", "新建会话", _cmd_new),
    "fork": ("会话", "复制当前会话为分支", _cmd_fork),
    "resume": ("会话", "恢复最近或指定会话", _cmd_resume),
    "rename": ("会话", "修改会话标题", _cmd_rename),
    "status": ("会话", "显示当前状态", _cmd_status),
    "usage": ("会话", "显示 token 用量", _cmd_usage),
    "history": ("会话", "列出最近的用户消息", _cmd_history),
    "diff": ("检查", "查看工作目录 git diff", _cmd_diff),
    "undo": ("检查", "撤销上一轮对话与文件", _cmd_undo),
    "rewind": ("检查", "回退到指定轮次 [both]", _cmd_rewind),
    "copy": ("检查", "复制最后一条或第 N 条回复", _cmd_copy),
    "context": ("检查", "显示或编辑转录路径", _cmd_context),
    "export": ("检查", "导出会话为 Markdown/HTML", _cmd_export),
    "model": ("模型", "查看或切换模型/协议", _cmd_model),
    "effort": ("模型", "查看或设置推理强度", _cmd_effort),
    "budget": ("模型", "查看或设置成本上限 (USD, off 取消)", _cmd_budget),
    "thinking": ("模型", "切换推理内容展示 [full]", _cmd_thinking),
    "mcp": ("配置", "管理或调用 MCP 服务器", _cmd_mcp),
    "skills": ("配置", "列出项目 skills", _cmd_skills),
    "add-dir": ("配置", "添加 @ 查找目录", _cmd_add_dir),
    "remove-dir": ("配置", "移除 @ 查找目录", _cmd_remove_dir),
    "image": ("输入", "加载图片 [说明]", _cmd_image),
    "steer": ("输入", "向运行中的模型插话", _cmd_steer),
    "interrupt": ("输入", "停止当前任务", _cmd_interrupt),
    "pwd": ("输入", "显示当前工作目录", _cmd_pwd),
    "theme": ("配置", "设置主题 auto/dark/light", _cmd_theme),
    "shortcuts": ("会话", "显示终端快捷键", _cmd_shortcuts),
}

"""Shared fixtures: keep private snapshot repositories out of the user's real home."""

from __future__ import annotations

import shutil
import sys
import tempfile

import pytest


@pytest.fixture(autouse=True)
def isolated_myhand_home(monkeypatch):
    # Must live outside tmp_path: tests often use tmp_path itself as workdir.
    home = tempfile.mkdtemp(prefix="myhand-home-")
    monkeypatch.setenv("MYHAND_HOME", home)
    try:
        yield home
    finally:
        shutil.rmtree(home, ignore_errors=True)


@pytest.fixture
def scripted_repl(monkeypatch):
    """Drive main()'s interactive setup with a line-mode REPL for scripted stdin.

    Production main() requires a TTY and always launches the full-screen TUI (as in
    FreeHand); offline tests inject this driver to exercise the non-UI REPL behaviour.
    """
    def run(argv):
        from myhand import cli, repl, tui, usercommands

        def read_line():
            sys.stderr.write("myhand> ")
            sys.stderr.flush()
            try:
                line = sys.stdin.readline()
            except KeyboardInterrupt:
                sys.stderr.write("\n")
                return None
            return line if line else None

        def fake_run_tui(controller, term, *, cwd, project, cfg, session,
                         image_max_bytes, spawn=None):
            shell = repl.Repl(
                controller, cfg=cfg, cwd=cwd, project=project, session=session,
                image_max_bytes=image_max_bytes,
                spawn=spawn or (lambda _path: controller),
            )
            shell.print_help()
            while True:
                raw = read_line()
                if raw is None:
                    print(file=sys.stderr)
                    return 0
                task = shell.run_line(raw)
                if shell.quit:
                    return 0
                if task is None:
                    continue
                if task.startswith("/"):
                    expanded = usercommands.expand(
                        cwd, task, project, repl.HARNESS_COMMANDS | set(repl.COMMANDS)
                    )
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

        monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
        monkeypatch.setattr(tui, "run_tui", fake_run_tui)
        return cli.main(argv)

    return run

"""POSIX helper: acquire a controlling terminal on fd 0, then exec the shell."""

from __future__ import annotations

import fcntl
import os
import sys
import termios


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    shell = args[0] if args else os.environ.get("SHELL") or "/bin/sh"
    try:
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    except OSError:
        pass
    os.execv(shell, [shell, "-i"])
    return 127


if __name__ == "__main__":
    sys.exit(main())

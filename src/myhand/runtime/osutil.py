"""OS helpers shared by the runtime: Git Bash execution and advisory session lock."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import weakref
from pathlib import Path
from types import TracebackType
from typing import Any

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

WINDOWS = os.name == "nt"
BASH_ENV = "MYHAND_BASH"
NO_BASH = ("no bash was found. Install Git for Windows (https://gitforwindows.org), which brings Git Bash, or set "
           f"{BASH_ENV} to the full path of bash.exe")

_CREATE_NO_WINDOW = 0x08000000
_CREATE_SUSPENDED = 0x00000004
_k32: Any = None
_ntdll: Any = None


def _kernel32() -> Any:
    global _k32, _ntdll
    if _k32 is None:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        ntdll = ctypes.WinDLL("ntdll")
        _k32, _ntdll = k32, ntdll
    return _k32


def _is_wsl_launcher(path: str) -> bool:
    """bash.exe in System32 (or the Store's alias) starts WSL: another file system and other tools."""
    low = path.replace("/", "\\").lower()
    return "\\system32\\" in low or "\\sysnative\\" in low or "\\windowsapps\\" in low


def find_bash() -> str | None:
    """The shell commands run in, or None when there is none.

    On Windows this is Git Bash: MYHAND_BASH when set, else the bash.exe of the Git for
    Windows that `git` on PATH belongs to, else its usual install directories, else a
    bash on PATH that is not the WSL launcher.
    """
    if not WINDOWS:
        return shutil.which("bash") or shutil.which("sh")
    named = os.environ.get(BASH_ENV)
    if named:
        return named if not _is_wsl_launcher(named) and Path(named).is_file() else None
    candidates: list[Path] = []
    git = shutil.which("git")
    if git:
        location = Path(git).resolve().parent
        candidates += [location.parent / "bin" / "bash.exe", location.parent.parent / "bin" / "bash.exe"]
    for variable in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        if os.environ.get(variable):
            candidates.append(Path(os.environ[variable]) / "Git" / "bin" / "bash.exe")
    if os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(os.environ["LOCALAPPDATA"]) / "Programs" / "Git" / "bin" / "bash.exe")
    for candidate in candidates:
        if candidate.is_file() and not _is_wsl_launcher(str(candidate)):
            return str(candidate)
    found = shutil.which("bash")
    return found if found and not _is_wsl_launcher(found) else None


def bash_env(env: dict[str, str]) -> dict[str, str]:
    """Git Bash's login profile changes to $HOME unless CHERE_INVOKING is set."""
    if WINDOWS:
        env.setdefault("CHERE_INVOKING", "1")
    return env


COMMAND_ENV = "__MYHAND_COMMAND"
# The command travels through a shell variable rather than an argv string: Git Bash parses
# its command line by its own rules, under which two backslashes inside quotes become one.
_EVAL = '__mh=$__MYHAND_COMMAND; unset __MYHAND_COMMAND; eval "$__mh"'
_EVAL_FILE = ('__mh=$(<"$__MYHAND_COMMAND_FILE"); rm -f "$__MYHAND_COMMAND_FILE"; '
              'unset __MYHAND_COMMAND_FILE; eval "$__mh"')
_ENV_VALUE_MAX = 30000  # Windows: 32767 characters for one variable and for a whole command line


def bash_argv(shell: str, command: str, env: dict[str, str], login: bool = True) -> list[str]:
    """Arguments that make *shell* run *command* with *env* (mutated on Windows)."""
    flag = "-lc" if login else "-c"
    if not WINDOWS:
        return [shell, flag, command]
    if len(command.encode("utf-16-le", "surrogatepass")) // 2 <= _ENV_VALUE_MAX:
        env[COMMAND_ENV] = command
        return [shell, flag, _EVAL]
    fd, name = tempfile.mkstemp(prefix="myhand-command-", suffix=".sh")
    with os.fdopen(fd, "wb") as f:
        f.write(command.encode("utf-8", "surrogateescape"))
    env[COMMAND_ENV + "_FILE"] = name.replace("\\", "/")
    return [shell, flag, _EVAL_FILE]


def popen(argv: Any, **kwargs: Any) -> subprocess.Popen[Any]:
    """Popen for a command that kill_tree() must end together with what it started.

    On Windows the child runs without a console window and inside a job object, so
    background jobs started with `nohup ... &` outlive both the command and MyHand.
    """
    if not WINDOWS:
        kwargs.setdefault("start_new_session", True)
        return subprocess.Popen(argv, **kwargs)
    flags = kwargs.pop("creationflags", 0) | _CREATE_NO_WINDOW
    try:
        k32 = _kernel32()
        job = k32.CreateJobObjectW(None, None)
    except (OSError, AttributeError):
        job = None
    if not job:
        return subprocess.Popen(argv, creationflags=flags, **kwargs)
    try:
        proc = subprocess.Popen(argv, creationflags=flags | _CREATE_SUSPENDED, **kwargs)
    except BaseException:
        k32.CloseHandle(job)
        raise
    handle = int(proc._handle)
    if k32.AssignProcessToJobObject(job, handle):
        proc._myhand_job = job
        weakref.finalize(proc, k32.CloseHandle, job)
    else:
        k32.CloseHandle(job)
    if _ntdll.NtResumeProcess(handle) != 0:
        proc.kill()
        proc.wait()
        raise OSError(f"could not start {argv!r}: the process stayed suspended")
    return proc


class SessionLocked(RuntimeError):
    """Another process is currently driving the same session."""


class SessionLock:
    """Non-blocking OS-level lock on `<session>/.state/session.lock`.

    A lock is held only for one `Agent.run()` (or `Controller.rewind()`), so
    sequential runs in one process never block each other while two processes
    cannot write the same transcript at once.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    def acquire(self) -> bool:
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if sys.platform == "win32":
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self) -> None:
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            if sys.platform == "win32":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> SessionLock:
        if not self.acquire():
            raise SessionLocked(f"session is locked by another process: {self.path.parent.parent}")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()

    def __del__(self) -> None:
        try:
            self.release()
        except Exception:
            pass

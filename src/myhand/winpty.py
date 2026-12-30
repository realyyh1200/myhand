"""Pure-ctypes Windows ConPTY for interactive terminal tabs (Windows 10 1809+)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import subprocess
import threading

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
STARTF_USESTDHANDLES = 0x00000100
EXTENDED_STARTUPINFO_PRESENT = 0x00080000


class COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", wintypes.STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
    ]


kernel32.CreatePipe.argtypes = [ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(wintypes.HANDLE),
                                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
kernel32.CreatePipe.restype = wintypes.BOOL
kernel32.SetNamedPipeHandleState.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
                                             ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)]
kernel32.SetNamedPipeHandleState.restype = wintypes.BOOL
kernel32.CreatePseudoConsole.argtypes = [COORD, wintypes.HANDLE, wintypes.HANDLE, wintypes.DWORD,
                                         ctypes.POINTER(ctypes.c_void_p)]
kernel32.CreatePseudoConsole.restype = ctypes.c_long
kernel32.ResizePseudoConsole.argtypes = [ctypes.c_void_p, COORD]
kernel32.ResizePseudoConsole.restype = ctypes.c_long
kernel32.ClosePseudoConsole.argtypes = [ctypes.c_void_p]
kernel32.ClosePseudoConsole.restype = None
kernel32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                                       ctypes.POINTER(ctypes.c_size_t)]
kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
kernel32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t,
                                               ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
                                               ctypes.POINTER(ctypes.c_size_t)]
kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL
kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
kernel32.DeleteProcThreadAttributeList.restype = None
kernel32.CreateProcessW.argtypes = [
    wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL,
    wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
    ctypes.POINTER(wintypes.STARTUPINFOW), ctypes.POINTER(wintypes.PROCESS_INFORMATION),
]
kernel32.CreateProcessW.restype = wintypes.BOOL
kernel32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                              ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
kernel32.ReadFile.restype = wintypes.BOOL
kernel32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                               ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
kernel32.WriteFile.restype = wintypes.BOOL
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL
kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.TerminateProcess.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL


def _check(ok: bool, what: str) -> None:
    if not ok:
        raise OSError(ctypes.get_last_error(), what)


def _size(rows: int, cols: int) -> COORD:
    return COORD(max(2, min(200, cols)), max(2, min(200, rows)))


class ConPty:
    """A pseudo console hosting one child process; interface mirrors Popen."""

    def __init__(self, argv: list[str], cwd: str | None = None, env: dict[str, str] | None = None,
                 rows: int = 30, cols: int = 100) -> None:
        in_read, in_write = wintypes.HANDLE(), wintypes.HANDLE()
        out_read, out_write = wintypes.HANDLE(), wintypes.HANDLE()
        self.in_write = self.out_read = None
        self.hpc = None
        self.proc = wintypes.PROCESS_INFORMATION()
        self._lock = threading.Lock()
        self._closed = False
        try:
            _check(kernel32.CreatePipe(ctypes.byref(in_read), ctypes.byref(in_write), None, 0, 0), "CreatePipe in")
            _check(kernel32.CreatePipe(ctypes.byref(out_read), ctypes.byref(out_write), None, 0, 0), "CreatePipe out")
            no_wait = wintypes.DWORD(0x1)  # PIPE_NOWAIT
            kernel32.SetNamedPipeHandleState(in_read, ctypes.byref(no_wait), None, None)
            self.in_write, self.out_read = in_write, out_read
            hpc = ctypes.c_void_p()
            hr = kernel32.CreatePseudoConsole(_size(rows, cols), in_read, out_write, 0, ctypes.byref(hpc))
            if hr != 0:
                raise OSError(hr, "CreatePseudoConsole")
            self.hpc = hpc
            kernel32.CloseHandle(in_read)
            kernel32.CloseHandle(out_write)
            in_read, out_write = None, None
            self._start(argv, cwd, env)
        except BaseException:
            for h in (in_read, out_write, self.in_write, self.out_read):
                if h:
                    kernel32.CloseHandle(h)
            if self.hpc:
                kernel32.ClosePseudoConsole(self.hpc)
            raise

    def _start(self, argv: list[str], cwd: str | None, env: dict[str, str] | None) -> None:
        size = ctypes.c_size_t()
        _check(kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size)), "attr size")
        buf = ctypes.create_string_buffer(size.value)
        _check(kernel32.InitializeProcThreadAttributeList(buf, 1, 0, ctypes.byref(size)), "attr init")
        try:
            _check(kernel32.UpdateProcThreadAttribute(
                buf, 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE, self.hpc, ctypes.sizeof(ctypes.c_void_p),
                None, None,
            ), "UpdateProcThreadAttribute")
            startup = STARTUPINFOEXW()
            startup.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
            startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES
            startup.StartupInfo.hStdInput = self.in_write
            startup.StartupInfo.hStdOutput = self.in_write
            startup.StartupInfo.hStdError = self.in_write
            startup.lpAttributeList = ctypes.addressof(buf)
            block = os.environ if env is None else env
            env_text = ("\0".join(f"{k}={v}" for k, v in block.items()) + "\0\0").encode("utf-16-le")
            cmd = subprocess.list2cmdline(argv)
            _check(kernel32.CreateProcessW(
                None, cmd, None, None, False, EXTENDED_STARTUPINFO_PRESENT,
                env_text, cwd, ctypes.byref(startup.StartupInfo), ctypes.byref(self.proc),
            ), "CreateProcessW")
        finally:
            kernel32.DeleteProcThreadAttributeList(buf)

    def read(self, length: int = 16384) -> bytes:
        with self._lock:
            buf = ctypes.create_string_buffer(length)
            got = wintypes.DWORD()
            if not kernel32.ReadFile(self.out_read, buf, length, ctypes.byref(got), None):
                return b""
            return buf.raw[:got.value]

    def write(self, data: bytes) -> int:
        with self._lock:
            buf = ctypes.create_string_buffer(data, len(data))
            got = wintypes.DWORD()
            if not kernel32.WriteFile(self.in_write, buf, len(data), ctypes.byref(got), None):
                return 0
            return got.value

    def resize(self, rows: int, cols: int) -> None:
        if self.hpc:
            kernel32.ResizePseudoConsole(self.hpc, _size(rows, cols))

    def poll(self) -> int | None:
        if not self.proc.hProcess:
            return -1
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(self.proc.hProcess, ctypes.byref(code))
        return None if code.value == 259 else code.value

    def wait(self, timeout: float = 5.0) -> int:
        if self.proc.hProcess:
            kernel32.WaitForSingleObject(self.proc.hProcess, int(max(0.0, timeout) * 1000))
        return self.poll() if self.poll() is not None else -1

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.poll() is None:
            kernel32.TerminateProcess(self.proc.hProcess, 1)
        if self.hpc:
            kernel32.ClosePseudoConsole(self.hpc)
        for h in (self.in_write, self.out_read, self.proc.hThread, self.proc.hProcess):
            if h:
                kernel32.CloseHandle(h)

    dispose = close


__all__ = ["ConPty"]

"""The few places chm differs between POSIX and Windows, in one module.

The bridge daemon, the Claude transport (a private Unix socket with peer
credential checks) and the Codex App Server proxy (select() on pipes, process
groups) are POSIX-only. On Windows they fail with UNSUPPORTED_MESSAGE instead of
a traceback. Everything else (imports, `chm --help`, `chm doctor`, the wire
format, the WebSocket framing) is portable.
"""
from __future__ import annotations

import re
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import sys
from typing import List, Optional

IS_WINDOWS = sys.platform == "win32"

UNSUPPORTED_MESSAGE = (
    "chm's messaging bridge needs POSIX features (Unix sockets, file locks, process groups) "
    "that Windows does not provide, so this command is not supported on Windows. "
    "`chm --help` and `chm doctor` work; run the bridge on macOS or Linux (or WSL)."
)

@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    ppid: Optional[int]
    name: str
    start: Optional[str]
    image: Optional[str] = None


if IS_WINDOWS:
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    MAX_PATH = 260

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * MAX_PATH),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetProcessTimes.argtypes = (
        wintypes.HANDLE, ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME),
    )
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    )
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W))
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W))
    _kernel32.Process32NextW.restype = wintypes.BOOL


class UnsupportedPlatform(ValueError):
    """A feature that cannot work on this platform. `code` is the machine-readable error code."""

    code = "unsupported-platform"


def require_posix() -> None:
    if IS_WINDOWS:
        raise UnsupportedPlatform(UNSUPPORTED_MESSAGE)


def try_lock(handle) -> bool:
    """Take an exclusive, non-blocking lock on an open file. False when someone else holds it.

    fcntl.flock on POSIX, msvcrt.locking (first byte) on Windows. The lock lasts
    until the file is closed.
    """
    if IS_WINDOWS:
        import msvcrt
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def pid_alive(pid: int) -> bool:
    """True when a process with this PID exists (a process we may not signal still counts)."""
    if IS_WINDOWS:
        handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if handle:
            _kernel32.CloseHandle(handle)
            return True
        return ctypes.get_last_error() == 5  # access denied: it exists
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _windows_process_rows():
    snapshot = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == INVALID_HANDLE_VALUE:
        return []
    rows = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        more = _kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            rows.append((int(entry.th32ProcessID), int(entry.th32ParentProcessID), entry.szExeFile))
            more = _kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snapshot)
    return rows


def _windows_process_details(pid: int):
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        created, exited, kernel, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        start = None
        if _kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                     ctypes.byref(kernel), ctypes.byref(user)):
            start = str((created.dwHighDateTime << 32) | created.dwLowDateTime)
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        image = buffer.value if _kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)) else None
        return start, image
    finally:
        _kernel32.CloseHandle(handle)


def _parse_posix_processes(output: str) -> List[ProcessInfo]:
    rows = []
    for line in output.splitlines():
        match = re.fullmatch(r"\s*(\d+)\s+(\d+)\s+(.{24})\s+(.+)", line)
        if match is None:
            continue
        pid, ppid, start, command = match.groups()
        image = command if "/" in command else None
        rows.append(ProcessInfo(int(pid), int(ppid), Path(command).name, start, image))
    return rows


def _posix_processes() -> List[ProcessInfo]:
    try:
        result = subprocess.run(
            ["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "lstart=", "-o", "comm="],
            capture_output=True, text=True, timeout=5,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    return _parse_posix_processes(result.stdout) if result.returncode == 0 else []


def list_processes() -> List[ProcessInfo]:
    """Return a snapshot of the process table."""
    if not IS_WINDOWS:
        return _posix_processes()
    processes = []
    for pid, ppid, name in _windows_process_rows():
        details = _windows_process_details(pid)
        start, image = details if details is not None else (None, None)
        processes.append(ProcessInfo(pid, ppid, name, start, image))
    return processes


def process_info(pid: int) -> Optional[ProcessInfo]:
    """Return identity details for *pid*, or None when it no longer exists."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    if not IS_WINDOWS:
        try:
            result = subprocess.run(
                ["ps", "-p", str(pid), "-o", "pid=", "-o", "ppid=", "-o", "lstart=", "-o", "comm="],
                capture_output=True, text=True, timeout=2,
                env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None
        rows = _parse_posix_processes(result.stdout) if result.returncode == 0 else []
        return rows[0] if rows else None
    row = next((row for row in _windows_process_rows() if row[0] == pid), None)
    if row is None:
        return None
    details = _windows_process_details(pid)
    start, image = details if details is not None else (None, None)
    return ProcessInfo(row[0], row[1], row[2], start, image)



"""The few places chm differs between POSIX and Windows, in one module.

The bridge daemon and the Claude transport run on both: Unix sockets with peer
credentials on POSIX, authenticated named pipes on Windows. The Codex App Server
proxy (select() on pipes, process groups) is POSIX-only and fails on Windows with
UNSUPPORTED_MESSAGE instead of a traceback.
"""
from __future__ import annotations

import re
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import sys
from typing import Callable, List, Optional

IS_WINDOWS = sys.platform == "win32"

UNSUPPORTED_MESSAGE = (
    "The Codex App Server connection needs POSIX features (Unix sockets, select() on pipes, process groups) "
    "that Windows does not provide, so it is not supported on Windows. "
    "Run the Codex side of the bridge on macOS or Linux (or WSL)."
)

ALIVE, DEAD, UNKNOWN = "alive", "dead", "unknown"


class ProcessLookupFailed(OSError):
    """The process table could not be read, so nothing is known about the PID."""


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


ERROR_NO_MORE_FILES = 18


def _windows_process_rows():
    """Every (pid, ppid, exe) in the process table; raises ProcessLookupFailed when it cannot be read."""
    snapshot = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == INVALID_HANDLE_VALUE:
        raise ProcessLookupFailed(ctypes.get_last_error(), "CreateToolhelp32Snapshot")
    rows = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        more = _kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        if not more and ctypes.get_last_error() != ERROR_NO_MORE_FILES:
            raise ProcessLookupFailed(ctypes.get_last_error(), "Process32FirstW")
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
    """Return a snapshot of the process table (empty when it cannot be read)."""
    if not IS_WINDOWS:
        return _posix_processes()
    try:
        rows = _windows_process_rows()
    except ProcessLookupFailed:
        return []
    processes = []
    for pid, ppid, name in rows:
        details = _windows_process_details(pid)
        start, image = details if details is not None else (None, None)
        processes.append(ProcessInfo(pid, ppid, name, start, image))
    return processes


def find_process(pid: int) -> Optional[ProcessInfo]:
    """Return identity details for *pid*, or None when no such process exists.

    Raises ProcessLookupFailed when the lookup itself failed (ps timed out, the
    process snapshot could not be taken): that says nothing about the PID. On
    Windows a process that refuses OpenProcess is returned with start None.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    if not IS_WINDOWS:
        try:
            result = subprocess.run(
                ["ps", "-p", str(pid), "-o", "pid=", "-o", "ppid=", "-o", "lstart=", "-o", "comm="],
                capture_output=True, text=True, timeout=2,
                env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise ProcessLookupFailed(f"ps failed: {type(exc).__name__}") from exc
        rows = _parse_posix_processes(result.stdout) if result.returncode == 0 else []
        if rows:
            return rows[0]
        if result.returncode == 1 and not result.stdout.strip():
            return None  # ps -p exits 1 with no rows when the PID does not exist
        raise ProcessLookupFailed(f"ps -p {pid} gave no usable answer (exit {result.returncode})")
    row = next((row for row in _windows_process_rows() if row[0] == pid), None)
    if row is None:
        return None
    details = _windows_process_details(pid)
    start, image = details if details is not None else (None, None)
    return ProcessInfo(row[0], row[1], row[2], start, image)


def process_info(pid: int) -> Optional[ProcessInfo]:
    """Return identity details for *pid*, or None when it does not exist or cannot be looked up.

    For identity checks that must fail closed. Anything that deletes or
    reclaims state must use process_liveness, which tells the two apart.
    """
    try:
        return find_process(pid)
    except ProcessLookupFailed:
        return None


def process_liveness(pid: int, same_process: Callable[[ProcessInfo], bool],
                     lookup: Optional[Callable[[int], Optional[ProcessInfo]]] = None) -> str:
    """ALIVE, DEAD or UNKNOWN for the process that *same_process* recognises.

    DEAD only when the PID is definitely gone or definitely belongs to another
    process (its start time does not match). A failed lookup, or a process
    whose start time cannot be read, is UNKNOWN.
    """
    try:
        current = (lookup or find_process)(pid)
    except ProcessLookupFailed:
        return UNKNOWN
    if current is None:
        return DEAD
    if not isinstance(current.start, str) or not current.start:
        return UNKNOWN
    return ALIVE if same_process(current) else DEAD

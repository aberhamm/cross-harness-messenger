"""The few places chm differs between POSIX and Windows, in one module.

The bridge daemon, the Claude transport (a private Unix socket with peer
credential checks) and the Codex App Server proxy (select() on pipes, process
groups) are POSIX-only. On Windows they fail with UNSUPPORTED_MESSAGE instead of
a traceback. Everything else (imports, `chm --help`, `chm doctor`, the wire
format, the WebSocket framing) is portable.
"""
from __future__ import annotations

import os
import subprocess
import sys
from typing import Optional

IS_WINDOWS = sys.platform == "win32"

UNSUPPORTED_MESSAGE = (
    "chm's messaging bridge needs POSIX features (Unix sockets, file locks, process groups) "
    "that Windows does not provide, so this command is not supported on Windows. "
    "`chm --help` and `chm doctor` work; run the bridge on macOS or Linux (or WSL)."
)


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
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return ctypes.windll.kernel32.GetLastError() == 5  # access denied: it exists
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def getuid() -> int:
    """The POSIX user id; -1 on Windows, where ownership is not checked by uid."""
    return os.getuid() if hasattr(os, "getuid") else -1


def ps_field(pid: int, field: str, timeout: float) -> Optional[str]:
    """`ps -p PID -o FIELD=` in the C locale and UTC, or None (not found, no ps, Windows)."""
    if IS_WINDOWS:
        return None
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", field + "="], capture_output=True, text=True,
                                timeout=timeout, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    except FileNotFoundError:
        return None
    return result.stdout.strip() if result.returncode == 0 else None

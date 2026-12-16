"""OMP extension endpoint discovery and authenticated local delivery."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import socket
import sys
from typing import Any, Dict, Optional

from .. import namespace as ns
from .._platform import ALIVE, DEAD, find_process, process_liveness

_MAX_RECORD = 64 * 1024
_MAX_REPLY = 1024 * 1024
# The extension estimates its start as now - process.uptime(). Bun's uptime
# clock starts when the runtime initializes, after the OS has created the
# process, so the estimate lands late by the executable's load time (seen at
# 4.6 s on Windows). A reused PID can only belong to a process that started
# after the original wrote its record, so an OS start that precedes the
# estimate is safe to accept; only the small forward slack covers clock skew.
_START_EARLY_SLACK = 120.0
_START_LATE_SLACK = 2.0


def _read_private(path: Path) -> Dict[str, Any]:
    if path.is_symlink() or path.stat().st_size > _MAX_RECORD:
        raise ValueError("OMP endpoint metadata is unsafe or too large")
    if sys.platform != "win32" and path.stat().st_mode & 0o077:
        raise ValueError("OMP endpoint metadata is not owner-only")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("OMP endpoint metadata is not an object")
    return value


def registry_dir(root: Optional[Path] = None) -> Path:
    return Path(root or ns.current().state_root()) / "omp" / "sessions"


def process_matches(current: Any, record: Dict[str, Any]) -> bool:
    expected = record.get("process_start")
    if current is None or not isinstance(current.start, str):
        return False
    if isinstance(expected, str) and " ".join(current.start.split()) == " ".join(expected.split()):
        return True
    approximate = record.get("process_started_at")
    if not isinstance(approximate, str):
        return False
    try:
        observed = dt.datetime.fromisoformat(approximate.replace("Z", "+00:00")).timestamp()
        if sys.platform == "win32":
            actual = (int(current.start) - 116444736000000000) / 10_000_000
        else:
            actual = dt.datetime.strptime(current.start, "%a %b %d %H:%M:%S %Y").replace(tzinfo=dt.timezone.utc).timestamp()
        return -_START_EARLY_SLACK < actual - observed < _START_LATE_SLACK
    except (ValueError, OverflowError):
        return False

def record_liveness(record: Dict[str, Any]) -> str:
    """ALIVE, DEAD or UNKNOWN for the process that wrote *record*.

    DEAD only when its PID is gone or now belongs to another process; a lookup
    that failed, or a process whose start time cannot be read, is UNKNOWN.
    """
    pid = record.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return DEAD  # no process can ever match it
    return process_liveness(pid, lambda current: process_matches(current, record), lookup=find_process)


def record_is_live(record: Dict[str, Any]) -> bool:
    """True only when the record's PID is verified to belong to the process that wrote it.

    Unknown counts as not live: delivery must not go to an endpoint it cannot verify.
    """
    return record_liveness(record) == ALIVE


def record_paths(root: Optional[Path] = None) -> list:
    directory = registry_dir(root)
    if not directory.is_dir():
        return []
    return [path for path in directory.glob("*.json") if not path.name.endswith(".secret.json")]


def endpoint_record(session_id: str, root: Optional[Path] = None) -> Dict[str, Any]:
    matches = []
    for path in record_paths(root):
        try:
            record = _read_private(path)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if record.get("session_id") == session_id:
            matches.append(record)
    if not matches:
        raise ValueError("OMP extension endpoint is unavailable; nothing submitted")
    # A resumed or restarted session leaves its old record behind; only the
    # record whose process is still alive identifies the endpoint.
    states = [(record, record_liveness(record)) for record in matches]
    live = [record for record, state in states if state == ALIVE]
    if not live:
        if any(state != DEAD for _, state in states):
            raise ValueError("OMP extension endpoint could not be verified; nothing submitted")
        raise ValueError("OMP extension endpoint is stale; nothing submitted")
    if len(live) != 1:
        raise ValueError("OMP extension endpoint is ambiguous; nothing submitted")
    return live[0]


def live_records(root: Optional[Path] = None) -> list:
    """Readable records whose PID still belongs to the process that wrote them."""
    live = []
    for path in record_paths(root):
        try:
            record = _read_private(path)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if record_is_live(record):
            live.append(record)
    return live


def prune_records(root: Optional[Path] = None, dry_run: bool = False,
                  unknown: Optional[list] = None) -> list:
    """Remove records (and their secrets) whose process is definitely gone or was replaced.

    Uses the same identity test as delivery, so a PID reused by an unrelated
    process still counts as dead. A record whose process cannot be checked
    (the lookup failed, or its start time is unreadable) is kept and, when
    *unknown* is a list, appended to it. Returns the paths removed (or that
    would be removed with dry_run).
    """
    removed = []
    for path in record_paths(root):
        try:
            record = _read_private(path)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        state = record_liveness(record)
        if state != DEAD:
            if state != ALIVE and unknown is not None:
                unknown.append(path)
            continue
        removed.append(path)
        if dry_run:
            continue
        secret = record.get("secret_file")
        for target in (path, Path(str(secret)) if secret else None):
            if target is None:
                continue
            try:
                # Only delete inside the registry, whatever the record claims.
                if target.parent.resolve() == path.parent.resolve():
                    target.unlink(missing_ok=True)
            except OSError:
                pass
    for pid, path in _failure_logs(root) + _partial_writes(root):
        if not _definitely_not_omp(pid):
            continue
        removed.append(path)
        if not dry_run:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    return removed


def _partial_writes(root: Optional[Path] = None) -> list:
    """Temp files from interrupted record writes: `<name>.<pid>.<hex>.tmp`."""
    directory = registry_dir(root)
    if not directory.is_dir():
        return []
    found = []
    for path in directory.glob("*.tmp"):
        parts = path.name.split(".")
        if len(parts) >= 4 and parts[-3].isdigit():
            found.append((int(parts[-3]), path))
    return found


def _failure_logs(root: Optional[Path] = None) -> list:
    directory = registry_dir(root)
    if not directory.is_dir():
        return []
    logs = []
    for path in directory.glob("*.error.log"):
        stem = path.name[:-len(".error.log")]
        if stem.isdigit():
            logs.append((int(stem), path))
    return logs


def _omp_name(current: Any) -> bool:
    return bool(current and str(current.name or "").lower().startswith("omp"))


def _is_running_omp(pid: int) -> bool:
    try:
        return _omp_name(find_process(pid))
    except OSError:
        return False


def _definitely_not_omp(pid: int) -> bool:
    """True only when *pid* is verified gone or verified to be something other than OMP."""
    try:
        return not _omp_name(find_process(pid))
    except OSError:
        return False


def endpoint_failures(root: Optional[Path] = None) -> Dict[int, str]:
    """Reasons the extension recorded for running OMP processes with no endpoint."""
    failures = {}
    for pid, path in _failure_logs(root):
        if not _is_running_omp(pid):
            continue
        try:
            if path.stat().st_size > _MAX_RECORD:
                continue
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        failures[pid] = text.splitlines()[-1] if text else "unknown error"
    return failures


def _exchange_windows(endpoint: str, packet: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    handle = create_file(endpoint, 0xC0000000, 0, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise OSError(ctypes.get_last_error(), "could not open OMP named pipe")
    try:
        written = wintypes.DWORD()
        if not kernel32.WriteFile(handle, packet, len(packet), ctypes.byref(written), None):
            raise OSError(ctypes.get_last_error(), "could not write OMP named pipe")
        chunks = bytearray()
        buffer = ctypes.create_string_buffer(65536)
        while b"\n" not in chunks:
            count = wintypes.DWORD()
            ok = kernel32.ReadFile(handle, buffer, len(buffer), ctypes.byref(count), None)
            if count.value:
                chunks.extend(buffer.raw[:count.value])
            if not ok:
                error = ctypes.get_last_error()
                if error != 234:  # ERROR_MORE_DATA
                    raise OSError(error, "could not read OMP named pipe")
            if len(chunks) > _MAX_REPLY:
                raise ValueError("OMP endpoint reply is too large")
        return bytes(chunks).split(b"\n", 1)[0]
    finally:
        kernel32.CloseHandle(handle)


def _exchange(endpoint: str, packet: bytes) -> bytes:
    if sys.platform == "win32":
        return _exchange_windows(endpoint, packet)
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(10)
        connection.connect(endpoint)
        connection.sendall(packet)
        chunks = bytearray()
        while b"\n" not in chunks:
            block = connection.recv(65536)
            if not block:
                raise ValueError("incomplete OMP endpoint reply")
            chunks.extend(block)
            if len(chunks) > _MAX_REPLY:
                raise ValueError("OMP endpoint reply is too large")
        return bytes(chunks).split(b"\n", 1)[0]


def deliver(session_id: str, text: str, client_id: str, root: Optional[Path] = None) -> Dict[str, Any]:
    record = endpoint_record(session_id, root)
    secret_path = Path(str(record.get("secret_file") or ""))
    secret = _read_private(secret_path).get("secret")
    if not isinstance(secret, str) or not secret:
        raise ValueError("OMP endpoint authentication is unavailable; nothing submitted")
    request = json.dumps({"version": 1, "secret": secret, "client_id": client_id, "text": text},
                         ensure_ascii=False).encode("utf-8") + b"\n"
    try:
        response = json.loads(_exchange(str(record["endpoint"]), request))
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        return {"status": "ambiguous", "reason": str(exc), "method": "omp-extension"}
    if not isinstance(response, dict):
        return {"status": "ambiguous", "reason": "invalid OMP endpoint reply", "method": "omp-extension"}
    if response.get("ok") is True and response.get("status") in {"submitted", "queued"}:
        return {"status": response["status"], "method": "omp-extension", "duplicate": bool(response.get("duplicate"))}
    return {"status": "failed", "reason": str(response.get("error") or "OMP endpoint refused delivery"),
            "method": "omp-extension"}

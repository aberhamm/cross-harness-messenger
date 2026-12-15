"""Private Win32 primitives for Claude's authenticated named-pipe transport."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import re
import threading
import time

ERROR_PIPE_CONNECTED = 535
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
ERROR_MORE_DATA = 234
ERROR_OPERATION_ABORTED = 995
ERROR_IO_PENDING = 997
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x102
THREAD_TERMINATE = 0x0001
FILE_FLAG_OVERLAPPED = 0x40000000
POLL_SECONDS = 0.2
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
CREATE_NEW = 1
FILE_ATTRIBUTE_NORMAL = 0x80
SECURITY_SQOS_PRESENT = 0x00100000
SECURITY_IDENTIFICATION = 0x00010000
PIPE_ACCESS_DUPLEX = 0x00000003
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_TYPE_BYTE = 0
PIPE_READMODE_BYTE = 0
PIPE_WAIT = 0
PIPE_REJECT_REMOTE_CLIENTS = 0x8
SDDL_REVISION_1 = 1
SE_FILE_OBJECT = 1
DACL_SECURITY_INFORMATION = 0x4
OWNER_SECURITY_INFORMATION = 0x1
AclSizeInformation = 2
ACCESS_ALLOWED_ACE_TYPE = 0
ACCESS_DENIED_ACE_TYPE = 1
TOKEN_QUERY = 0x0008
TokenUser = 1

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", wintypes.LPVOID),
                ("bInheritHandle", wintypes.BOOL)]

class ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [("AceCount", wintypes.DWORD), ("AclBytesInUse", wintypes.DWORD),
                ("AclBytesFree", wintypes.DWORD)]

class OVERLAPPED(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]

class ACE_HEADER(ctypes.Structure):
    _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", wintypes.WORD)]

class ACCESS_ALLOWED_ACE(ctypes.Structure):
    _fields_ = [("Header", ACE_HEADER), ("Mask", wintypes.DWORD), ("SidStart", wintypes.DWORD)]

kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
advapi32.GetAce.restype = wintypes.BOOL
advapi32.EqualSid.restype = wintypes.BOOL
kernel32.GetCurrentProcess.restype = wintypes.HANDLE
advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                         ctypes.POINTER(wintypes.DWORD)]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED)]
kernel32.CancelIoEx.restype = wintypes.BOOL
kernel32.GetOverlappedResult.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED),
                                         ctypes.POINTER(wintypes.DWORD), wintypes.BOOL]
kernel32.GetOverlappedResult.restype = wintypes.BOOL
kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenThread.restype = wintypes.HANDLE
kernel32.CancelSynchronousIo.argtypes = [wintypes.HANDLE]
kernel32.CancelSynchronousIo.restype = wintypes.BOOL


def pipe_path(value):
    path = os.fspath(value)
    if not re.fullmatch(r"\\\\\.\\pipe\\(?:LOCAL\\)?cc-msg-[0-9a-f]{32}", path, re.I):
        raise ValueError("Expected a local Claude cc-msg named pipe")
    return path


def ascii_lower(value):
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in value)


def _error(label):
    raise OSError(ctypes.get_last_error(), label)


def _security():
    # OW is the token owner. SYSTEM and built-in Administrators are permitted for
    # Windows maintenance, but no other principal receives an allow ACE.
    descriptor = wintypes.LPVOID()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            "D:P(A;;GA;;;OW)(A;;GA;;;SY)(A;;GA;;;BA)", SDDL_REVISION_1,
            ctypes.byref(descriptor), None):
        _error("ConvertStringSecurityDescriptorToSecurityDescriptorW")
    attrs = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), descriptor, False)
    return descriptor, attrs


def _overlapped(handle, label, start, timeout=None, stop=None, partial_ok=()):
    """Run one overlapped operation on *handle* and return the bytes it transferred.

    *start* issues the call with a pointer to the OVERLAPPED. The wait is cut
    off after *timeout* seconds (None: no limit) or once *stop* is set; the
    operation is then cancelled and settled before TimeoutError is raised, so
    the kernel never writes into freed buffers. An operation that completes
    while it is being cancelled counts as done.
    """
    event = kernel32.CreateEventW(None, True, False, None)
    if not event:
        _error("CreateEventW")
    try:
        overlapped = OVERLAPPED()
        overlapped.hEvent = event
        pointer = ctypes.pointer(overlapped)
        if not start(pointer):
            error = ctypes.get_last_error()
            if error == ERROR_PIPE_CONNECTED:
                return 0
            if error != ERROR_IO_PENDING and error not in partial_ok:
                raise OSError(error, label)
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while True:
            remaining = POLL_SECONDS if deadline is None else min(POLL_SECONDS, deadline - time.monotonic())
            waited = kernel32.WaitForSingleObject(event, max(0, int(remaining * 1000)))
            if waited == WAIT_OBJECT_0:
                break
            if waited != WAIT_TIMEOUT:
                error = ctypes.get_last_error()
                kernel32.CancelIoEx(handle, pointer)
                _settle(handle, pointer)
                raise OSError(error, f"{label}: WaitForSingleObject")
            expired = deadline is not None and time.monotonic() >= deadline
            if expired or (stop is not None and stop.is_set()):
                kernel32.CancelIoEx(handle, pointer)
                done, count, error = _settle(handle, pointer)
                if done or error in partial_ok:
                    return count
                if error == ERROR_OPERATION_ABORTED:
                    raise TimeoutError(f"{label} timed out" if expired else f"{label} cancelled")
                raise OSError(error, label)
        done, count, error = _settle(handle, pointer)
        if done or error in partial_ok:
            return count
        raise OSError(error, label)
    finally:
        kernel32.CloseHandle(event)


def _settle(handle, pointer):
    """Wait for an issued (possibly cancelled) operation to finish: (succeeded, bytes, error)."""
    count = wintypes.DWORD()
    if kernel32.GetOverlappedResult(handle, pointer, ctypes.byref(count), True):
        return True, count.value, 0
    return False, count.value, ctypes.get_last_error()


def create_pipe(path, first=True):
    """Create one listening instance; overlapped, so connects and reads can be bounded."""
    descriptor, attrs = _security()
    try:
        flags = (PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED
                 | (FILE_FLAG_FIRST_PIPE_INSTANCE if first else 0))
        handle = kernel32.CreateNamedPipeW(
            pipe_path(path), flags,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            16, 65536, 65536, 3000, ctypes.byref(attrs))
        if handle == INVALID_HANDLE_VALUE:
            _error("CreateNamedPipeW")
        return handle
    finally:
        kernel32.LocalFree(descriptor)


def connect_pipe(handle, stop=None):
    """Wait for a client on a listening instance. False when *stop* was set first."""
    try:
        _overlapped(handle, "ConnectNamedPipe", lambda pointer: kernel32.ConnectNamedPipe(handle, pointer),
                    stop=stop)
    except TimeoutError:
        return False
    return True


def open_pipe(path):
    """Open a client handle; overlapped, like every pipe handle here, so I/O can be bounded."""
    flags = SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION | FILE_FLAG_OVERLAPPED
    handle = kernel32.CreateFileW(pipe_path(path), GENERIC_READ | GENERIC_WRITE, 0, None,
                                  OPEN_EXISTING, flags, None)
    if handle == INVALID_HANDLE_VALUE:
        _error("CreateFileW")
    return handle


def close(handle):
    if handle not in (None, INVALID_HANDLE_VALUE) and not kernel32.CloseHandle(handle):
        _error("CloseHandle")


def disconnect(handle):
    kernel32.FlushFileBuffers(handle)
    kernel32.DisconnectNamedPipe(handle)


def server_pid(handle):
    pid = wintypes.ULONG()
    if not kernel32.GetNamedPipeServerProcessId(handle, ctypes.byref(pid)):
        _error("GetNamedPipeServerProcessId")
    return pid.value


def client_pid(handle):
    pid = wintypes.ULONG()
    if not kernel32.GetNamedPipeClientProcessId(handle, ctypes.byref(pid)):
        _error("GetNamedPipeClientProcessId")
    return pid.value


def _remaining(deadline):
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def write_all(handle, data, timeout=None):
    """Write every byte to an overlapped pipe handle; TimeoutError after *timeout* seconds in all."""
    deadline = None if timeout is None else time.monotonic() + timeout
    view = memoryview(data)
    while view:
        chunk = view[:65536].tobytes()
        count = _overlapped(handle, "WriteFile",
                            lambda pointer: kernel32.WriteFile(handle, chunk, len(chunk), None, pointer),
                            timeout=_remaining(deadline))
        if not count:
            raise OSError("WriteFile made no progress")
        view = view[count:]


def _write_file(handle, data):
    """Synchronous write for an ordinary (non-overlapped) file handle."""
    view = memoryview(data)
    while view:
        written = wintypes.DWORD()
        chunk = view[:65536]
        if not kernel32.WriteFile(handle, chunk.tobytes(), len(chunk), ctypes.byref(written), None):
            _error("WriteFile")
        if not written.value:
            raise OSError("WriteFile made no progress")
        view = view[written.value:]


def flush(handle, timeout=None):
    """Wait until the reader has taken everything written; with *timeout*, give up after it.

    FlushFileBuffers has no overlapped form, so a bounded flush runs on a helper
    thread and is cancelled (CancelSynchronousIo, then CancelIoEx) at the limit.
    The caller closes the handle afterwards, which ends any flush still pending.
    """
    if timeout is None:
        if not kernel32.FlushFileBuffers(handle):
            _error("FlushFileBuffers")
        return
    outcome = {}

    def run():
        outcome["error"] = 0 if kernel32.FlushFileBuffers(handle) else ctypes.get_last_error()

    worker = threading.Thread(target=run, name="chm-pipe-flush", daemon=True)
    worker.start()
    worker.join(max(0.0, timeout))
    if worker.is_alive():
        thread = kernel32.OpenThread(THREAD_TERMINATE, False, worker.native_id)
        if thread:
            try:
                kernel32.CancelSynchronousIo(thread)
            finally:
                kernel32.CloseHandle(thread)
        kernel32.CancelIoEx(handle, None)
        worker.join(0.5)
        raise TimeoutError("FlushFileBuffers timed out")
    if outcome.get("error"):
        raise OSError(outcome["error"], "FlushFileBuffers")


def read_chunk(handle, size=65536, timeout=None, stop=None):
    """Read what is available from an overlapped pipe handle: b"" at end of stream.

    TimeoutError when nothing arrives within *timeout* seconds or *stop* is set.
    """
    buffer = ctypes.create_string_buffer(size)
    try:
        count = _overlapped(handle, "ReadFile", lambda pointer: kernel32.ReadFile(handle, buffer, size, None, pointer),
                            timeout=timeout, stop=stop, partial_ok=(ERROR_MORE_DATA,))
    except OSError as exc:
        if isinstance(exc, TimeoutError):
            raise
        if exc.errno in (ERROR_BROKEN_PIPE, ERROR_NO_DATA):
            return b""
        raise
    return buffer.raw[:count]


def publish_private(path, data):
    descriptor, attrs = _security()
    try:
        handle = kernel32.CreateFileW(str(path), GENERIC_WRITE, 0, ctypes.byref(attrs), CREATE_NEW,
                                      FILE_ATTRIBUTE_NORMAL, None)
        if handle == INVALID_HANDLE_VALUE:
            _error("CreateFileW private file")
        try:
            _write_file(handle, data)
            kernel32.FlushFileBuffers(handle)
        finally:
            close(handle)
    finally:
        kernel32.LocalFree(descriptor)


def _well_known_sid(sddl):
    descriptor = wintypes.LPVOID()
    # Produce a descriptor containing one ACE, then return the SID pointer while
    # retaining the descriptor in the caller.
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            f"D:(A;;GA;;;{sddl})", SDDL_REVISION_1, ctypes.byref(descriptor), None):
        _error("ConvertStringSecurityDescriptorToSecurityDescriptorW")
    dacl = wintypes.LPVOID()
    present, defaulted = wintypes.BOOL(), wintypes.BOOL()
    if not advapi32.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present), ctypes.byref(dacl),
                                              ctypes.byref(defaulted)):
        kernel32.LocalFree(descriptor)
        _error("GetSecurityDescriptorDacl")
    ace = wintypes.LPVOID()
    if not advapi32.GetAce(dacl, 0, ctypes.byref(ace)):
        kernel32.LocalFree(descriptor)
        _error("GetAce")
    sid = ctypes.c_void_p(ace.value + ACCESS_ALLOWED_ACE.SidStart.offset)
    return descriptor, sid


def _token_user():
    """Return (buffer, sid) for this process's user; the SID lives inside the buffer."""
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        _error("OpenProcessToken")
    try:
        size = wintypes.DWORD()
        advapi32.GetTokenInformation(token, TokenUser, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, TokenUser, buffer, size, ctypes.byref(size)):
            _error("GetTokenInformation")
        return buffer, ctypes.c_void_p.from_buffer(buffer)
    finally:
        kernel32.CloseHandle(token)


def private_acl(path):
    """True when the file is owned by this user (or SYSTEM/Administrators) and no one else is allowed in."""
    owner = wintypes.LPVOID()
    dacl = wintypes.LPVOID()
    descriptor = wintypes.LPVOID()
    result = advapi32.GetNamedSecurityInfoW(str(path), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION | OWNER_SECURITY_INFORMATION,
                                            ctypes.byref(owner), None, ctypes.byref(dacl), None,
                                            ctypes.byref(descriptor))
    if result:
        raise OSError(result, "GetNamedSecurityInfoW")
    system_desc = admin_desc = owner_rights_desc = None
    try:
        _user_buffer, user = _token_user()
        owner_rights_desc, owner_rights = _well_known_sid("OW")
        system_desc, system = _well_known_sid("SY")
        admin_desc, admin = _well_known_sid("BA")
        if not owner or not any(advapi32.EqualSid(owner, expected) for expected in (user, system, admin)):
            return False
        info = ACL_SIZE_INFORMATION()
        if not dacl or not advapi32.GetAclInformation(dacl, ctypes.byref(info), ctypes.sizeof(info), AclSizeInformation):
            return False
        allowed = (user, owner_rights, system, admin)
        for index in range(info.AceCount):
            ace = wintypes.LPVOID()
            if not advapi32.GetAce(dacl, index, ctypes.byref(ace)):
                _error("GetAce")
            header = ctypes.cast(ace, ctypes.POINTER(ACE_HEADER)).contents
            if header.AceType == ACCESS_DENIED_ACE_TYPE:
                continue
            if header.AceType != ACCESS_ALLOWED_ACE_TYPE:
                return False  # callback/object ACEs could grant access we cannot evaluate here
            sid = ctypes.c_void_p(ace.value + ACCESS_ALLOWED_ACE.SidStart.offset)
            if not any(advapi32.EqualSid(sid, expected) for expected in allowed):
                return False
        return True
    finally:
        if owner_rights_desc:
            kernel32.LocalFree(owner_rights_desc)
        if system_desc:
            kernel32.LocalFree(system_desc)
        if admin_desc:
            kernel32.LocalFree(admin_desc)
        if descriptor:
            kernel32.LocalFree(descriptor)

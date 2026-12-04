"""Private Win32 primitives for Claude's authenticated named-pipe transport."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import re

ERROR_PIPE_CONNECTED = 535
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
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


def create_pipe(path, first=True):
    descriptor, attrs = _security()
    try:
        flags = PIPE_ACCESS_DUPLEX | (FILE_FLAG_FIRST_PIPE_INSTANCE if first else 0)
        handle = kernel32.CreateNamedPipeW(
            pipe_path(path), flags,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            16, 65536, 65536, 3000, ctypes.byref(attrs))
        if handle == INVALID_HANDLE_VALUE:
            _error("CreateNamedPipeW")
        return handle
    finally:
        kernel32.LocalFree(descriptor)


def connect_pipe(handle):
    if kernel32.ConnectNamedPipe(handle, None):
        return
    error = ctypes.get_last_error()
    if error != ERROR_PIPE_CONNECTED:
        raise OSError(error, "ConnectNamedPipe")


def open_pipe(path):
    handle = kernel32.CreateFileW(pipe_path(path), GENERIC_READ | GENERIC_WRITE, 0, None,
                                  OPEN_EXISTING, SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, None)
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


def write_all(handle, data):
    view = memoryview(data)
    while view:
        written = wintypes.DWORD()
        chunk = view[:65536]
        if not kernel32.WriteFile(handle, chunk.tobytes(), len(chunk), ctypes.byref(written), None):
            _error("WriteFile")
        if not written.value:
            raise OSError("WriteFile made no progress")
        view = view[written.value:]


def flush(handle):
    if not kernel32.FlushFileBuffers(handle):
        _error("FlushFileBuffers")


def read_chunk(handle, size=65536):
    buffer = ctypes.create_string_buffer(size)
    read = wintypes.DWORD()
    if not kernel32.ReadFile(handle, buffer, size, ctypes.byref(read), None):
        error = ctypes.get_last_error()
        if error in (ERROR_BROKEN_PIPE, ERROR_NO_DATA):
            return b""
        raise OSError(error, "ReadFile")
    return buffer.raw[:read.value]


def publish_private(path, data):
    descriptor, attrs = _security()
    try:
        handle = kernel32.CreateFileW(str(path), GENERIC_WRITE, 0, ctypes.byref(attrs), CREATE_NEW,
                                      FILE_ATTRIBUTE_NORMAL, None)
        if handle == INVALID_HANDLE_VALUE:
            _error("CreateFileW private file")
        try:
            write_all(handle, data)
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

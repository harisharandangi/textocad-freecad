# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 GadiDokan Private Limited
"""Per-user Windows named pipe server (X1).

Security, in layers:
- the pipe's DACL is protected and grants access to the current user's SID only (no Everyone read, no admins);
- ``PIPE_REJECT_REMOTE_CLIENTS`` refuses SMB clients; there is no TCP listener anywhere;
- the first instance is created with ``FILE_FLAG_FIRST_PIPE_INSTANCE`` under a random name, so nobody can
squat it;
- every accepted client is peer-checked: its process (GetNamedPipeClientProcessId) must run as the same user
SID;
- the protocol then requires the explicit pairing proof before any document method.

Overlapped I/O through ``_winapi`` lets the reader thread wait on a read while the host thread writes a reply.
"""

from __future__ import annotations

import _winapi
import contextlib
import ctypes
import ctypes.wintypes as wt
import secrets
import threading
from collections.abc import Callable

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

PIPE_ACCESS_DUPLEX = 0x3
FILE_FLAG_OVERLAPPED = 0x40000000
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_TYPE_BYTE = 0x0
PIPE_READMODE_BYTE = 0x0
PIPE_WAIT = 0x0
PIPE_REJECT_REMOTE_CLIENTS = 0x8
PIPE_UNLIMITED_INSTANCES = 255
TOKEN_QUERY = 0x8
TOKEN_USER_CLASS = 1
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SDDL_REVISION_1 = 1
INVALID_HANDLE_VALUE = wt.HANDLE(-1).value
INFINITE = 0xFFFFFFFF
ERROR_BROKEN_PIPE = 109
ERROR_PIPE_CONNECTED = 535
ERROR_IO_PENDING = 997
ERROR_MORE_DATA = 234


class SECURITY_ATTRIBUTES(ctypes.Structure):  # noqa: N801 (Win32 name)
    _fields_ = [("nLength", wt.DWORD), ("lpSecurityDescriptor", wt.LPVOID), ("bInheritHandle", wt.BOOL)]


_kernel32.GetCurrentProcess.restype = wt.HANDLE
_kernel32.OpenProcess.restype = wt.HANDLE
_kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
_kernel32.CloseHandle.argtypes = [wt.HANDLE]
_kernel32.DisconnectNamedPipe.argtypes = [wt.HANDLE]
_kernel32.LocalFree.argtypes = [wt.LPVOID]
_kernel32.LocalFree.restype = wt.LPVOID
_kernel32.CreateNamedPipeW.restype = wt.HANDLE
_kernel32.CreateNamedPipeW.argtypes = [
    wt.LPCWSTR,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    ctypes.POINTER(SECURITY_ATTRIBUTES),
]
_kernel32.GetNamedPipeClientProcessId.argtypes = [wt.HANDLE, ctypes.POINTER(wt.ULONG)]
_advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
_advapi32.GetTokenInformation.argtypes = [
    wt.HANDLE,
    ctypes.c_int,
    wt.LPVOID,
    wt.DWORD,
    ctypes.POINTER(wt.DWORD),
]
_advapi32.ConvertSidToStringSidW.argtypes = [wt.LPVOID, ctypes.POINTER(wt.LPWSTR)]
_advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
    wt.LPCWSTR,
    wt.DWORD,
    ctypes.POINTER(wt.LPVOID),
    ctypes.POINTER(wt.ULONG),
]


def _fail(what: str) -> OSError:
    code = ctypes.get_last_error()
    return OSError(code, f"{what} failed: {ctypes.FormatError(code)}")


def _sid_of_process(process: int) -> str:
    token = wt.HANDLE()
    if not _advapi32.OpenProcessToken(wt.HANDLE(process), TOKEN_QUERY, ctypes.byref(token)):
        raise _fail("OpenProcessToken")
    try:
        size = wt.DWORD(0)
        _advapi32.GetTokenInformation(token, TOKEN_USER_CLASS, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not _advapi32.GetTokenInformation(token, TOKEN_USER_CLASS, buffer, size, ctypes.byref(size)):
            raise _fail("GetTokenInformation")
        sid_pointer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        text = wt.LPWSTR()
        if not _advapi32.ConvertSidToStringSidW(sid_pointer, ctypes.byref(text)):
            raise _fail("ConvertSidToStringSidW")
        try:
            return str(text.value)
        finally:
            _kernel32.LocalFree(ctypes.cast(text, wt.LPVOID))
    finally:
        _kernel32.CloseHandle(token)


def current_user_sid() -> str:
    return _sid_of_process(_kernel32.GetCurrentProcess())


def client_pid(handle: int) -> int:
    pid = wt.ULONG(0)
    if not _kernel32.GetNamedPipeClientProcessId(wt.HANDLE(handle), ctypes.byref(pid)):
        raise _fail("GetNamedPipeClientProcessId")
    return int(pid.value)


def sid_of_pid(pid: int) -> str:
    process = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        raise _fail("OpenProcess")
    try:
        return _sid_of_process(process)
    finally:
        _kernel32.CloseHandle(process)


class PipeConnection:
    """One accepted client. ``send`` is safe from any thread; ``recv`` belongs to the reader thread."""

    def __init__(self, handle: int, peer_pid: int) -> None:
        self.handle = handle
        self.peer_pid = peer_pid
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._closed = False

    def recv(self) -> bytes:
        """Some bytes, or b"" when the client went away."""
        if self._closed:
            return b""
        try:
            overlapped, _err = _winapi.ReadFile(self.handle, 65536, overlapped=True)
            _winapi.WaitForMultipleObjects([overlapped.event], False, INFINITE)
            _read, err = overlapped.GetOverlappedResult(True)
        except OSError:
            return b""
        if err not in (0, ERROR_MORE_DATA):
            return b""
        return bytes(overlapped.getbuffer())

    def send(self, data: bytes) -> None:
        with self._write_lock:
            if self._closed:
                raise BrokenPipeError("connection closed")
            view = memoryview(data)
            while len(view) > 0:
                # A client that went away fails the write at once (ERROR_NO_DATA): never wait on a write
                # that did not start, or the host thread would hang (Gate M: a connection dropped mid-change).
                overlapped, started = _winapi.WriteFile(self.handle, bytes(view[: 1 << 20]), overlapped=True)
                if started not in (0, ERROR_IO_PENDING):
                    with contextlib.suppress(OSError):
                        overlapped.cancel()
                    raise BrokenPipeError(f"write failed ({started})")
                written, err = overlapped.GetOverlappedResult(True)
                if err != 0:
                    raise BrokenPipeError(f"write failed ({err})")
                view = view[written:]

    def close(self) -> None:
        # The reader thread and the host thread can both close (a dropped client and a failed reply): exactly
        # one of them may disconnect and close the handle, or the second would close a reused handle number.
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        # Wait for a write in progress before the handle goes: a closed handle's number can be reused by the
        # next client's pipe instance, and a late write or disconnect must never reach that client.
        with self._write_lock:
            # _winapi has no DisconnectNamedPipe: calling it raised AttributeError, so the handle was never
            # closed and every connection leaked one (Gate O). kernel32's is used; its failure skips nothing.
            _kernel32.DisconnectNamedPipe(wt.HANDLE(self.handle))
            with contextlib.suppress(OSError):
                _winapi.CloseHandle(self.handle)


class PipeListener:
    """Accepts clients on a fresh per-user pipe name until ``close``."""

    def __init__(self, prefix: str, on_connection: Callable[[PipeConnection], None]) -> None:
        self.path = rf"\\.\pipe\{prefix}-{secrets.token_hex(8)}"
        self._on_connection = on_connection
        self._sid = current_user_sid()
        self._stopping = False
        self._first = True
        self._sddl = f"D:P(A;;GA;;;{self._sid})"
        self._thread: threading.Thread | None = None
        self.rejected = 0

    def start(self) -> None:
        handle = self._create_instance()  # Fail here, on the caller's thread, if the pipe cannot be made.
        self._thread = threading.Thread(
            target=self._accept_loop, args=(handle,), name="textocad-bridge-accept", daemon=True
        )
        self._thread.start()

    def _create_instance(self) -> int:
        descriptor = wt.LPVOID()
        if not _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            self._sddl, SDDL_REVISION_1, ctypes.byref(descriptor), None
        ):
            raise _fail("ConvertStringSecurityDescriptorToSecurityDescriptorW")
        try:
            attributes = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), descriptor, False)
            flags = (
                PIPE_ACCESS_DUPLEX
                | FILE_FLAG_OVERLAPPED
                | (FILE_FLAG_FIRST_PIPE_INSTANCE if self._first else 0)
            )
            handle = _kernel32.CreateNamedPipeW(
                self.path,
                flags,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                PIPE_UNLIMITED_INSTANCES,
                1 << 16,
                1 << 16,
                0,
                ctypes.byref(attributes),
            )
        finally:
            _kernel32.LocalFree(descriptor)
        if handle is None or handle == INVALID_HANDLE_VALUE:
            raise _fail("CreateNamedPipeW")
        self._first = False
        return int(handle)

    def _accept_loop(self, handle: int) -> None:
        while not self._stopping:
            try:
                overlapped = _winapi.ConnectNamedPipe(handle, overlapped=True)
                _winapi.WaitForMultipleObjects([overlapped.event], False, INFINITE)
                _, err = overlapped.GetOverlappedResult(True)
            except OSError as error:
                err = getattr(error, "winerror", -1)
            if self._stopping:
                _winapi.CloseHandle(handle)
                return
            next_handle = self._create_instance()
            if err not in (0, ERROR_PIPE_CONNECTED):
                _winapi.CloseHandle(handle)
                handle = next_handle
                continue
            try:
                pid = client_pid(handle)
                same_user = sid_of_pid(pid) == self._sid
            except OSError:
                pid, same_user = 0, False
            connection = PipeConnection(handle, pid)
            if not same_user:
                self.rejected += 1
                connection.close()
            else:
                self._on_connection(connection)
            handle = next_handle

    def close(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        # Wake the accept wait by connecting once; the loop sees _stopping and exits.
        try:
            wake = _winapi.CreateFile(
                self.path, _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, 0, 0, _winapi.OPEN_EXISTING, 0, 0
            )
            _winapi.CloseHandle(wake)
        except OSError:
            pass
        if self._thread is not None:
            self._thread.join(timeout=5)

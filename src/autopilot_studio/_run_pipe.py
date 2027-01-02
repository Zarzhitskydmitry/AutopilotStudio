"""Windows logon-local named pipe transport for the dispatcher."""

import ctypes as c
from ctypes import wintypes as w
from threading import Event
from time import monotonic, sleep

from ._kernel_win32 import _api, _kernel

_advapi = c.WinDLL("advapi32", use_last_error=True)
_invalid = c.c_void_p(-1).value
_ACCESS = 0x00100183  # SYNCHRONIZE, data read/write, and attribute read/write.


class _SidAndAttributes(c.Structure):
    _fields_ = [("sid", c.c_void_p), ("attributes", w.DWORD)]


class _TokenGroups(c.Structure):
    _fields_ = [("count", w.DWORD), ("group", _SidAndAttributes)]


class _Security(c.Structure):
    _fields_ = [("length", w.DWORD), ("descriptor", c.c_void_p), ("inherit", w.BOOL)]


_current = _api(_kernel, "GetCurrentProcess", w.HANDLE)
_open_process = _api(_kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
_open_token = _api(_advapi, "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, c.POINTER(w.HANDLE))
_token_info = _api(
    _advapi,
    "GetTokenInformation",
    w.BOOL,
    w.HANDLE,
    c.c_int,
    c.c_void_p,
    w.DWORD,
    c.POINTER(w.DWORD),
)
_sid_string = _api(_advapi, "ConvertSidToStringSidW", w.BOOL, c.c_void_p, c.POINTER(w.LPWSTR))
_security_string = _api(
    _advapi,
    "ConvertStringSecurityDescriptorToSecurityDescriptorW",
    w.BOOL,
    w.LPCWSTR,
    w.DWORD,
    c.POINTER(c.c_void_p),
    c.c_void_p,
)
_free = _api(_kernel, "LocalFree", c.c_void_p, c.c_void_p)
_close = _api(_kernel, "CloseHandle", w.BOOL, w.HANDLE)
_create_pipe = _api(
    _kernel,
    "CreateNamedPipeW",
    w.HANDLE,
    w.LPCWSTR,
    w.DWORD,
    w.DWORD,
    w.DWORD,
    w.DWORD,
    w.DWORD,
    w.DWORD,
    c.POINTER(_Security),
)
_accept = _api(_kernel, "ConnectNamedPipe", w.BOOL, w.HANDLE, c.c_void_p)
_disconnect = _api(_kernel, "DisconnectNamedPipe", w.BOOL, w.HANDLE)
_create_file = _api(
    _kernel,
    "CreateFileW",
    w.HANDLE,
    w.LPCWSTR,
    w.DWORD,
    w.DWORD,
    c.c_void_p,
    w.DWORD,
    w.DWORD,
    w.HANDLE,
)
_server_pid = _api(_kernel, "GetNamedPipeServerProcessId", w.BOOL, w.HANDLE, c.POINTER(w.ULONG))
_set_state = _api(
    _kernel, "SetNamedPipeHandleState", w.BOOL, w.HANDLE, c.POINTER(w.DWORD), c.c_void_p, c.c_void_p
)
_read_file = _api(
    _kernel, "ReadFile", w.BOOL, w.HANDLE, c.c_void_p, w.DWORD, c.POINTER(w.DWORD), c.c_void_p
)
_write_file = _api(
    _kernel, "WriteFile", w.BOOL, w.HANDLE, c.c_void_p, w.DWORD, c.POINTER(w.DWORD), c.c_void_p
)


def _logon_sid(process: int) -> str:
    token = w.HANDLE()
    if not _open_token(process, 8, c.byref(token)):
        raise c.WinError(c.get_last_error())
    try:
        needed = w.DWORD()
        _token_info(token, 28, None, 0, c.byref(needed))  # TokenLogonSid
        if not needed.value:
            raise c.WinError(c.get_last_error())
        data = c.create_string_buffer(needed.value)
        if not _token_info(token, 28, data, needed, c.byref(needed)):
            raise c.WinError(c.get_last_error())
        groups = c.cast(data, c.POINTER(_TokenGroups)).contents
        if groups.count != 1:
            raise OSError("A Windows logon SID is required")
        name = w.LPWSTR()
        if not _sid_string(groups.group.sid, c.byref(name)):
            raise c.WinError(c.get_last_error())
        try:
            assert name.value is not None
            return name.value
        finally:
            _free(c.cast(name, c.c_void_p))
    finally:
        _close(token)


def address(namespace: str = "runtime") -> tuple[str, str]:
    if (
        not namespace
        or len(namespace) > 48
        or not namespace.isascii()
        or not namespace.replace("-", "").isalnum()
    ):
        raise ValueError("Invalid dispatcher namespace")
    sid = _logon_sid(_current())
    return rf"\\.\pipe\AutoPilotStudio.{sid}.{namespace}", sid


class PipeLink:
    def __init__(self, handle: int, shutdown: Event | None = None) -> None:
        self._handle = handle
        self._shutdown = shutdown
        self.deadline: float | None = None

    def close(self) -> None:
        if self._handle:
            _close(self._handle)
            self._handle = 0

    def _check(self) -> None:
        if self._shutdown is not None and self._shutdown.is_set():
            raise OSError("Dispatcher is shutting down")
        if self.deadline is not None and monotonic() >= self.deadline:
            raise TimeoutError("Named pipe request did not complete")

    def read(self, size: int) -> bytes:
        if size <= 0:
            return b""
        buffer = c.create_string_buffer(min(size, 65536))
        count = w.DWORD()
        while True:
            self._check()
            if _read_file(self._handle, buffer, len(buffer), c.byref(count), None):
                return buffer.raw[: count.value]
            error = c.get_last_error()
            if error in (109, 233):  # Broken or disconnected pipe.
                return b""
            if error != 232:  # No byte is available yet in nonblocking mode.
                raise c.WinError(error)
            sleep(0.01)

    def write(self, data: bytes) -> int:
        # Bound writes so one idle peer cannot consume an unbounded kernel buffer.
        chunk = data[:65536]
        count = w.DWORD()
        while True:
            self._check()
            if _write_file(self._handle, chunk, len(chunk), c.byref(count), None):
                if count.value or not chunk:
                    return int(count.value)
            else:
                raise c.WinError(c.get_last_error())
            sleep(0.01)

    def flush(self) -> None:
        """Writes go directly to the Windows pipe buffer."""


def connect(pipe_address: tuple[str, str]) -> PipeLink:
    name, sid = pipe_address
    handle = _create_file(name, _ACCESS, 0, None, 3, 0x00110000, None)
    if handle == _invalid:
        raise c.WinError(c.get_last_error())
    try:
        pid = w.ULONG()
        if not _server_pid(handle, c.byref(pid)):
            raise c.WinError(c.get_last_error())
        server = _open_process(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not server:
            raise c.WinError(c.get_last_error())
        try:
            if _logon_sid(server) != sid:
                raise PermissionError("Dispatcher belongs to another Windows logon")
        finally:
            _close(server)
        mode = w.DWORD(1)
        if not _set_state(handle, c.byref(mode), None, None):
            raise c.WinError(c.get_last_error())
        return PipeLink(handle)
    except BaseException:
        _close(handle)
        raise


class Listener:
    def __init__(self, pipe_address: tuple[str, str], shutdown: Event) -> None:
        self._name, sid = pipe_address
        self._shutdown = shutdown
        self._descriptor = c.c_void_p()
        if not _security_string(f"D:P(A;;GA;;;{sid})", 1, c.byref(self._descriptor), None):
            raise c.WinError(c.get_last_error())
        self._handle = 0
        try:
            self._handle = self._new(first=True)
        except BaseException:
            self.close()
            raise

    def _new(self, *, first: bool = False) -> int:
        security = _Security(c.sizeof(_Security), self._descriptor, False)
        mode = 3 | (0x00080000 if first else 0)  # Duplex, atomic first instance.
        pipe = _create_pipe(self._name, mode, 9, 33, 65536, 65536, 0, c.byref(security))
        if pipe == _invalid:
            raise c.WinError(c.get_last_error())
        return int(pipe)

    def accept(self) -> PipeLink | None:
        if not _accept(self._handle, None):
            error = c.get_last_error()
            if error in (231, 536):  # No peer yet.
                return None
            if error == 232:  # A peer left before the listener accepted it.
                _disconnect(self._handle)
                return None
            if error != 535:
                raise c.WinError(error)
        previous = self._handle
        self._handle = self._new()
        return PipeLink(previous, self._shutdown)

    def close(self) -> None:
        if self._handle:
            _close(self._handle)
            self._handle = 0
        if self._descriptor:
            _free(self._descriptor)
            self._descriptor = c.c_void_p()

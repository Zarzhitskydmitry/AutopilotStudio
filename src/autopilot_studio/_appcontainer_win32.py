"""Windows launcher for a suspended LPAC worker with explicit standard handles."""

import ctypes as c
import msvcrt
import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as w
from pathlib import Path
from subprocess import list2cmdline
from tempfile import TemporaryDirectory
from types import TracebackType
from typing import BinaryIO, Self
from uuid import uuid4

from ._kernel_win32 import _api, _kernel
from ._run_job import ProcessJob

_advapi = c.WinDLL("advapi32", use_last_error=True)
_userenv = c.WinDLL("userenv", use_last_error=True)
_void = c.c_void_p
_size = c.c_size_t
_DWORD_PTR = c.POINTER(w.DWORD)
_HANDLE_PTR = c.POINTER(w.HANDLE)

_create_profile = _api(
    _userenv,
    "CreateAppContainerProfile",
    c.c_long,
    w.LPCWSTR,
    w.LPCWSTR,
    w.LPCWSTR,
    _void,
    w.DWORD,
    c.POINTER(_void),
)
_delete_profile = _api(_userenv, "DeleteAppContainerProfile", c.c_long, w.LPCWSTR)
_free_sid = _api(_advapi, "FreeSid", _void, _void)
_sid_string = _api(_advapi, "ConvertSidToStringSidW", w.BOOL, _void, c.POINTER(w.LPWSTR))
_descriptor = _api(
    _advapi,
    "ConvertStringSecurityDescriptorToSecurityDescriptorW",
    w.BOOL,
    w.LPCWSTR,
    w.DWORD,
    c.POINTER(_void),
    _DWORD_PTR,
)
_set_security = _api(_advapi, "SetFileSecurityW", w.BOOL, w.LPCWSTR, w.DWORD, _void)
_free_local = _api(_kernel, "LocalFree", _void, _void)
_current_process = _api(_kernel, "GetCurrentProcess", w.HANDLE)
_open_token = _api(_advapi, "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, _HANDLE_PTR)
_duplicate_token = _api(_advapi, "DuplicateToken", w.BOOL, w.HANDLE, c.c_int, _HANDLE_PTR)
_access_check = _api(
    _advapi,
    "AccessCheck",
    w.BOOL,
    _void,
    w.HANDLE,
    w.DWORD,
    _DWORD_PTR,
    _void,
    _DWORD_PTR,
    _DWORD_PTR,
    c.POINTER(w.BOOL),
)
_token_info = _api(
    _advapi, "GetTokenInformation", w.BOOL, w.HANDLE, c.c_int, _void, w.DWORD, _DWORD_PTR
)
_close = _api(_kernel, "CloseHandle", w.BOOL, w.HANDLE)
_initialize = _api(
    _kernel, "InitializeProcThreadAttributeList", w.BOOL, _void, w.DWORD, w.DWORD, c.POINTER(_size)
)
_update = _api(
    _kernel, "UpdateProcThreadAttribute", w.BOOL, _void, w.DWORD, _size, _void, _size, _void, _void
)
_delete_list = _api(_kernel, "DeleteProcThreadAttributeList", None, _void)
_current_job = _api(_kernel, "IsProcessInJob", w.BOOL, w.HANDLE, w.HANDLE, c.POINTER(w.BOOL))
_mitigation = _api(_kernel, "GetProcessMitigationPolicy", w.BOOL, w.HANDLE, c.c_int, _void, _size)
_resume = _api(_kernel, "ResumeThread", w.DWORD, w.HANDLE)
_wait = _api(_kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
_exit_code = _api(_kernel, "GetExitCodeProcess", w.BOOL, w.HANDLE, _DWORD_PTR)
_terminate = _api(_kernel, "TerminateProcess", w.BOOL, w.HANDLE, w.UINT)

_HANDLE_LIST = 0x20002
_MITIGATION_POLICY = 0x20007
_SECURITY_CAPABILITIES = 0x20009
_JOB_LIST = 0x2000D
_CHILD_PROCESS_POLICY = 0x2000E
_ALL_APPLICATION_PACKAGES_POLICY = 0x2000F
_WIN32K_DISABLE = 1 << 28
_CREATE_FLAGS = 0x4 | 0x8 | 0x400 | 0x80000  # suspended, detached, Unicode, extended


class _Startup(c.Structure):
    _fields_ = [
        ("cb", w.DWORD),
        ("reserved", w.LPWSTR),
        ("desktop", w.LPWSTR),
        ("title", w.LPWSTR),
        *(
            (name, w.DWORD)
            for name in ("x", "y", "width", "height", "columns", "rows", "fill", "flags")
        ),
        ("show", w.WORD),
        ("reserved_size", w.WORD),
        ("reserved_data", _void),
        ("stdin", w.HANDLE),
        ("stdout", w.HANDLE),
        ("stderr", w.HANDLE),
    ]


class _StartupEx(c.Structure):
    _fields_ = [("startup", _Startup), ("attributes", _void)]


class _ProcessInfo(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


class _Capabilities(c.Structure):
    _fields_ = [
        ("sid", _void),
        ("capabilities", _void),
        ("count", w.DWORD),
        ("reserved", w.DWORD),
    ]


_create_process = _api(
    _kernel,
    "CreateProcessW",
    w.BOOL,
    w.LPCWSTR,
    w.LPWSTR,
    _void,
    _void,
    w.BOOL,
    w.DWORD,
    _void,
    w.LPCWSTR,
    c.POINTER(_StartupEx),
    c.POINTER(_ProcessInfo),
)


def _require(success: bool | int) -> None:
    if not success:
        raise c.WinError(c.get_last_error())


def _hresult(result: int) -> None:
    if result < 0:
        raise OSError(f"AppContainer profile operation failed (0x{result & 0xFFFFFFFF:08X})")


@contextmanager
def _token(process: int, access: int = 0x8) -> Iterator[int]:
    token = w.HANDLE()
    _require(_open_token(process, access, c.byref(token)))
    assert token.value
    try:
        yield token.value
    finally:
        _close(token)


def _information(token: int, kind: int) -> c.Array[c.c_char]:
    needed = w.DWORD()
    _token_info(token, kind, None, 0, c.byref(needed))
    if not 4 <= needed.value <= 65536:
        raise OSError("Required token information is unavailable")
    buffer = c.create_string_buffer(needed.value)
    _require(_token_info(token, kind, buffer, needed.value, c.byref(needed)))
    return buffer


def _sid_text(sid: int | None) -> str:
    if not sid:
        raise OSError("Expected a valid security identifier")
    value = w.LPWSTR()
    _require(_sid_string(sid, c.byref(value)))
    try:
        assert value.value is not None
        return value.value
    finally:
        _free_local(c.cast(value, _void))


def _acl(path: Path, package: str, *, directory: bool = True) -> None:
    with _token(_current_process()) as token:
        identity = _information(token, 1)
        user = _sid_text(_void.from_buffer(identity).value)
    descriptor = _void()
    # Protect the new tree from the parent ACL. Only the exact package can read it.
    inherit = "OICI" if directory else ""
    acl = f"D:P(A;{inherit};FA;;;SY)(A;{inherit};FA;;;{user})(A;{inherit};0x1200a9;;;{package})"
    _require(_descriptor(acl, 1, c.byref(descriptor), None))
    try:
        _require(_set_security(str(path), 0x80000004, descriptor))
    finally:
        _free_local(descriptor)


def _verify_lpac_access(token: int, package: str) -> None:
    user = _sid_text(_void.from_buffer(_information(token, 1)).value)
    descriptor = _void()
    account_and_packages = f"O:SYG:SYD:(A;;0x3;;;{user})(A;;0x1;;;{package})(A;;0x2;;;S-1-15-2-1)"
    _require(_descriptor(account_and_packages, 1, c.byref(descriptor), None))
    with ExitStack() as cleanup:
        cleanup.callback(_free_local, descriptor)
        impersonation = w.HANDLE()
        _require(_duplicate_token(token, 2, c.byref(impersonation)))  # SecurityImpersonation
        cleanup.callback(_close, impersonation)
        mapping = (w.DWORD * 4)(1, 2, 0, 3)
        privileges = c.create_string_buffer(256)
        size = w.DWORD(c.sizeof(privileges))
        granted = w.DWORD()
        allowed = w.BOOL()
        _require(
            _access_check(
                descriptor,
                impersonation,
                0x02000000,
                mapping,
                privileges,
                c.byref(size),
                c.byref(granted),
                c.byref(allowed),
            )
        )
        if not allowed.value or granted.value & 3 != 1:
            raise OSError("The restricted token did not satisfy the LPAC access check")


def _verify(process: int, job: int, package: str) -> None:
    with _token(process, 0xA) as token:  # TOKEN_QUERY | TOKEN_DUPLICATE
        identity = _information(token, 31)  # TokenAppContainerSid
        integrity = _information(token, 25)  # TokenIntegrityLevel
        if (
            _sid_text(_void.from_buffer(identity).value) != package
            or w.DWORD.from_buffer(_information(token, 29)).value != 1
            or w.DWORD.from_buffer(_information(token, 30)).value != 0
            or _sid_text(_void.from_buffer(integrity).value) not in {"S-1-16-0", "S-1-16-4096"}
        ):
            raise OSError("The worker token did not satisfy the AppContainer policy")
        _verify_lpac_access(token, package)
    member = w.BOOL()
    _require(_current_job(process, job, c.byref(member)))
    for policy in (4, 13):  # Win32k system-call disable and child process restrictions
        flags = w.DWORD()
        _require(_mitigation(process, policy, c.byref(flags), c.sizeof(flags)))
        if not flags.value & 1:
            raise OSError("A required process mitigation was not applied")
    if not member.value:
        raise OSError("The restricted worker is outside its dedicated job")


class RestrictedProcess:
    def __init__(self, handle: int, pid: int, stdin: BinaryIO, stdout: BinaryIO) -> None:
        self._handle = handle
        self.pid = pid
        self.stdin = stdin
        self.stdout = stdout
        self.stderr: BinaryIO | None = None

    def close(self) -> None:
        _close(self._handle)

    def _exited(self, milliseconds: int) -> int | None:
        result = _wait(self._handle, milliseconds)
        if result == 258:
            return None
        if result != 0:
            raise c.WinError(c.get_last_error())
        code = w.DWORD()
        _require(_exit_code(self._handle, c.byref(code)))
        return code.value

    def poll(self) -> int | None:
        return self._exited(0)

    def wait(self, timeout: float | None = None) -> int:
        interval = 0xFFFFFFFF if timeout is None else min(0xFFFFFFFE, max(0, round(timeout * 1000)))
        code = self._exited(interval)
        if code is None:
            raise TimeoutError("Restricted worker did not exit")
        return code

    def kill(self) -> None:
        if self.poll() is None:
            _require(_terminate(self._handle, 1))


class Container:
    def __init__(self) -> None:
        self._resources = ExitStack()
        self._sid = _void()
        name = f"AutoPilotStudio.{uuid4().hex}"
        with ExitStack() as cleanup:
            _hresult(
                _create_profile(
                    name,
                    name,
                    "Private restricted AutoPilot Studio worker",
                    None,
                    0,
                    c.byref(self._sid),
                )
            )
            cleanup.callback(_delete_profile_on_close, name)
            cleanup.callback(_free_sid, self._sid)
            self.package = _sid_text(self._sid.value)
            self.root = Path(
                cleanup.enter_context(TemporaryDirectory(prefix="autopilot-lpac-"))
            ).resolve()
            _acl(self.root, self.package)
            self._resources = cleanup.pop_all()

    def close(self) -> None:
        self._resources.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.close()

    def launch(self, python: Path, args: list[str]) -> tuple[RestrictedProcess, ProcessJob]:
        windows = Path(os.environ["SystemRoot"])
        values = {
            key: os.environ[key]
            for key in ("APPDATA", "LOCALAPPDATA", "SystemDrive", "USERPROFILE")
            if key in os.environ
        }
        values.update(PATH=str(windows / "System32"), SystemRoot=str(windows), WINDIR=str(windows))
        environment = c.create_unicode_buffer(
            "\0".join(
                f"{key}={value}"
                for key, value in sorted(values.items(), key=lambda item: item[0].upper())
            )
            + "\0\0"
        )
        command = c.create_unicode_buffer(list2cmdline([str(python), *args]))
        with ExitStack() as child, ExitStack() as failure:
            input_read, stdin = _pipe(child, failure, child_reads=True)
            output_write, stdout = _pipe(child, failure, child_reads=False)
            null = child.enter_context(open(os.devnull, "wb", buffering=0))
            os.set_inheritable(null.fileno(), True)
            handles = (w.HANDLE * 3)(
                msvcrt.get_osfhandle(input_read),
                msvcrt.get_osfhandle(output_write),
                msvcrt.get_osfhandle(null.fileno()),
            )
            job = ProcessJob(None, single_process=True)
            failure.callback(job.close)
            jobs = (w.HANDLE * 1)(job.handle)
            capabilities = _Capabilities(self._sid, None, 0, 0)
            mitigations = c.c_uint64(_WIN32K_DISABLE)
            child_policy = w.DWORD(1)
            package_policy = w.DWORD(1)
            attributes = {
                _HANDLE_LIST: handles,
                _JOB_LIST: jobs,
                _SECURITY_CAPABILITIES: capabilities,
                _MITIGATION_POLICY: mitigations,
                _CHILD_PROCESS_POLICY: child_policy,
                _ALL_APPLICATION_PACKAGES_POLICY: package_policy,
            }
            size = _size()
            _initialize(None, len(attributes), 0, c.byref(size))
            if not size.value:
                raise c.WinError(c.get_last_error())
            buffer = c.create_string_buffer(size.value)
            _require(_initialize(buffer, len(attributes), 0, c.byref(size)))
            child.callback(_delete_list, buffer)
            for name, value in attributes.items():
                _require(_update(buffer, 0, name, c.byref(value), c.sizeof(value), None, None))
            startup = _StartupEx()
            startup.startup.cb = c.sizeof(startup)
            startup.startup.flags = 0x100
            startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = handles[:]
            startup.attributes = c.cast(buffer, _void)
            info = _ProcessInfo()
            _require(
                _create_process(
                    str(python),
                    command,
                    None,
                    None,
                    True,
                    _CREATE_FLAGS,
                    environment,
                    str(self.root),
                    c.byref(startup),
                    c.byref(info),
                )
            )
            child.callback(_close, info.thread)
            failure.callback(_discard_process, info.process)
            _verify(info.process, job.handle, self.package)
            if _resume(info.thread) == 0xFFFFFFFF:
                raise c.WinError(c.get_last_error())
            process = RestrictedProcess(info.process, info.pid, stdin, stdout)
            failure.pop_all()
            return process, job


def _delete_profile_on_close(name: str) -> None:
    _hresult(_delete_profile(name))


def _pipe(child: ExitStack, failure: ExitStack, *, child_reads: bool) -> tuple[int, BinaryIO]:
    read, write = os.pipe()
    inherited, parent = (read, write) if child_reads else (write, read)
    child.callback(os.close, inherited)
    try:
        stream = os.fdopen(parent, "wb" if child_reads else "rb", buffering=0)
    except BaseException:
        os.close(parent)
        raise
    failure.callback(stream.close)
    os.set_inheritable(inherited, True)
    return inherited, stream


def _discard_process(handle: int) -> None:
    try:
        _terminate(handle, 1)
        _wait(handle, 5000)
    finally:
        _close(handle)

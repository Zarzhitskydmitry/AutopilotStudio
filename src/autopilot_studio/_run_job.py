"""Windows ownership and cleanup for a single script process tree."""

import ctypes as c
from ctypes import wintypes as w
from time import monotonic, sleep
from typing import Protocol

from ._kernel_win32 import _api, _kernel

_create = _api(_kernel, "CreateJobObjectW", w.HANDLE, c.c_void_p, w.LPCWSTR)
_set = _api(_kernel, "SetInformationJobObject", w.BOOL, w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
_query = _api(
    _kernel, "QueryInformationJobObject", w.BOOL, w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.c_void_p
)
_assign = _api(_kernel, "AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
_open = _api(_kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
_terminate = _api(_kernel, "TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
_close = _api(_kernel, "CloseHandle", w.BOOL, w.HANDLE)


class _Waitable(Protocol):
    def wait(self, timeout: float | None = None) -> int: ...


class _BasicLimit(c.Structure):
    _fields_ = [
        ("process_time", c.c_int64),
        ("job_time", c.c_int64),
        ("flags", w.DWORD),
        ("min_working_set", c.c_size_t),
        ("max_working_set", c.c_size_t),
        ("active_limit", w.DWORD),
        ("affinity", c.c_size_t),
        ("priority", w.DWORD),
        ("scheduling", w.DWORD),
    ]


class _ExtendedLimit(c.Structure):
    _fields_ = [
        ("basic", _BasicLimit),
        ("io", c.c_uint64 * 6),
        ("process_memory", c.c_size_t),
        ("job_memory", c.c_size_t),
        ("peak_process_memory", c.c_size_t),
        ("peak_job_memory", c.c_size_t),
    ]


class _Accounting(c.Structure):
    _fields_ = [
        ("user_time", c.c_int64),
        ("kernel_time", c.c_int64),
        ("period_user", c.c_int64),
        ("period_kernel", c.c_int64),
        ("page_faults", w.DWORD),
        ("total", w.DWORD),
        ("active", w.DWORD),
        ("terminated", w.DWORD),
    ]


class ProcessJob:
    def __init__(self, pid: int | None, *, single_process: bool = False) -> None:
        self._handle = _create(None, None)
        if not self._handle:
            raise c.WinError(c.get_last_error())
        try:
            limits = _ExtendedLimit()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if single_process:
                limits.basic.flags |= 0x8  # JOB_OBJECT_LIMIT_ACTIVE_PROCESS
                limits.basic.active_limit = 1
            if not _set(self._handle, 9, c.byref(limits), c.sizeof(limits)):
                raise c.WinError(c.get_last_error())
            if pid is not None:
                process = _open(0x101, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
                if not process:
                    raise c.WinError(c.get_last_error())
                try:
                    if not _assign(self._handle, process):
                        raise c.WinError(c.get_last_error())
                finally:
                    _close(process)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._handle:
            _close(self._handle)
            self._handle = None

    @property
    def handle(self) -> int:
        if not self._handle:
            raise RuntimeError("The process job is closed")
        return int(self._handle)

    def active(self) -> int:
        info = _Accounting()
        if not _query(self._handle, 1, c.byref(info), c.sizeof(info), None):
            raise c.WinError(c.get_last_error())
        return int(info.active)

    def limit(self, cpu_percent: int, memory_bytes: int) -> None:
        if memory_bytes:
            limits = _ExtendedLimit()
            if not _query(self._handle, 9, c.byref(limits), c.sizeof(limits), None):
                raise c.WinError(c.get_last_error())
            limits.basic.flags |= 0x200  # JOB_OBJECT_LIMIT_JOB_MEMORY
            limits.job_memory = memory_bytes
            if not _set(self._handle, 9, c.byref(limits), c.sizeof(limits)):
                raise c.WinError(c.get_last_error())
        if cpu_percent:
            rate = (w.DWORD * 2)(0x1 | 0x4, cpu_percent * 100)
            if not _set(self._handle, 15, c.byref(rate), c.sizeof(rate)):
                raise c.WinError(c.get_last_error())

    def cleanup(self, process: _Waitable, timeout: float) -> None:
        deadline = monotonic() + timeout
        self.terminate()
        process.wait(timeout=max(0, deadline - monotonic()))
        self.wait_empty(deadline)

    def terminate(self) -> None:
        if self.active() and not _terminate(self._handle, 1):
            raise c.WinError(c.get_last_error())

    def wait_empty(self, deadline: float) -> None:
        while self.active():
            if monotonic() >= deadline:
                raise TimeoutError("Process tree cleanup was not confirmed")
            sleep(0.01)

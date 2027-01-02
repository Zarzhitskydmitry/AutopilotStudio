"""Local Windows hardware inventory and resource counters."""

import ctypes as c
import math
import os
import winreg
from collections import defaultdict
from contextlib import ExitStack
from ctypes import wintypes as w
from threading import Lock

from ._kernel_win32 import _api, _kernel
from .ipc import JsonObject, JsonValue
from .windows import WindowError

_system_times = _api(_kernel, "GetSystemTimes", w.BOOL, *([c.POINTER(w.FILETIME)] * 3))
_open_process = _api(_kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
_close = _api(_kernel, "CloseHandle", w.BOOL, w.HANDLE)
_process_times = _api(_kernel, "GetProcessTimes", w.BOOL, w.HANDLE, *([c.POINTER(w.FILETIME)] * 4))


class _Memory(c.Structure):
    _fields_ = [
        ("length", w.DWORD),
        ("load", w.DWORD),
        ("total", c.c_uint64),
        ("available", c.c_uint64),
        ("rest", c.c_uint64 * 5),
    ]


class _ProcessMemory(c.Structure):
    _fields_ = [
        ("length", w.DWORD),
        ("faults", w.DWORD),
        ("peak", c.c_size_t),
        ("working", c.c_size_t),
        ("rest", c.c_size_t * 6),
    ]


class _Adapter(c.Structure):
    _fields_ = [
        ("name", c.c_wchar * 128),
        ("ids", w.UINT * 4),
        ("vram", c.c_size_t),
        ("system", c.c_size_t),
        ("shared", c.c_size_t),
        ("luid", w.DWORD * 2),
        ("flags", w.UINT),
    ]


_memory = _api(_kernel, "GlobalMemoryStatusEx", w.BOOL, c.POINTER(_Memory))
_process_memory = _api(
    c.WinDLL("psapi"), "GetProcessMemoryInfo", w.BOOL, w.HANDLE, c.POINTER(_ProcessMemory), w.DWORD
)


def _ticks(value: w.FILETIME) -> int:
    return (value.dwHighDateTime << 32) | value.dwLowDateTime


def _cpu_name() -> str | None:
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
        ) as key:
            name, _ = winreg.QueryValueEx(key, "ProcessorNameString")
            return name.strip() if isinstance(name, str) else None
    except OSError:
        return None


def _hardware_adapter(desc: _Adapter) -> bool:
    # The primary Microsoft software adapter can omit DXGI_ADAPTER_FLAG_SOFTWARE.
    return (
        not desc.flags & 2
        and (desc.ids[0], desc.ids[1]) != (0x1414, 0x008C)
        and desc.name.casefold() != "microsoft basic render driver"
    )


def _adapters() -> list[JsonValue] | None:
    from ._dxgi_win32 import (
        _FACTORY1,
        _HRESULT,
        _PTR,
        _check,
        _create_factory,
        _enumerate,
        _method,
        _release,
    )

    adapters: list[JsonValue] = []
    try:
        with ExitStack() as cleanup:
            factory = _PTR()
            _check(_create_factory(_FACTORY1, c.byref(factory)), "GPU inventory")
            cleanup.callback(_release, factory)
            for adapter in _enumerate(factory, 12, "GPU inventory"):
                try:
                    desc = _Adapter()
                    _check(
                        _method(adapter, 10, _HRESULT, c.POINTER(_Adapter))(adapter, c.byref(desc)),
                        "GPU description",
                    )
                    if _hardware_adapter(desc):
                        adapters.append(
                            {"name": desc.name, "vram": desc.vram, "shared": desc.shared}
                        )
                finally:
                    _release(adapter)
    except OSError, WindowError:
        return None
    return adapters


def gpu_percent(rows: list[tuple[str, float]], pid: int | None = None) -> float | None:
    engines: dict[str, float] = defaultdict(float)
    for instance, value in rows:
        prefix, separator, engine = instance.partition("_luid_")
        if (
            separator
            and math.isfinite(value)
            and value >= 0
            and (pid is None or prefix == f"pid_{pid}")
        ):
            engines[engine.split("#", 1)[0]] += value
    return round(min(100.0, max(engines.values())), 1) if engines else None


class _CounterValue(c.Structure):
    _fields_ = [("status", w.DWORD), ("value", c.c_double)]


class _CounterRow(c.Structure):
    _fields_ = [("name", w.LPWSTR), ("counter", _CounterValue)]


class _GpuCounters:
    def __init__(self) -> None:
        pdh = c.WinDLL("pdh")
        open_query = _api(pdh, "PdhOpenQueryW", w.DWORD, w.LPCWSTR, c.c_size_t, c.POINTER(w.HANDLE))
        add = _api(
            pdh,
            "PdhAddEnglishCounterW",
            w.DWORD,
            w.HANDLE,
            w.LPCWSTR,
            c.c_size_t,
            c.POINTER(w.HANDLE),
        )
        self._close = _api(pdh, "PdhCloseQuery", w.DWORD, w.HANDLE)
        self._collect = _api(pdh, "PdhCollectQueryData", w.DWORD, w.HANDLE)
        self._array = _api(
            pdh,
            "PdhGetFormattedCounterArrayW",
            w.DWORD,
            w.HANDLE,
            w.DWORD,
            c.POINTER(w.DWORD),
            c.POINTER(w.DWORD),
            c.c_void_p,
        )
        self.query, self.counter = w.HANDLE(), w.HANDLE()
        if open_query(None, 0, c.byref(self.query)) or add(
            self.query, r"\GPU Engine(*)\Utilization Percentage", 0, c.byref(self.counter)
        ):
            self.close()

    def read(self) -> list[tuple[str, float]]:
        if not self.query or self._collect(self.query):
            return []
        length, count = w.DWORD(), w.DWORD()
        args = (self.counter, 0x200, c.byref(length), c.byref(count))
        if self._array(*args, None) != 0x800007D2 or not 0 < length.value <= 4 * 1024 * 1024:
            return []
        data = c.create_string_buffer(length.value)
        if self._array(*args, data) or count.value > len(data) // c.sizeof(_CounterRow):
            return []
        rows = (_CounterRow * count.value).from_buffer(data)
        return [
            (row.name, row.counter.value)
            for row in rows
            if row.name and row.counter.status in (0, 1)
        ]

    def close(self) -> None:
        if self.query:
            self._close(self.query)
            self.query = w.HANDLE()


class HardwareMonitor:
    def __init__(self) -> None:
        self._lock = Lock()
        self._previous: tuple[int, int] | None = None
        self._processes: dict[int, tuple[int, int, int]] = {}
        self._gpus = _adapters()
        self._name = _cpu_name()
        try:
            self._gpu = _GpuCounters() if self._gpus != [] else None
        except OSError:
            self._gpu = None

    def read(self, pids: dict[str, int]) -> JsonObject:
        with self._lock:
            idle, kernel, user = w.FILETIME(), w.FILETIME(), w.FILETIME()
            memory = _Memory(length=c.sizeof(_Memory))
            has_memory = bool(_memory(c.byref(memory)))
            cpu = None
            previous = self._previous
            if _system_times(c.byref(idle), c.byref(kernel), c.byref(user)):
                current = _ticks(kernel) + _ticks(user), _ticks(idle)
                self._previous = current
                if previous is not None and (elapsed := current[0] - previous[0]) > 0:
                    cpu = round(100 * max(0, min(1, 1 - (current[1] - previous[1]) / elapsed)), 1)
            gpu = self._gpu.read() if self._gpu is not None else []
            runs: JsonObject = {}
            recent = {}
            for instance, pid in pids.items():
                process = _open_process(0x1000, False, pid)
                if not process:
                    continue
                try:
                    created, ended, pk, pu = (w.FILETIME() for _ in range(4))
                    now = self._previous[0] if self._previous else 0
                    load = None
                    if _process_times(
                        process, c.byref(created), c.byref(ended), c.byref(pk), c.byref(pu)
                    ):
                        ticks = _ticks(pk) + _ticks(pu)
                        old = self._processes.get(pid)
                        born = _ticks(created)
                        recent[pid] = born, ticks, now
                        if old is not None and born == old[0] and now > old[2] and ticks >= old[1]:
                            load = round(100 * min(1, (ticks - old[1]) / (now - old[2])), 1)
                    ram = _ProcessMemory(length=c.sizeof(_ProcessMemory))
                    runs[instance] = {
                        "cpu": load,
                        "ram": ram.working
                        if _process_memory(process, c.byref(ram), ram.length)
                        else None,
                        "gpu": gpu_percent(gpu, pid),
                    }
                finally:
                    _close(process)
            self._processes = recent
            return {
                "cpu_name": self._name,
                "cores": os.process_cpu_count(),
                "cpu": cpu,
                "total": memory.total if has_memory else None,
                "available": memory.available if has_memory else None,
                "adapters": self._gpus,
                "gpu": gpu_percent(gpu),
                "runs": runs,
            }

    def close(self) -> None:
        with self._lock:
            if self._gpu is not None:
                self._gpu.close()

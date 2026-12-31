"""Windows implementation of window discovery and management via Win32."""

import ctypes as c
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes as w
from datetime import datetime, timedelta, timezone
from ntpath import basename
from typing import Any
from uuid import UUID

from .contracts import ErrorCode, Rect
from .windows import ProcessInfo, WindowCandidate, WindowError, WindowState, _Bounds

_user = c.WinDLL("user32", use_last_error=True)
_kernel = c.WinDLL("kernel32", use_last_error=True)
_ENUM_PROC = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
_INVALID_HANDLE = c.c_void_p(-1).value
_FILETIME_EPOCH = datetime(1601, 1, 1, tzinfo=timezone.utc)
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_WAIT_TIMEOUT = 258
_TH32CS_SNAPPROCESS = 0x00000002
_ERROR_NO_MORE_FILES = 18
_ERROR_ACCESS_DENIED = 5
_GA_ROOT = 2
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_ASYNCWINDOWPOS = 0x4000
_SW_SHOWMINNOACTIVE = 7
_SW_RESTORE = 9
_PER_MONITOR_AWARE_V2 = c.c_void_p(-4)


class _ProcessEntry(c.Structure):
    _fields_ = [
        ("dwSize", w.DWORD),
        ("cntUsage", w.DWORD),
        ("th32ProcessID", w.DWORD),
        ("th32DefaultHeapID", w.WPARAM),
        ("th32ModuleID", w.DWORD),
        ("cntThreads", w.DWORD),
        ("th32ParentProcessID", w.DWORD),
        ("pcPriClassBase", w.LONG),
        ("dwFlags", w.DWORD),
        ("szExeFile", w.WCHAR * w.MAX_PATH),
    ]


class _WindowInfo(c.Structure):
    _fields_ = [
        ("cbSize", w.DWORD),
        ("rcWindow", w.RECT),
        ("rcClient", w.RECT),
        ("dwStyle", w.DWORD),
        ("dwExStyle", w.DWORD),
        ("dwWindowStatus", w.DWORD),
        ("cxWindowBorders", w.UINT),
        ("cyWindowBorders", w.UINT),
        ("atomWindowType", w.ATOM),
        ("wCreatorVersion", w.WORD),
    ]


def _api(library: c.WinDLL, name: str, result: Any, *arguments: Any) -> Any:
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


_snapshot = _api(_kernel, "CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD)
_first = _api(_kernel, "Process32FirstW", w.BOOL, w.HANDLE, c.POINTER(_ProcessEntry))
_next = _api(_kernel, "Process32NextW", w.BOOL, w.HANDLE, c.POINTER(_ProcessEntry))
_open_process = _api(_kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
_close = _api(_kernel, "CloseHandle", w.BOOL, w.HANDLE)
_wait = _api(_kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
_process_times = _api(_kernel, "GetProcessTimes", w.BOOL, w.HANDLE, *([c.POINTER(w.FILETIME)] * 4))
_image_name = _api(
    _kernel, "QueryFullProcessImageNameW", w.BOOL, w.HANDLE, w.DWORD, w.LPWSTR, w.LPDWORD
)
_enum_windows = _api(_user, "EnumWindows", w.BOOL, _ENUM_PROC, w.LPARAM)
_owner = _api(_user, "GetWindowThreadProcessId", w.DWORD, w.HWND, w.LPDWORD)
_ancestor = _api(_user, "GetAncestor", w.HWND, w.HWND, w.UINT)
_visible = _api(_user, "IsWindowVisible", w.BOOL, w.HWND)
_title_size = _api(_user, "GetWindowTextLengthW", c.c_int, w.HWND)
_title = _api(_user, "GetWindowTextW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
_cursor = _api(_user, "GetPhysicalCursorPos", w.BOOL, c.POINTER(w.POINT))
_from_point = _api(_user, "WindowFromPhysicalPoint", w.HWND, w.POINT)
_set_prop = _api(_user, "SetPropW", w.BOOL, w.HWND, w.LPCWSTR, w.HANDLE)
_get_prop = _api(_user, "GetPropW", w.HANDLE, w.HWND, w.LPCWSTR)
_remove_prop = _api(_user, "RemovePropW", w.HANDLE, w.HWND, w.LPCWSTR)
_window_info = _api(_user, "GetWindowInfo", w.BOOL, w.HWND, c.POINTER(_WindowInfo))
_dpi = _api(_user, "GetDpiForWindow", w.UINT, w.HWND)
_minimized = _api(_user, "IsIconic", w.BOOL, w.HWND)
_maximized = _api(_user, "IsZoomed", w.BOOL, w.HWND)
_thread_dpi = _api(_user, "SetThreadDpiAwarenessContext", w.HANDLE, w.HANDLE)
_move_resize = _api(
    _user, "SetWindowPos", w.BOOL, w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int, w.UINT
)
_show = _api(_user, "ShowWindowAsync", w.BOOL, w.HWND, c.c_int)


class Win32Backend:
    def list_processes(self) -> tuple[ProcessInfo, ...]:
        handle = _snapshot(_TH32CS_SNAPPROCESS, 0)
        if handle == _INVALID_HANDLE:
            raise _failure("Enumerating processes")
        try:
            entry = _ProcessEntry(dwSize=c.sizeof(_ProcessEntry))
            found = _first(handle, c.byref(entry))
            result = []
            while found:
                if entry.th32ProcessID:
                    result.append(ProcessInfo(entry.th32ProcessID, entry.szExeFile))
                found = _next(handle, c.byref(entry))
            if c.get_last_error() != _ERROR_NO_MORE_FILES:
                raise _failure("Reading the process snapshot")
            return tuple(result)
        finally:
            _close(handle)

    def process(self, pid: int) -> ProcessInfo | None:
        handle = _open_process(_PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, pid)
        if not handle:
            return None
        try:
            created, exited, kernel, user = (w.FILETIME() for _ in range(4))
            if not _process_times(
                handle, c.byref(created), c.byref(exited), c.byref(kernel), c.byref(user)
            ):
                return None
            ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
            if not ticks:
                return None
            path = c.create_unicode_buffer(32768)
            capacity = w.DWORD(len(path))
            if (
                not _image_name(handle, 0, path, c.byref(capacity))
                or _wait(handle, 0) != _WAIT_TIMEOUT
            ):
                return None
            return ProcessInfo(
                pid, basename(path.value), _FILETIME_EPOCH + timedelta(microseconds=ticks // 10)
            )
        finally:
            _close(handle)

    def window_handles(self) -> tuple[int, ...]:
        handles: list[int] = []

        def append(hwnd: int, unused: int) -> bool:
            if _visible(hwnd):
                handles.append(hwnd)
            return True

        if not _enum_windows(_ENUM_PROC(append), 0):
            raise _failure("Enumerating windows")
        return tuple(handles)

    def candidate(self, handle: int, *, include_title: bool = True) -> WindowCandidate | None:
        if _ancestor(handle, _GA_ROOT) != handle:
            return None
        pid = w.DWORD()
        thread = _owner(handle, c.byref(pid))
        if not thread:
            return None
        process = self.process(pid.value)
        if process is None:
            return None
        title = ""
        if include_title:
            buffer = c.create_unicode_buffer(max(1, _title_size(handle) + 1))
            _title(handle, buffer, len(buffer))
            title = buffer.value
        latest_pid = w.DWORD()
        if _owner(handle, c.byref(latest_pid)) != thread or latest_pid.value != process.pid:
            return None
        return WindowCandidate(handle, int(thread), process, title)

    def cursor_window(self) -> int | None:
        point = w.POINT()
        if not _cursor(c.byref(point)):
            raise _failure("Reading the cursor position")
        hwnd = _from_point(point)
        root = _ancestor(hwnd, _GA_ROOT) if hwnd else None
        return int(root) if root else None

    def bind(self, handle: int, marker: UUID) -> None:
        if not _set_prop(handle, _property(marker), 1):
            raise _failure("Marking the selected window")

    def has_marker(self, handle: int, marker: UUID) -> bool:
        return bool(_get_prop(handle, _property(marker)) == 1)

    def unbind(self, handle: int, marker: UUID) -> None:
        _remove_prop(handle, _property(marker))

    def geometry(self, handle: int) -> tuple[_Bounds, _Bounds, int, WindowState]:
        info = _WindowInfo(cbSize=c.sizeof(_WindowInfo))
        with _physical_pixels():
            if not _window_info(handle, c.byref(info)):
                raise _failure("Reading window geometry")
            dpi = _dpi(handle)
        if not dpi:
            raise WindowError(ErrorCode.TARGET_UNAVAILABLE, "Window DPI is unavailable")
        if not _visible(handle):
            state = WindowState.HIDDEN
        elif _minimized(handle):
            state = WindowState.MINIMIZED
        elif _maximized(handle):
            state = WindowState.MAXIMIZED
        else:
            state = WindowState.NORMAL
        return _bounds(info.rcWindow), _bounds(info.rcClient), int(dpi), state

    def move_resize(self, handle: int, bounds: Rect) -> None:
        with _physical_pixels():
            if not _move_resize(
                handle,
                None,
                bounds.left,
                bounds.top,
                bounds.width,
                bounds.height,
                _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_ASYNCWINDOWPOS,
            ):
                raise _failure("Requesting new bounds")

    def show(self, handle: int, state: WindowState) -> None:
        command = _SW_SHOWMINNOACTIVE if state is WindowState.MINIMIZED else _SW_RESTORE
        if not _show(handle, command):
            raise _failure("Requesting a window state change")


def _property(marker: UUID) -> str:
    # HWND reuse cannot carry a marker attached to the destroyed window.
    return f"AutoPilotStudio.{marker.hex}"


def _bounds(rect: w.RECT) -> _Bounds:
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


@contextmanager
def _physical_pixels() -> Iterator[None]:
    previous = _thread_dpi(_PER_MONITOR_AWARE_V2)
    if not previous:
        raise _failure("Selecting the physical-pixel DPI context")
    try:
        yield
    finally:
        _thread_dpi(previous)


def _failure(operation: str) -> WindowError:
    error = c.get_last_error()
    code = (
        ErrorCode.ACCESS_DENIED if error == _ERROR_ACCESS_DENIED else ErrorCode.TARGET_UNAVAILABLE
    )
    return WindowError(code, f"{operation} failed (Win32 error {error})")

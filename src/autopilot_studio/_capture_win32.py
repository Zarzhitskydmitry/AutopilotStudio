"""Screen-composited GDI capture in physical pixels."""

import ctypes as c
import math
from collections.abc import Callable
from contextlib import ExitStack
from ctypes import wintypes as w

from ._win32 import _api, _failure, _kernel, _minimized, _physical_pixels, _user, _visible
from .capture import CaptureError
from .contracts import CoordinateOrigin, CoordinateSpace, ErrorCode, Rect

_SCREEN = CoordinateSpace(CoordinateOrigin.SCREEN)
_gdi = c.WinDLL("gdi32", use_last_error=True)
_dwm = c.WinDLL("dwmapi")
_MONITOR_PROC = c.WINFUNCTYPE(w.BOOL, w.HANDLE, w.HDC, c.POINTER(w.RECT), w.LPARAM)
_SRCCOPY_CAPTUREBLT = 0x00CC0020 | 0x40000000
_INVALID_OBJECT = c.c_void_p(-1).value


class _BitmapHeader(c.Structure):
    _fields_ = [
        ("size", w.DWORD),
        ("width", w.LONG),
        ("height", w.LONG),
        ("planes", w.WORD),
        ("depth", w.WORD),
        ("compression", w.DWORD),
        ("image_size", w.DWORD),
        ("x_pixels_per_meter", w.LONG),
        ("y_pixels_per_meter", w.LONG),
        ("colors_used", w.DWORD),
        ("important_colors", w.DWORD),
    ]


_metrics = _api(_user, "GetSystemMetrics", c.c_int, c.c_int)
_open_desktop = _api(_user, "OpenInputDesktop", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
_close_desktop = _api(_user, "CloseDesktop", w.BOOL, w.HANDLE)
_thread_desktop = _api(_user, "GetThreadDesktop", w.HANDLE, w.DWORD)
_thread_id = _api(_kernel, "GetCurrentThreadId", w.DWORD)
_desktop_info = _api(
    _user,
    "GetUserObjectInformationW",
    w.BOOL,
    w.HANDLE,
    c.c_int,
    c.c_void_p,
    w.DWORD,
    c.POINTER(w.DWORD),
)
_enum_monitors = _api(
    _user, "EnumDisplayMonitors", w.BOOL, w.HDC, c.c_void_p, _MONITOR_PROC, w.LPARAM
)
_dwm_attribute = _api(_dwm, "DwmGetWindowAttribute", w.LONG, w.HWND, w.DWORD, c.c_void_p, w.DWORD)
_affinity = _api(_user, "GetWindowDisplayAffinity", w.BOOL, w.HWND, c.POINTER(w.DWORD))
_style = _api(_user, "GetWindowLongW", w.LONG, w.HWND, c.c_int)
_top = _api(_user, "GetTopWindow", w.HWND, w.HWND)
_next = _api(_user, "GetWindow", w.HWND, w.HWND, w.UINT)
_get_dc = _api(_user, "GetDC", w.HDC, w.HWND)
_release_dc = _api(_user, "ReleaseDC", c.c_int, w.HWND, w.HDC)
_create_dc = _api(_gdi, "CreateCompatibleDC", w.HDC, w.HDC)
_delete_dc = _api(_gdi, "DeleteDC", w.BOOL, w.HDC)
_create_dib = _api(
    _gdi,
    "CreateDIBSection",
    w.HBITMAP,
    w.HDC,
    c.POINTER(_BitmapHeader),
    w.UINT,
    c.POINTER(c.c_void_p),
    w.HANDLE,
    w.DWORD,
)
_select = _api(_gdi, "SelectObject", w.HANDLE, w.HDC, w.HANDLE)
_delete = _api(_gdi, "DeleteObject", w.BOOL, w.HANDLE)
_bitblt = _api(
    _gdi,
    "BitBlt",
    w.BOOL,
    w.HDC,
    c.c_int,
    c.c_int,
    c.c_int,
    c.c_int,
    w.HDC,
    c.c_int,
    c.c_int,
    w.DWORD,
)
_flush = _api(_gdi, "GdiFlush", w.BOOL)


class DesktopGeometry:
    def desktop(self) -> Rect:
        with _physical_pixels():
            left, top, width, height = (_metrics(index) for index in (76, 77, 78, 79))
            return Rect(left, top, width, height, _SCREEN)

    def monitors(self) -> tuple[Rect, ...]:
        monitors: list[Rect] = []

        def append(monitor: int, dc: int, rect: c._Pointer[w.RECT], data: int) -> bool:
            monitors.append(_screen_rect(rect.contents))
            return True

        with _physical_pixels():
            if not _enum_monitors(None, None, _MONITOR_PROC(append), 0) or not monitors:
                raise _failure("Enumerating capture monitors")
        return tuple(sorted(monitors, key=lambda bounds: (bounds.left, bounds.top)))

    def window_bounds(self, handle: int) -> Rect:
        bounds = w.RECT()
        if _dwm_attribute(handle, 9, c.byref(bounds), c.sizeof(bounds)) != 0:
            raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Cannot read visible window bounds")
        return _screen_rect(bounds)

    def verify_window(self, handle: int, bounds: Rect) -> None:
        affinity = w.DWORD()
        if _affinity(handle, c.byref(affinity)) and affinity.value:
            raise CaptureError(ErrorCode.ACCESS_DENIED, "Window excludes screen capture")
        if _style(handle, -20) & 0x80000:  # WS_EX_LAYERED
            raise CaptureError(ErrorCode.UNSUPPORTED, "GDI cannot isolate a layered window")
        if _cloaked(handle) or not _covered(bounds, self.monitors()):
            raise CaptureError(
                ErrorCode.TARGET_UNAVAILABLE, "Window area is outside the visible desktop"
            )

        seen: set[int] = set()
        current = _top(None)
        while current and current not in seen:
            if current == handle:
                return
            seen.add(current)
            if _visible(current) and not _minimized(current) and not _cloaked(current):
                if _intersects(bounds, self.window_bounds(current)):
                    raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Window area is covered")
            current = _next(current, 2)  # GW_HWNDNEXT
        raise CaptureError(
            ErrorCode.TARGET_UNAVAILABLE, "Window is absent from the desktop z-order"
        )


class GDICapture(DesktopGeometry):
    name = "gdi"

    def close(self) -> None:
        """GDI releases per-frame resources as each call returns."""

    def grab(
        self, bounds: Rect, *, check: Callable[[], None] | None = None, deadline: float = math.inf
    ) -> bytes:
        width, height = bounds.width, bounds.height
        stride = width * 4
        header = _BitmapHeader(c.sizeof(_BitmapHeader), width, -height, 1, 32)
        pixels = c.c_void_p()
        with _physical_pixels(), ExitStack() as cleanup:
            _check_input_desktop()
            screen_dc = _get_dc(None)
            if not screen_dc:
                raise _failure("Acquiring the screen device context")
            cleanup.callback(_release_dc, None, screen_dc)
            memory_dc = _create_dc(screen_dc)
            if not memory_dc:
                raise _failure("Creating a capture device context")
            cleanup.callback(_delete_dc, memory_dc)
            bitmap = _create_dib(screen_dc, c.byref(header), 0, c.byref(pixels), None, 0)
            if not bitmap:
                raise _failure("Creating the capture bitmap")
            cleanup.callback(_delete, bitmap)
            previous = _select(memory_dc, bitmap)
            if previous in (None, 0, _INVALID_OBJECT):
                raise _failure("Selecting the capture bitmap")
            cleanup.callback(_select, memory_dc, previous)
            if not pixels.value:
                raise _failure("Reading the capture bitmap address")
            if (
                not _bitblt(
                    memory_dc,
                    0,
                    0,
                    width,
                    height,
                    screen_dc,
                    bounds.left,
                    bounds.top,
                    _SRCCOPY_CAPTUREBLT,
                )
                or not _flush()
            ):
                raise _failure("Copying screen pixels")
            _check_input_desktop()
            # BI_RGB leaves the high byte unused. Publish opaque BGRA.
            raw = (c.c_ubyte * (stride * height)).from_address(pixels.value)
            opaque_row = b"\xff" * width
            view = memoryview(raw).cast("B")
            for offset in range(0, len(view), stride):
                view[offset + 3 : offset + stride : 4] = opaque_row
            return bytes(view)


def _screen_rect(rect: w.RECT) -> Rect:
    return Rect(rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top, _SCREEN)


def _check_input_desktop() -> None:
    # DESKTOP_READOBJECTS only. Never switch desktops or request access to a secure desktop.
    active = _open_desktop(0, False, 0x0001)
    if not active:
        raise _failure("Opening the active capture desktop")
    try:
        if _desktop_name(active) != _desktop_name(_thread_desktop(_thread_id())):
            raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Capture desktop is not active")
    finally:
        _close_desktop(active)


def _desktop_name(handle: int) -> str:
    name = c.create_unicode_buffer(256)
    size = w.DWORD()
    if not _desktop_info(handle, 2, name, c.sizeof(name), c.byref(size)):  # UOI_NAME
        raise _failure("Reading the capture desktop name")
    return name.value


def _cloaked(handle: int) -> bool:
    value = w.DWORD()
    if _dwm_attribute(handle, 14, c.byref(value), c.sizeof(value)) != 0:  # DWMWA_CLOAKED
        raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Cannot verify window visibility")
    return bool(value.value)


def _intersects(first: Rect, second: Rect) -> bool:
    return max(first.left, second.left) < min(
        first.left + first.width, second.left + second.width
    ) and max(first.top, second.top) < min(first.top + first.height, second.top + second.height)


def _covered(bounds: Rect, monitors: tuple[Rect, ...]) -> bool:
    """Test each horizontal band of the rectangle against the union of monitors."""
    bottom = bounds.top + bounds.height
    right = bounds.left + bounds.width
    edges = {bounds.top, bottom}
    for monitor in monitors:
        edges.update(
            y for y in (monitor.top, monitor.top + monitor.height) if bounds.top < y < bottom
        )
    for y in sorted(edges)[:-1]:
        cursor = bounds.left
        for monitor in monitors:  # sorted by x
            if monitor.top <= y < monitor.top + monitor.height and monitor.left <= cursor:
                cursor = max(cursor, monitor.left + monitor.width)
        if cursor < right:
            return False
    return True

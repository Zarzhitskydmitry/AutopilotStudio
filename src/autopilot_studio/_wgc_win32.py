"""Windows Graphics Capture of a single window or display via WinRT and D3D11."""

import ctypes as c
import math
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as w
from time import monotonic, sleep

from ._capture_win32 import (
    DesktopGeometry,
    _affinity,
    _check_input_desktop,
    _cloaked,
    _screen_rect,
)
from ._dxgi_win32 import (
    _BGRA8,
    _HRESULT,
    _IDENTITY,
    _PTR,
    _TEXTURE2D,
    _check,
    _create_device,
    _d3d,
    _iid,
    _method,
    _monitor_from_rect,
    _query,
    _Readback,
    _release,
    _texture_box,
    _TextureDescription,
)
from ._win32 import _api, _minimized, _physical_pixels, _user, _visible
from .capture import CaptureError, _contains
from .contracts import ErrorCode, Rect

_COM = c.WinDLL("combase")
_get_window_rect = _api(_user, "GetWindowRect", w.BOOL, w.HWND, c.POINTER(w.RECT))
_OUT = c.POINTER(_PTR)
_CAPTURE = "Windows.Graphics.Capture."
_ITEM_INTEROP = _iid("3628e81b-3cac-4c60-b7f4-23ce0e0c3356")
_ITEM = _iid("79c3f95b-31f7-4ec2-a464-632ef5d30760")
_POOL_STATICS = _iid("589b103f-6bbc-5df5-a991-02e28b3b66d5")
_SESSION_STATICS = _iid("2224a540-5974-49aa-b232-0882536f4cb5")
_DXGI_DEVICE = _iid("54ec77fa-1377-44e6-8c32-88fd5f44c84c")
_SURFACE_ACCESS = _iid("a9b3d012-3df2-4ee3-b8d1-8695f457d3c1")
_MULTITHREAD = _iid("9b7e4e00-342c-4106-a19f-4f2704f689f0")
_CLOSABLE = _iid("30d5a829-7fa4-4026-83bb-d75bae4ea99e")
_CHANGED_MODE = 0x80010106
_CLASS_NOT_REGISTERED = 0x80040154

_initialize = _api(_COM, "RoInitialize", _HRESULT, c.c_uint32)
_uninitialize = _api(_COM, "RoUninitialize", None)
_create_string = _api(_COM, "WindowsCreateString", _HRESULT, w.LPCWSTR, c.c_uint32, _OUT)
_delete_string = _api(_COM, "WindowsDeleteString", _HRESULT, _PTR)
_get_factory = _api(_COM, "RoGetActivationFactory", _HRESULT, _PTR, _PTR, _OUT)
_wrap_device = _api(_d3d, "CreateDirect3D11DeviceFromDXGIDevice", _HRESULT, _PTR, _OUT)


class _Size(c.Structure):
    _fields_ = [("width", c.c_int32), ("height", c.c_int32)]


@contextmanager
def _apartment() -> Iterator[None]:
    result = _initialize(1)  # RO_INIT_MULTITHREADED
    if result & 0xFFFFFFFF == _CHANGED_MODE:
        # A caller that already initialized an STA can use the free-threaded pool.
        yield
    else:
        _check(result, "RoInitialize")
        try:
            yield
        finally:
            _uninitialize()


def _factory(name: str, iid: c.Array[c.c_ubyte], owned: ExitStack) -> c.c_void_p:
    class_name = _CAPTURE + name
    hstring, ptr = _PTR(), _PTR()
    _check(_create_string(class_name, len(class_name), c.byref(hstring)), "WindowsCreateString")
    try:
        result = _get_factory(hstring, iid, c.byref(ptr))
    finally:
        _delete_string(hstring)
    if result & 0xFFFFFFFF == _CLASS_NOT_REGISTERED:
        raise CaptureError(ErrorCode.UNSUPPORTED, f"{name} is unavailable on this Windows version")
    _check(result, f"Activating {name}")
    owned.callback(_release, ptr)
    return ptr


def _close(obj: c.c_void_p) -> None:
    closable = _query(obj, _CLOSABLE)
    try:
        _method(closable, 6, _HRESULT)(closable)  # IClosable::Close
    finally:
        _release(closable)


def _monitor_handle(monitor: Rect) -> int:
    box = w.RECT(
        monitor.left, monitor.top, monitor.left + monitor.width, monitor.top + monitor.height
    )
    with _physical_pixels():
        handle = _monitor_from_rect(c.byref(box), 0)
    if not handle:
        raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Selected monitor is no longer available")
    return int(handle)


def _full_window_bounds(handle: int) -> Rect:
    bounds = w.RECT()
    with _physical_pixels():
        if not _get_window_rect(handle, c.byref(bounds)):
            raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Cannot read full window bounds")
    return _screen_rect(bounds)


class WindowsGraphicsCapture(DesktopGeometry):
    name = "wgc"

    def close(self) -> None:
        """Each capture closes its session before returning."""

    def verify_window(self, handle: int, bounds: Rect) -> None:
        affinity = w.DWORD()
        if _affinity(handle, c.byref(affinity)) and affinity.value:
            raise CaptureError(ErrorCode.ACCESS_DENIED, "Window excludes screen capture")
        if not _visible(handle) or _minimized(handle) or _cloaked(handle):
            raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Window is closed or unavailable")
        if not _contains(self.window_bounds(handle), bounds):
            raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Capture area is outside the window")

    def grab(self, bounds: Rect, *, check: Callable[[], None], deadline: float) -> bytes:
        monitor = next((item for item in self.monitors() if _contains(item, bounds)), None)
        if monitor is None:
            raise CaptureError(ErrorCode.UNSUPPORTED, "WGC capture area must fit in one monitor")
        handle = _monitor_handle(monitor)

        def verify() -> None:
            if monitor not in self.monitors() or _monitor_handle(monitor) != handle:
                raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Monitor geometry changed")

        return _capture(handle, False, monitor, bounds, check, verify, deadline)

    def grab_window(
        self, handle: int, bounds: Rect, *, check: Callable[[], None], deadline: float
    ) -> bytes:
        window = self.window_bounds(handle)

        def verify() -> None:
            self.verify_window(handle, bounds)
            if self.window_bounds(handle) != window:
                raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Window geometry changed")

        return _capture(handle, True, window, bounds, check, verify, deadline)


def _capture(
    handle: int,
    window: bool,
    source: Rect,
    bounds: Rect,
    check: Callable[[], None],
    verify: Callable[[], None],
    deadline: float,
) -> bytes:
    until = deadline if math.isfinite(deadline) else monotonic() + 2

    def guard() -> None:
        check()
        if monotonic() >= until:
            raise CaptureError(ErrorCode.EXECUTION_TIMEOUT, "WGC frame deadline expired")

    guard()
    _check_input_desktop()
    verify()
    with _apartment(), ExitStack() as owned:
        statics = _factory("GraphicsCaptureSession", _SESSION_STATICS, owned)
        supported = c.c_ubyte()
        _check(
            _method(statics, 6, _HRESULT, c.POINTER(c.c_ubyte))(statics, c.byref(supported)),
            "GraphicsCaptureSession::IsSupported",
        )
        if not supported.value:
            raise CaptureError(ErrorCode.UNSUPPORTED, "Windows Graphics Capture is unavailable")

        interop = _factory("GraphicsCaptureItem", _ITEM_INTEROP, owned)
        item = _PTR()
        owned.callback(_release, item)
        operation = "CreateForWindow" if window else "CreateForMonitor"
        _check(
            _method(interop, 3 if window else 4, _HRESULT, w.HANDLE, _PTR, _OUT)(
                interop, handle, _ITEM, c.byref(item)
            ),
            operation,
        )
        size = _Size()
        _check(
            _method(item, 7, _HRESULT, c.POINTER(_Size))(item, c.byref(size)),
            "GraphicsCaptureItem::Size",
        )
        visible_source = source
        if (size.width, size.height) != (source.width, source.height):
            # Some WGC versions include the invisible resize border in the source.
            full = _full_window_bounds(handle) if window else source
            if (size.width, size.height) != (full.width, full.height) or not _contains(
                full, source
            ):
                raise CaptureError(
                    ErrorCode.TARGET_UNAVAILABLE, "WGC source geometry does not match"
                )
            source = full
            verify_visible = verify

            def verify() -> None:
                verify_visible()
                if _full_window_bounds(handle) != full:
                    raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Window geometry changed")

        guard()

        device, context, graphics = _PTR(), _PTR(), _PTR()
        owned.callback(_release, device)
        owned.callback(_release, context)
        _check(
            _create_device(
                None, 1, None, 0x20, None, 0, 7, c.byref(device), None, c.byref(context)
            ),
            "D3D11CreateDevice",
        )
        multithread = _query(device, _MULTITHREAD)
        owned.callback(_release, multithread)
        _method(multithread, 5, w.BOOL, w.BOOL)(multithread, True)
        dxgi = _query(device, _DXGI_DEVICE)
        owned.callback(_release, dxgi)
        owned.callback(_release, graphics)
        _check(_wrap_device(dxgi, c.byref(graphics)), "CreateDirect3D11DeviceFromDXGIDevice")
        readback = _Readback(device, context)
        owned.callback(readback.close)

        factory = _factory("Direct3D11CaptureFramePool", _POOL_STATICS, owned)
        pool, session = _PTR(), _PTR()
        owned.callback(_release, pool)
        _check(
            _method(factory, 6, _HRESULT, _PTR, c.c_int32, c.c_int32, _Size, _OUT)(
                factory, graphics, _BGRA8, 1, size, c.byref(pool)
            ),
            "Direct3D11CaptureFramePool::CreateFreeThreaded",
        )
        owned.callback(_close, pool)
        owned.callback(_release, session)
        _check(
            _method(pool, 10, _HRESULT, _PTR, _OUT)(pool, item, c.byref(session)),
            "Direct3D11CaptureFramePool::CreateCaptureSession",
        )
        owned.callback(_close, session)
        guard()
        _check(_method(session, 6, _HRESULT)(session), "GraphicsCaptureSession::StartCapture")
        next_frame = _method(pool, 7, _HRESULT, _OUT)
        while True:
            guard()
            verify()
            frame = _PTR()
            with ExitStack() as frame_handles:
                frame_handles.callback(_release, frame)
                _check(
                    next_frame(pool, c.byref(frame)), "Direct3D11CaptureFramePool::TryGetNextFrame"
                )
                if frame:
                    frame_handles.callback(_close, frame)
                    pixels = _copy_frame(
                        frame, source, visible_source, bounds, readback, guard, frame_handles
                    )
                    verify()
                    _check_input_desktop()
                    guard()
                    return pixels
            sleep(0.005)


def _copy_frame(
    frame: c.c_void_p,
    source: Rect,
    visible_source: Rect,
    bounds: Rect,
    readback: _Readback,
    guard: Callable[[], None],
    owned: ExitStack,
) -> bytes:
    size = _Size()
    _check(
        _method(frame, 8, _HRESULT, c.POINTER(_Size))(frame, c.byref(size)),
        "Direct3D11CaptureFrame::ContentSize",
    )
    frame_size = size.width, size.height
    if frame_size == (source.width, source.height):
        content = source
    elif frame_size == (visible_source.width, visible_source.height):
        content = visible_source
    else:
        raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "WGC frame geometry changed")
    surface, texture = _PTR(), _PTR()
    owned.callback(_release, surface)
    _check(
        _method(frame, 6, _HRESULT, _OUT)(frame, c.byref(surface)),
        "Direct3D11CaptureFrame::Surface",
    )
    access = _query(surface, _SURFACE_ACCESS)
    owned.callback(_release, access)
    owned.callback(_release, texture)
    _check(
        _method(access, 3, _HRESULT, _PTR, _OUT)(access, _TEXTURE2D, c.byref(texture)),
        "IDirect3DDxgiInterfaceAccess::GetInterface",
    )
    desc = _TextureDescription()
    _method(texture, 10, None, c.POINTER(_TextureDescription))(texture, c.byref(desc))
    if desc.format != _BGRA8 or (desc.width, desc.height) != (source.width, source.height):
        raise CaptureError(
            ErrorCode.TARGET_UNAVAILABLE, "Unexpected WGC texture geometry or format"
        )
    box = _texture_box(content, bounds, _IDENTITY)
    return readback.copy(texture, box, _IDENTITY, guard)

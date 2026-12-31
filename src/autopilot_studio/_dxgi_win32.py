"""DXGI Desktop Duplication with D3D11 readback of a single output region."""

import ctypes as c
import math
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from ctypes import wintypes as w
from functools import cache
from threading import Lock
from time import monotonic, sleep
from typing import Any
from uuid import UUID

from ._capture_win32 import DesktopGeometry, _check_input_desktop
from ._win32 import _api, _physical_pixels, _user
from .capture import CaptureError, _contains
from .contracts import ErrorCode, Rect

_dxgi = c.WinDLL("dxgi")
_d3d = c.WinDLL("d3d11")
_PTR = c.c_void_p
_HRESULT = c.c_int32
_UINT = c.c_uint32
_NOT_FOUND = 0x887A0002
_UNSUPPORTED = 0x887A0004
_DEVICE_REMOVED = 0x887A0005
_DEVICE_HUNG = 0x887A0006
_DEVICE_RESET = 0x887A0007
_STILL_DRAWING = 0x887A000A
_ACCESS_LOST = 0x887A0026
_WAIT_TIMEOUT = 0x887A0027
_ACCESS_DENIED = 0x887A002B
_E_ACCESSDENIED = 0x80070005
_E_NOINTERFACE = 0x80004002
_BGRA8 = 87  # DXGI_FORMAT_B8G8R8A8_UNORM
_IDENTITY, _ROTATE90, _ROTATE180, _ROTATE270 = 1, 2, 3, 4
_ROTATIONS = (_IDENTITY, _ROTATE90, _ROTATE180, _ROTATE270)


def _iid(value: str) -> c.Array[c.c_ubyte]:
    return (c.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le)


_FACTORY1 = _iid("770aae78-f26f-4dba-a829-253c83d1b387")
_OUTPUT1 = _iid("00cddea8-939b-4b83-a340-a685226666cc")
_TEXTURE2D = _iid("6f15aaf2-d208-4e89-9ab4-489535d34f9c")


class _OutputDescription(c.Structure):
    _fields_ = [
        ("device_name", w.WCHAR * 32),
        ("desktop_coordinates", w.RECT),
        ("attached", w.BOOL),
        ("rotation", _UINT),
        ("monitor", w.HANDLE),
    ]


class _PointerPosition(c.Structure):
    _fields_ = [("position", w.POINT), ("visible", w.BOOL)]


class _FrameInfo(c.Structure):
    _fields_ = [
        ("last_present", c.c_int64),
        ("last_mouse_update", c.c_int64),
        ("accumulated_frames", _UINT),
        ("rects_coalesced", w.BOOL),
        ("protected_masked", w.BOOL),
        ("pointer_position", _PointerPosition),
        ("metadata_bytes", _UINT),
        ("pointer_shape_bytes", _UINT),
    ]


class _TextureDescription(c.Structure):
    _fields_ = [
        ("width", _UINT),
        ("height", _UINT),
        ("mip_levels", _UINT),
        ("array_size", _UINT),
        ("format", _UINT),
        ("sample_count", _UINT),
        ("sample_quality", _UINT),
        ("usage", _UINT),
        ("bind_flags", _UINT),
        ("cpu_access", _UINT),
        ("misc_flags", _UINT),
    ]


class _Box(c.Structure):
    _fields_ = [(name, _UINT) for name in ("left", "top", "front", "right", "bottom", "back")]


class _Mapped(c.Structure):
    _fields_ = [("data", _PTR), ("row_pitch", _UINT), ("depth_pitch", _UINT)]


_create_factory = _api(_dxgi, "CreateDXGIFactory1", _HRESULT, _PTR, c.POINTER(_PTR))
_monitor_from_rect = _api(_user, "MonitorFromRect", w.HANDLE, c.POINTER(w.RECT), w.DWORD)
_create_device = _api(
    _d3d,
    "D3D11CreateDevice",
    _HRESULT,
    _PTR,
    _UINT,
    _PTR,
    _UINT,
    _PTR,
    _UINT,
    _UINT,
    c.POINTER(_PTR),
    _PTR,
    c.POINTER(_PTR),
)


@cache
def _signature(result: Any, arguments: tuple[Any, ...]) -> Any:
    return c.WINFUNCTYPE(result, _PTR, *arguments)


def _method(obj: c.c_void_p, slot: int, result: Any, *arguments: Any) -> Any:
    table = c.cast(obj, c.POINTER(c.POINTER(_PTR))).contents
    return _signature(result, arguments)(table[slot])


def _release(obj: c.c_void_p) -> None:
    if obj:
        _method(obj, 2, _UINT)(obj)  # IUnknown::Release


def _query(obj: c.c_void_p, iid: c.Array[c.c_ubyte]) -> c.c_void_p:
    result = _PTR()
    _check(
        _method(obj, 0, _HRESULT, _PTR, c.POINTER(_PTR))(obj, iid, c.byref(result)),
        "QueryInterface",
    )
    return result


def _check(hr: int, operation: str) -> None:
    code = hr & 0xFFFFFFFF
    if not code & 0x80000000:
        return
    if code in (_UNSUPPORTED, _E_NOINTERFACE):
        error = ErrorCode.UNSUPPORTED
    elif code in (_DEVICE_REMOVED, _DEVICE_HUNG, _DEVICE_RESET, _ACCESS_LOST):
        error = ErrorCode.DEVICE_LOST
    elif code in (_E_ACCESSDENIED, _ACCESS_DENIED):
        error = ErrorCode.ACCESS_DENIED
    elif code == _WAIT_TIMEOUT:
        error = ErrorCode.EXECUTION_TIMEOUT
    else:
        error = ErrorCode.TARGET_UNAVAILABLE
    raise CaptureError(error, f"{operation} failed (HRESULT 0x{code:08X})")


def _enumerate(obj: c.c_void_p, slot: int, operation: str) -> Iterator[c.c_void_p]:
    method = _method(obj, slot, _HRESULT, _UINT, c.POINTER(_PTR))
    for index in range(2**32):
        item = _PTR()
        hr = method(obj, index, c.byref(item))
        if hr & 0xFFFFFFFF == _NOT_FOUND:
            return
        _check(hr, operation)
        yield item


def _open_output(bounds: Rect) -> _Duplication:
    rect = w.RECT(bounds.left, bounds.top, bounds.left + bounds.width, bounds.top + bounds.height)
    with _physical_pixels(), ExitStack() as cleanup:
        monitor = _monitor_from_rect(c.byref(rect), 0)  # MONITOR_DEFAULTTONULL
        if not monitor:
            raise CaptureError(
                ErrorCode.TARGET_UNAVAILABLE, "Selected monitor is no longer available"
            )
        factory = _PTR()
        _check(_create_factory(_FACTORY1, c.byref(factory)), "CreateDXGIFactory1")
        cleanup.callback(_release, factory)
        for adapter in _enumerate(factory, 12, "IDXGIFactory1::EnumAdapters1"):
            with ExitStack() as adapter_handles:
                adapter_handles.callback(_release, adapter)
                for output in _enumerate(adapter, 7, "IDXGIAdapter::EnumOutputs"):
                    try:
                        desc = _OutputDescription()
                        _check(
                            _method(output, 7, _HRESULT, c.POINTER(_OutputDescription))(
                                output, c.byref(desc)
                            ),
                            "IDXGIOutput::GetDesc",
                        )
                        if desc.attached and desc.monitor == monitor:
                            return _Duplication(adapter, output, bounds, desc.rotation)
                    finally:
                        _release(output)
    raise CaptureError(ErrorCode.UNSUPPORTED, "No DXGI output matches the selected monitor")


class DXGICapture(DesktopGeometry):
    """Keep one open duplication and reuse the staging texture for repeated capture."""

    name = "dxgi"

    def __init__(self) -> None:
        self._lock = Lock()
        self._session: _Duplication | None = None

    def close(self) -> None:
        with self._lock:
            self._discard()

    def verify_window(self, handle: int, bounds: Rect) -> None:
        raise CaptureError(
            ErrorCode.UNSUPPORTED, "Desktop Duplication requires an explicit monitor or screen area"
        )

    def grab(
        self, bounds: Rect, *, check: Callable[[], None] | None = None, deadline: float = math.inf
    ) -> bytes:
        def verify() -> None:
            if check is not None:
                check()
            if monotonic() >= until:
                raise CaptureError(ErrorCode.EXECUTION_TIMEOUT, "DXGI frame deadline expired")

        until = deadline if math.isfinite(deadline) else monotonic() + 1
        with self._lock:
            verify()
            _check_input_desktop()
            monitor = next((item for item in self.monitors() if _contains(item, bounds)), None)
            if monitor is None:
                self._discard()
                raise CaptureError(ErrorCode.UNSUPPORTED, "DXGI capture must fit in one output")
            try:
                if self._session is None or self._session.bounds != monitor:
                    self._discard()
                    self._session = _open_output(monitor)
                pixels = self._session.grab(bounds, verify, until)
                verify()
                _check_input_desktop()
                return pixels
            except CaptureError as error:
                if error.code not in (
                    ErrorCode.EXECUTION_TIMEOUT,
                    ErrorCode.CANCELLED,
                    ErrorCode.ACCESS_DENIED,
                ):
                    self._discard()
                raise

    def _discard(self) -> None:
        if self._session is not None:
            session, self._session = self._session, None
            session.close()


class _Duplication:
    def __init__(
        self, adapter: c.c_void_p, output: c.c_void_p, bounds: Rect, rotation: int
    ) -> None:
        if rotation not in _ROTATIONS:
            raise CaptureError(ErrorCode.UNSUPPORTED, "Unknown DXGI output rotation")
        self.bounds = bounds
        self._rotation = rotation
        self._device, self._context, self._duplication = _PTR(), _PTR(), _PTR()
        with ExitStack() as owned:
            owned.callback(_release, self._device)
            owned.callback(_release, self._context)
            # D3D_DRIVER_TYPE_UNKNOWN lets the selected output's adapter own the device.
            _check(
                _create_device(
                    adapter,
                    0,
                    None,
                    0x20,
                    None,
                    0,
                    7,
                    c.byref(self._device),
                    None,
                    c.byref(self._context),
                ),
                "D3D11CreateDevice",
            )
            output1 = _query(output, _OUTPUT1)
            try:
                owned.callback(_release, self._duplication)
                _check(
                    _method(output1, 22, _HRESULT, _PTR, c.POINTER(_PTR))(
                        output1, self._device, c.byref(self._duplication)
                    ),
                    "IDXGIOutput1::DuplicateOutput",
                )
            finally:
                _release(output1)
            self._readback = _Readback(self._device, self._context)
            owned.callback(self._readback.close)
            self._owned = owned.pop_all()

    def close(self) -> None:
        self._owned.close()

    def grab(self, bounds: Rect, check: Callable[[], None], deadline: float) -> bytes:
        acquire = _method(
            self._duplication, 8, _HRESULT, _UINT, c.POINTER(_FrameInfo), c.POINTER(_PTR)
        )
        while True:
            check()
            info, resource = _FrameInfo(), _PTR()
            wait_ms = min(16, max(0, int((deadline - monotonic()) * 1000)))
            hr = acquire(self._duplication, wait_ms, c.byref(info), c.byref(resource))
            if hr & 0xFFFFFFFF == _WAIT_TIMEOUT:
                continue
            _check(hr, "IDXGIOutputDuplication::AcquireNextFrame")
            try:
                check()
                if info.protected_masked:
                    raise CaptureError(
                        ErrorCode.ACCESS_DENIED, "DXGI reports masked protected content"
                    )
                if info.last_present:  # Skip updates which only changed the hardware pointer.
                    return self._copy(resource, bounds, check)
            finally:
                _release(resource)
                _check(
                    _method(self._duplication, 14, _HRESULT)(self._duplication),
                    "IDXGIOutputDuplication::ReleaseFrame",
                )

    def _copy(self, resource: c.c_void_p, bounds: Rect, check: Callable[[], None]) -> bytes:
        texture = _query(resource, _TEXTURE2D)
        try:
            description = _TextureDescription()
            _method(texture, 10, None, c.POINTER(_TextureDescription))(
                texture, c.byref(description)
            )  # ID3D11Texture2D::GetDesc
            size = self.bounds.width, self.bounds.height
            if self._rotation in (_ROTATE90, _ROTATE270):
                size = size[::-1]
            if (description.width, description.height) != size or description.format != _BGRA8:
                raise CaptureError(ErrorCode.DEVICE_LOST, "DXGI output geometry or format changed")
            box = _texture_box(self.bounds, bounds, self._rotation)
            return self._readback.copy(texture, box, self._rotation, check)
        finally:
            _release(texture)


class _Readback:
    def __init__(self, device: c.c_void_p, context: c.c_void_p) -> None:
        self._device, self._context = device, context
        self._staging = _PTR()
        self._shape = (0, 0)

    def close(self) -> None:
        _release(self._staging)

    def copy(
        self, texture: c.c_void_p, box: _Box, rotation: int, check: Callable[[], None]
    ) -> bytes:
        width, height = box.right - box.left, box.bottom - box.top
        self._prepare_texture(width, height)
        _method(
            self._context, 46, None, _PTR, _UINT, _UINT, _UINT, _UINT, _PTR, _UINT, c.POINTER(_Box)
        )(
            self._context, self._staging, 0, 0, 0, 0, texture, 0, c.byref(box)
        )  # ID3D11DeviceContext::CopySubresourceRegion
        _method(self._context, 111, None)(self._context)  # ID3D11DeviceContext::Flush
        return self._read(width, height, rotation, check)

    def _prepare_texture(self, width: int, height: int) -> None:
        if self._shape == (width, height):
            return
        # D3D11_USAGE_STAGING, D3D11_CPU_ACCESS_READ.
        description = _TextureDescription(width, height, 1, 1, _BGRA8, 1, 0, 3, 0, 0x20000, 0)
        texture = _PTR()
        _check(
            _method(
                self._device, 5, _HRESULT, c.POINTER(_TextureDescription), _PTR, c.POINTER(_PTR)
            )(self._device, c.byref(description), None, c.byref(texture)),
            "ID3D11Device::CreateTexture2D",
        )
        _release(self._staging)
        self._staging = texture
        self._shape = width, height

    def _read(self, width: int, height: int, rotation: int, check: Callable[[], None]) -> bytes:
        map_texture = _method(
            self._context, 14, _HRESULT, _PTR, _UINT, _UINT, _UINT, c.POINTER(_Mapped)
        )
        mapped = _Mapped()
        while True:
            check()
            # D3D11_MAP_READ, D3D11_MAP_FLAG_DO_NOT_WAIT.
            hr = map_texture(self._context, self._staging, 0, 1, 0x100000, c.byref(mapped))
            if hr & 0xFFFFFFFF != _STILL_DRAWING:
                _check(hr, "ID3D11DeviceContext::Map")
                break
            sleep(0.001)
        try:
            if not mapped.data or mapped.row_pitch < width * 4:
                raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Invalid DXGI mapped pixels")
            return _read_pixels(mapped.data, mapped.row_pitch, width, height, rotation, check)
        finally:
            _method(self._context, 15, None, _PTR, _UINT)(self._context, self._staging, 0)


def _texture_box(monitor: Rect, bounds: Rect, rotation: int) -> _Box:
    x, y = bounds.left - monitor.left, bounds.top - monitor.top
    w, h = bounds.width, bounds.height
    if rotation == _ROTATE90:
        x, y, w, h = y, monitor.width - x - w, h, w
    elif rotation == _ROTATE180:
        x, y = monitor.width - x - w, monitor.height - y - h
    elif rotation == _ROTATE270:
        x, y, w, h = monitor.height - y - h, x, h, w
    return _Box(x, y, 0, x + w, y + h, 1)


def _read_pixels(
    address: int, pitch: int, width: int, height: int, rotation: int, check: Callable[[], None]
) -> bytes:
    if rotation == _IDENTITY:
        row_size = width * 4
        pixels = bytearray(row_size * height)
        for y in range(height):
            pixels[y * row_size : (y + 1) * row_size] = c.string_at(address + y * pitch, row_size)
    else:
        upright_width, upright_height = (
            (height, width) if rotation in (_ROTATE90, _ROTATE270) else (width, height)
        )
        raw = memoryview(
            (c.c_ubyte * (pitch * (height - 1) + width * 4)).from_address(address)
        ).cast("B")
        pixels = bytearray(upright_width * upright_height * 4)
        for y in range(upright_height):
            check()
            for x in range(upright_width):
                if rotation == _ROTATE90:
                    rx, ry = y, height - 1 - x
                elif rotation == _ROTATE180:
                    rx, ry = width - 1 - x, height - 1 - y
                else:
                    rx, ry = width - 1 - y, x
                offset, source = (y * upright_width + x) * 4, ry * pitch + rx * 4
                pixels[offset : offset + 4] = raw[source : source + 4]
    pixels[3::4] = b"\xff" * (width * height)
    return bytes(pixels)

"""Export through the built-in Windows GDI+ encoders."""

import ctypes as c
import os
from collections.abc import Callable
from contextlib import ExitStack
from ctypes import wintypes as w
from pathlib import Path
from tempfile import mkstemp

from ._win32 import _api
from .capture import CaptureError
from .contracts import ErrorCode, Frame

_gdiplus = c.WinDLL("gdiplus")
_FORMATS = {".bmp": "image/bmp", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
_PIXEL_FORMAT_32BPP_ARGB = 0x0026200A


class _StartupInput(c.Structure):
    _fields_ = [
        ("version", w.UINT),
        ("debug_callback", c.c_void_p),
        ("suppress_background_thread", w.BOOL),
        ("suppress_external_codecs", w.BOOL),
    ]


class _GUID(c.Structure):
    _fields_ = [("data1", w.DWORD), ("data2", w.WORD), ("data3", w.WORD), ("data4", c.c_byte * 8)]


class _Codec(c.Structure):
    _fields_ = [
        ("class_id", _GUID),
        ("format_id", _GUID),
        ("name", w.LPCWSTR),
        ("dll_name", w.LPCWSTR),
        ("description", w.LPCWSTR),
        ("extensions", w.LPCWSTR),
        ("mime", w.LPCWSTR),
        ("flags", w.DWORD),
        ("version", w.DWORD),
        ("signature_count", w.DWORD),
        ("signature_size", w.DWORD),
        ("signature_pattern", c.c_void_p),
        ("signature_mask", c.c_void_p),
    ]


_startup = _api(
    _gdiplus, "GdiplusStartup", c.c_int, c.POINTER(c.c_size_t), c.POINTER(_StartupInput), c.c_void_p
)
_shutdown = _api(_gdiplus, "GdiplusShutdown", None, c.c_size_t)
_codec_size = _api(
    _gdiplus, "GdipGetImageEncodersSize", c.c_int, c.POINTER(w.UINT), c.POINTER(w.UINT)
)
_codecs = _api(_gdiplus, "GdipGetImageEncoders", c.c_int, w.UINT, w.UINT, c.c_void_p)
_bitmap = _api(
    _gdiplus,
    "GdipCreateBitmapFromScan0",
    c.c_int,
    c.c_int,
    c.c_int,
    c.c_int,
    c.c_int,
    c.c_char_p,
    c.POINTER(c.c_void_p),
)
_save = _api(
    _gdiplus, "GdipSaveImageToFile", c.c_int, c.c_void_p, w.LPCWSTR, c.POINTER(_GUID), c.c_void_p
)
_dispose = _api(_gdiplus, "GdipDisposeImage", c.c_int, c.c_void_p)


def save_frame(
    frame: Frame, destination: Path, *, before_publish: Callable[[], None] | None = None
) -> None:
    mime = _FORMATS.get(destination.suffix.lower())
    if mime is None:
        raise CaptureError(ErrorCode.INVALID_REQUEST, "Expected BMP, PNG or JPEG output")
    try:
        with ExitStack() as cleanup:
            token = c.c_size_t()
            options = _StartupInput(1, None, False, True)
            _check(_startup(c.byref(token), c.byref(options), None), "Starting GDI+")
            cleanup.callback(_shutdown, token)
            encoder = _encoder(mime)
            image = c.c_void_p()
            desc = frame.descriptor
            _check(
                _bitmap(
                    desc.width,
                    desc.height,
                    desc.stride_bytes,
                    _PIXEL_FORMAT_32BPP_ARGB,
                    frame.pixels,
                    c.byref(image),
                ),
                "Creating the export image",
            )
            cleanup.callback(_dispose, image)
            if before_publish is not None:
                before_publish()
            fd, filename = mkstemp(prefix=".frame-", suffix=".tmp", dir=destination.parent)
            temporary = Path(filename)
            cleanup.callback(temporary.unlink, missing_ok=True)
            os.close(fd)
            _check(_save(image, str(temporary), c.byref(encoder), None), "Encoding the frame")
            if before_publish is not None:
                before_publish()
            # Windows rename is atomic within this directory and refuses an existing file.
            temporary.rename(destination)
    except OSError as error:
        code = (
            ErrorCode.ACCESS_DENIED
            if isinstance(error, PermissionError)
            else ErrorCode.TARGET_UNAVAILABLE
        )
        raise CaptureError(code, "Cannot write the requested frame export") from error


def _encoder(mime: str) -> _GUID:
    count, size = w.UINT(), w.UINT()
    _check(_codec_size(c.byref(count), c.byref(size)), "Querying GDI+ encoders")
    data = c.create_string_buffer(size.value)
    _check(_codecs(count, size, data), "Enumerating GDI+ encoders")
    for codec in (_Codec * count.value).from_buffer(data):
        if codec.mime == mime:
            return _GUID.from_buffer_copy(codec.class_id)
    raise CaptureError(ErrorCode.UNSUPPORTED, f"Windows encoder is unavailable for {mime}")


def _check(status: int, operation: str) -> None:
    if status:
        code = ErrorCode.ACCESS_DENIED if status == 12 else ErrorCode.TARGET_UNAVAILABLE
        raise CaptureError(code, f"{operation} failed (GDI+ status {status})")

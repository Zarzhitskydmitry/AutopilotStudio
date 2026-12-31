import os
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import ANY, DEFAULT, Mock, patch
from uuid import uuid4

from autopilot_studio.capture import CaptureError, CaptureService
from autopilot_studio.contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    InstanceId,
    Rect,
    Window,
)
from autopilot_studio.windows import WindowDetails, WindowError, WindowManager, WindowState

SCREEN = CoordinateSpace(CoordinateOrigin.SCREEN)
AREA = Rect(-100, 20, 2, 1, SCREEN)


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.owner = InstanceId(uuid4())
        self.other = InstanceId(uuid4())
        self.backend = Mock()
        self.backend.name = "gdi"
        self.backend.desktop.return_value = Rect(-100, 0, 100, 100, SCREEN)
        self.backend.monitors.return_value = (self.backend.desktop.return_value,)
        self.backend.grab.return_value = b"\x00\x40\x80\xff" * 2
        self.windows = Mock()
        self.capture = CaptureService(
            self.windows, self.backend, total_bytes=16, owner_bytes=16, max_fps=1000
        )
        self.addCleanup(self.capture.close)

    def grab(self, owner=None, **options):
        return self.capture.capture(owner or self.owner, area=AREA, **options)

    def assert_code(self, code, function, *args, **kwargs):
        with self.assertRaises(CaptureError) as failure:
            function(*args, **kwargs)
        self.assertEqual(failure.exception.code, code)

    def test_ref_reuses_pixels_and_rejects_other_owner(self):
        ref = self.grab()
        self.assertEqual(ref.bounds, AREA)
        self.assertEqual(self.capture.describe(self.owner, ref).size_bytes, 8)
        first = self.capture.pixels(self.owner, ref)
        second = self.capture.pixels(self.owner, ref)
        self.assertEqual(first, self.backend.grab.return_value)
        self.assertIsNot(first, second)
        self.backend.grab.assert_called_once_with(AREA, check=ANY, deadline=float("inf"))
        self.assert_code(ErrorCode.ACCESS_DENIED, self.capture.pixels, self.other, ref)

    def test_pin_reserves_memory_until_operation_finishes(self):
        first, second = self.grab(), self.grab()
        with self.capture.borrow(self.owner, first):
            with self.capture.borrow(self.owner, second):
                self.assert_code(ErrorCode.FRAME_MEMORY_LIMIT, self.grab, self.other)
                self.assertEqual(self.backend.grab.call_count, 2)
            self.grab(self.other)
            self.assert_code(ErrorCode.STALE_FRAME, self.capture.pixels, self.owner, second)
            self.assertEqual(len(self.capture.pixels(self.owner, first)), 8)

    def test_lru_access_and_change_detection(self):
        first, second = self.grab(), self.grab()
        self.assertFalse(self.capture.changed(self.owner, second, first))
        self.backend.grab.return_value = b"\xff\x40\x80\xff" * 2
        third = self.grab()
        self.assertTrue(self.capture.changed(self.owner, first, third))
        self.assert_code(ErrorCode.STALE_FRAME, self.capture.pixels, self.owner, second)

    def test_truncated_result_releases_reservation(self):
        self.backend.grab.return_value = b"incomplete"
        self.assert_code(ErrorCode.TARGET_UNAVAILABLE, self.grab)
        self.backend.grab.return_value = bytes(8)
        first, second = self.grab(), self.grab()
        self.assertEqual(self.capture.pixels(self.owner, first), bytes(8))
        self.assertEqual(self.capture.pixels(self.owner, second), bytes(8))

    def test_cancel_or_timeout_does_not_publish_a_frame(self):
        cancelled = Event()
        cancelled.set()
        self.assert_code(ErrorCode.CANCELLED, self.grab, cancel=cancelled)
        self.backend.grab.assert_not_called()
        cancelled.clear()

        def cancel_during_copy(bounds, **options):
            cancelled.set()
            return bytes(8)

        self.backend.grab.side_effect = cancel_during_copy
        self.assert_code(ErrorCode.CANCELLED, self.grab, cancel=cancelled)
        self.assertEqual(self.capture.cached_bytes, 0)

    def test_owner_limit_reclaims_only_that_owners_frames(self):
        with CaptureService(
            self.windows, self.backend, total_bytes=32, owner_bytes=8, max_fps=1000
        ) as service:
            first = service.capture(self.owner, area=AREA)
            other = service.capture(self.other, area=AREA)
            service.capture(self.owner, area=AREA)
            self.assertEqual(service.cached_bytes, 16)
            self.assert_code(ErrorCode.STALE_FRAME, service.pixels, self.owner, first)
            self.assertEqual(service.pixels(self.other, other), self.backend.grab.return_value)

    def test_ttl_reclaims_idle_memory_and_preserves_a_pin(self):
        with CaptureService(self.windows, self.backend, ttl=0.2) as service:
            first = service.capture(self.owner, area=AREA)
            with service.borrow(self.owner, first) as frame:
                second = service.capture(self.other, area=AREA)
                end = time.monotonic() + 2
                # Check that the reaper itself purges the idle entry, before a public read.
                with service._condition:
                    while time.monotonic() < end and second.frame_id in service._frames:
                        service._condition.wait(0.02)
                    self.assertNotIn(second.frame_id, service._frames)
                    self.assertIn(first.frame_id, service._frames)
                self.assertEqual(frame.pixels, self.backend.grab.return_value)
                self.assert_code(ErrorCode.STALE_FRAME, service.pixels, self.owner, first)
            self.assertEqual(service.cached_bytes, 0)

    def test_revoke_releases_after_pin_and_blocks_old_owner(self):
        first = self.grab()
        with self.capture.borrow(self.owner, first):
            self.capture.release(self.owner, first)
            self.assertEqual(self.capture.cached_bytes, 8)
            self.assert_code(ErrorCode.STALE_FRAME, self.capture.pixels, self.owner, first)
        second = self.grab()
        other = self.grab(self.other)
        self.capture.release_owner(self.owner)
        self.assert_code(ErrorCode.CANCELLED, self.capture.pixels, self.owner, second)
        self.assert_code(ErrorCode.CANCELLED, self.grab)
        self.assertEqual(self.capture.pixels(self.other, other), self.backend.grab.return_value)
        self.capture.close()
        self.assertEqual(self.capture.cached_bytes, 0)

    def test_rate_limit_cancel_and_timeout_at_a_busy_capture(self):
        entered, finish = Event(), Event()
        stamps = []

        def copy(bounds, **options):
            stamps.append(time.monotonic())
            entered.set()
            self.assertTrue(finish.wait(2))
            return bytes(8)

        self.backend.grab.side_effect = copy
        with CaptureService(self.windows, self.backend, max_fps=5) as service:
            with ThreadPoolExecutor() as clients:
                first = clients.submit(service.capture, self.owner, area=AREA)
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(service.cached_bytes, 8)
                    self.assert_code(
                        ErrorCode.EXECUTION_TIMEOUT,
                        service.capture,
                        self.other,
                        area=AREA,
                        timeout=0.02,
                    )
                finally:
                    finish.set()
                first.result(2)
            self.assert_code(
                ErrorCode.EXECUTION_TIMEOUT, service.capture, self.other, area=AREA, timeout=0.02
            )
            service.capture(self.other, area=AREA, timeout=1)
            self.assertGreaterEqual(stamps[1] - stamps[0], 0.19)

    def test_window_dpi_and_movement_are_checked_before_publishing(self):
        window_id = uuid4()
        from datetime import datetime, timezone

        window = Window(
            window_id,
            42,
            10,
            datetime.now(timezone.utc),
            Rect(0, 0, 2, 1, CoordinateSpace(CoordinateOrigin.CLIENT, window_id)),
            144,
        )
        details = WindowDetails(window, "fixture", AREA, WindowState.NORMAL, AREA)
        self.windows.inspect.return_value = details
        self.windows.convert_rect.return_value = AREA
        self.backend.window_bounds.return_value = AREA
        ref = self.capture.capture(self.owner, window=window)
        self.assertEqual((ref.bounds, ref.window_id, ref.dpi), (AREA, window_id, 144))
        self.assertEqual(self.backend.verify_window.call_count, 2)
        self.windows.inspect.side_effect = [
            details,
            replace(details, window=replace(window, dpi=96)),
        ]
        self.assert_code(
            ErrorCode.TARGET_UNAVAILABLE,
            self.capture.capture,
            self.owner,
            window=window,
            client_only=True,
        )
        self.assertEqual(self.capture.cached_bytes, 8)
        self.windows.inspect.side_effect = None
        self.windows.inspect.return_value = replace(details, state=WindowState.MINIMIZED)
        self.assert_code(
            ErrorCode.TARGET_UNAVAILABLE, self.capture.capture, self.owner, window=window
        )
        self.windows.inspect.side_effect = WindowError(
            ErrorCode.TARGET_UNAVAILABLE, "Window closed"
        )
        self.assert_code(
            ErrorCode.TARGET_UNAVAILABLE, self.capture.capture, self.owner, window=window
        )

    def test_source_geometry_and_validation(self):
        self.backend.desktop.return_value = AREA
        self.backend.monitors.return_value = (AREA,)
        self.assertEqual(self.capture.capture(self.owner).source, "gdi:desktop")
        self.assertEqual(self.capture.capture(self.owner, monitor=AREA).source, "gdi:monitor")
        outside = replace(AREA, left=-101)
        self.assert_code(
            ErrorCode.TARGET_UNAVAILABLE, self.capture.capture, self.owner, monitor=outside
        )
        self.assert_code(ErrorCode.INVALID_REQUEST, self.capture.capture, self.owner, area=outside)
        self.assert_code(
            ErrorCode.INVALID_REQUEST, self.capture.capture, self.owner, client_only=True
        )
        self.assert_code(
            ErrorCode.INVALID_REQUEST, self.capture.capture, self.owner, window=Mock(), monitor=AREA
        )
        self.backend.desktop.side_effect = [AREA, replace(AREA, width=3)]
        self.assert_code(ErrorCode.TARGET_UNAVAILABLE, self.capture.capture, self.owner)

    def test_export_requires_an_explicit_destination_grant(self):
        ref = self.grab()
        with TemporaryDirectory() as folder:
            path = Path(folder, "fixture.png")
            self.assert_code(ErrorCode.ACCESS_DENIED, self.capture.export, self.owner, ref, path)
            self.assert_code(
                ErrorCode.ACCESS_DENIED,
                self.capture.export,
                self.owner,
                ref,
                path,
                authorize=lambda target: target.suffix == ".bmp",
            )
            self.assertFalse(path.exists())

    def test_configuration_and_closed_service(self):
        for kwargs in ({"owner_bytes": 100, "total_bytes": 99}, {"ttl": 0}, {"max_fps": 0}):
            with self.assertRaises(ValueError):
                CaptureService(self.windows, self.backend, **kwargs)
        with self.assertRaises(ValueError):
            self.grab(timeout=0)
        with patch("autopilot_studio.capture.sys.platform", "linux"):
            self.assert_code(ErrorCode.UNSUPPORTED, CaptureService, self.windows)
        self.capture.close()
        self.assert_code(ErrorCode.CANCELLED, self.grab)


@unittest.skipUnless(sys.platform == "win32", "requires Windows encoders")
class WindowsExportTests(unittest.TestCase):
    def test_real_bmp_png_and_jpeg_encoders(self):
        import ctypes as c
        from ctypes import wintypes as w

        from autopilot_studio import _image_win32 as encoder
        from autopilot_studio._win32 import _api

        load = _api(
            encoder._gdiplus, "GdipCreateBitmapFromFile", c.c_int, w.LPCWSTR, c.POINTER(c.c_void_p)
        )
        get_pixel = _api(
            encoder._gdiplus,
            "GdipBitmapGetPixel",
            c.c_int,
            c.c_void_p,
            c.c_int,
            c.c_int,
            c.POINTER(w.DWORD),
        )
        owner = InstanceId(uuid4())
        bounds = Rect(0, 0, 16, 16, SCREEN)
        backend = Mock()
        backend.name = "gdi"
        backend.desktop.return_value = bounds
        backend.grab.return_value = b"\x20\x80\xe0\xff" * 256
        token = c.c_size_t()
        options = encoder._StartupInput(1, None, False, True)
        self.assertEqual(encoder._startup(c.byref(token), c.byref(options), None), 0)
        self.addCleanup(encoder._shutdown, token)
        with CaptureService(Mock(), backend) as service, TemporaryDirectory() as folder:
            ref = service.capture(owner)
            for suffix, magic in ((".bmp", b"BM"), (".png", b"\x89PNG"), (".jpeg", b"\xff\xd8")):
                path = Path(folder, "fixture" + suffix)
                service.export(owner, ref, path, authorize=lambda target: target == path.resolve())
                original = path.read_bytes()
                self.assertTrue(original.startswith(magic))
                image = c.c_void_p()
                self.assertEqual(load(str(path), c.byref(image)), 0)
                try:
                    pixel = w.DWORD()
                    self.assertEqual(get_pixel(image, 8, 8, c.byref(pixel)), 0)
                    for shift, expected in ((16, 224), (8, 128), (0, 32)):
                        self.assertLessEqual(abs(((pixel.value >> shift) & 255) - expected), 3)
                finally:
                    encoder._dispose(image)
                with self.assertRaises(CaptureError):
                    service.export(owner, ref, path, authorize=lambda target: True)
                self.assertEqual(path.read_bytes(), original)
            with self.assertRaises(CaptureError):
                service.export(
                    owner, ref, Path(folder, "fixture.gif"), authorize=lambda target: True
                )
            failed = Path(folder, "failed.png")
            with patch.object(encoder, "_save", return_value=12):
                with self.assertRaises(CaptureError) as rejected:
                    service.export(owner, ref, failed, authorize=lambda target: True)
                self.assertEqual(rejected.exception.code, ErrorCode.ACCESS_DENIED)
                self.assertFalse(failed.exists())
            with self.assertRaises(CaptureError) as missing:
                encoder._encoder("image/unsupported")
            self.assertEqual(missing.exception.code, ErrorCode.UNSUPPORTED)
            self.assertFalse(list(Path(folder).glob(".frame-*")))


@unittest.skipUnless(sys.platform == "win32", "requires Win32 bindings")
class WindowsGDITests(unittest.TestCase):
    def setUp(self):
        import ctypes as c

        from autopilot_studio import _capture_win32 as gdi

        self.gdi = gdi
        self.capture = gdi.GDICapture()
        self.check_desktop = gdi._check_input_desktop
        self.native = self.enterContext(
            patch.multiple(
                gdi,
                _physical_pixels=Mock(side_effect=nullcontext),
                _check_input_desktop=DEFAULT,
                _get_dc=DEFAULT,
                _create_dc=DEFAULT,
                _create_dib=DEFAULT,
                _select=DEFAULT,
                _bitblt=DEFAULT,
                _flush=DEFAULT,
                _release_dc=DEFAULT,
                _delete_dc=DEFAULT,
                _delete=DEFAULT,
            )
        )
        self.native["_get_dc"].return_value = 10
        self.native["_create_dc"].return_value = 11
        self.native["_select"].return_value = 12
        self.buffer = (c.c_ubyte * 8)(1, 2, 3, 0, 4, 5, 6, 0)

        def create(dc, header, usage, address, mapping, offset):
            self.assertEqual(
                (header._obj.width, header._obj.height, header._obj.depth), (2, -1, 32)
            )
            address._obj.value = c.addressof(self.buffer)
            return 13

        self.native["_create_dib"].side_effect = create

    def test_native_copy_is_top_down_and_releases_resources(self):
        self.assertEqual(self.capture.grab(AREA), b"\x01\x02\x03\xff\x04\x05\x06\xff")
        self.native["_bitblt"].assert_called_once_with(
            11, 0, 0, 2, 1, 10, -100, 20, self.gdi._SRCCOPY_CAPTUREBLT
        )
        self.native["_select"].assert_called_with(11, 12)
        self.native["_delete"].assert_called_once_with(13)
        self.native["_delete_dc"].assert_called_once_with(11)
        self.native["_release_dc"].assert_called_once_with(None, 10)

    def test_gdi_failures_unwind_every_acquired_handle(self):
        stages = (
            ("_get_dc", None, ()),
            ("_create_dc", None, ("_release_dc",)),
            ("_create_dib", lambda *_: 0, ("_release_dc", "_delete_dc")),
            ("_select", -1, ("_release_dc", "_delete_dc", "_delete")),
            ("_bitblt", False, ("_release_dc", "_delete_dc", "_delete")),
            ("_flush", False, ("_release_dc", "_delete_dc", "_delete")),
        )
        for stage, value, acquired in stages:
            with self.subTest(stage=stage):
                mock = self.native[stage]
                previous = mock.side_effect, mock.return_value
                mock.side_effect = value if callable(value) else None
                if not callable(value):
                    mock.return_value = value if stage != "_select" else self.gdi._INVALID_OBJECT
                try:
                    with self.assertRaises(WindowError):
                        self.capture.grab(AREA)
                    for closer in ("_release_dc", "_delete_dc", "_delete"):
                        self.assertEqual(self.native[closer].called, closer in acquired)
                        self.native[closer].reset_mock()
                finally:
                    mock.side_effect, mock.return_value = previous
        self.native["_create_dib"].side_effect = lambda *_: 13
        with self.assertRaises(WindowError):
            self.capture.grab(AREA)

    def test_z_order_rejects_occlusion_cloak_protection_and_offscreen_bounds(self):
        gdi = self.gdi
        target, above = 43, 41

        def attribute(handle, attr, pointer, size):
            if attr == 9:
                pointer._obj.left, pointer._obj.top = -100, 0
                pointer._obj.right, pointer._obj.bottom = -89, 40
            return 0

        with (
            patch.object(gdi, "_dwm_attribute", side_effect=attribute) as attributes,
            patch.object(gdi, "_affinity", return_value=False) as affinity,
            patch.object(gdi, "_style", return_value=0) as style,
            patch.object(gdi, "_top", return_value=above),
            patch.object(gdi, "_next", return_value=target) as next_window,
            patch.object(gdi, "_visible", return_value=True) as visible,
            patch.object(gdi, "_minimized", return_value=False),
            patch.object(
                self.capture,
                "monitors",
                return_value=(
                    Rect(-100, 0, 1, 40, SCREEN),
                    Rect(-99, 0, 32, 40, SCREEN),
                ),
            ),
        ):
            with self.assertRaisesRegex(CaptureError, "covered"):
                self.capture.verify_window(target, AREA)
            visible.return_value = False
            self.capture.verify_window(target, AREA)
            next_window.return_value = above
            with self.assertRaisesRegex(CaptureError, "z-order"):
                self.capture.verify_window(target, AREA)
            with self.assertRaisesRegex(CaptureError, "outside"):
                self.capture.verify_window(target, replace(AREA, top=39, height=2))
            style.return_value = 0x80000
            with self.assertRaisesRegex(CaptureError, "layered"):
                self.capture.verify_window(target, AREA)
            style.return_value = 0
            attributes.side_effect = None
            attributes.return_value = -1
            with self.assertRaisesRegex(CaptureError, "visibility"):
                self.capture.verify_window(target, AREA)
            with self.assertRaisesRegex(CaptureError, "bounds"):
                self.capture.window_bounds(target)
            affinity.side_effect = lambda handle, pointer: (
                setattr(pointer._obj, "value", 17) or True
            )
            with self.assertRaisesRegex(CaptureError, "excludes"):
                self.capture.verify_window(target, AREA)

    def test_monitor_enumeration_and_desktop_guard(self):
        import ctypes as c
        from ctypes import wintypes as w

        gdi = self.gdi

        def enumerate_monitors(dc, clipping, callback, context):
            return callback(1, None, c.pointer(w.RECT(-100, 0, 0, 100)), 0)

        with (
            patch.object(gdi, "_metrics", side_effect=(-100, 0, 200, 100)),
            patch.object(gdi, "_enum_monitors", side_effect=enumerate_monitors) as enumerate_mock,
        ):
            self.assertEqual(self.capture.desktop(), Rect(-100, 0, 200, 100, SCREEN))
            self.assertEqual(self.capture.monitors(), (Rect(-100, 0, 100, 100, SCREEN),))
            enumerate_mock.side_effect = None
            enumerate_mock.return_value = False
            with self.assertRaises(WindowError):
                self.capture.monitors()

        def desktop_name(handle, index, buffer, length, needed):
            buffer.value = "Default" if handle in (1, 2) else "Other"
            return True

        with (
            patch.object(gdi, "_open_desktop", return_value=1) as opened,
            patch.object(gdi, "_close_desktop") as closed,
            patch.object(gdi, "_thread_desktop", return_value=2) as current,
            patch.object(gdi, "_desktop_info", side_effect=desktop_name) as info,
        ):
            self.check_desktop()
            closed.assert_called_once_with(1)
            current.return_value = 3
            with self.assertRaisesRegex(CaptureError, "not active"):
                self.check_desktop()
            info.side_effect = None
            info.return_value = False
            with self.assertRaises(WindowError):
                self.check_desktop()
            opened.return_value = None
            with self.assertRaises(WindowError):
                self.check_desktop()
            self.assertEqual(closed.call_count, 3)


@unittest.skipUnless(
    sys.platform == "win32" and os.getenv("CAP01_LIVE") == "1",
    "requires an interactive desktop and explicit CAP01_LIVE=1",
)
class WindowsCaptureTests(unittest.TestCase):
    def test_native_capture_of_colored_fixture_and_refusal_on_occlusion(self):
        import ctypes as c
        import tkinter as tk

        from autopilot_studio._win32 import _thread_dpi

        root = tk.Tk()
        self.addCleanup(root.destroy)
        title = f"AutoPilot CAP-01 fixture {uuid4()}"
        root.title(title)
        root.geometry("360x220+170+140")
        root.attributes("-topmost", True)
        canvas = tk.Canvas(root, background="#204080", highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        canvas.create_rectangle(25, 30, 165, 190, fill="#e06020", outline="")
        canvas.create_rectangle(200, 30, 320, 190, fill="#40c080", outline="")
        root.update()
        dwm = c.WinDLL("dwmapi")
        dwm.DwmFlush()

        def pixel(service, owner, ref, x, y):
            stride = service.describe(owner, ref).stride_bytes
            offset = y * stride + x * 4
            return service.pixels(owner, ref)[offset : offset + 4]

        with WindowManager() as windows, CaptureService(windows) as service:
            candidate = windows.find_windows(title=title, pid=os.getpid())[0]
            window = windows.select(candidate)
            owner = InstanceId(uuid4())
            client = windows.inspect(window).client_screen_bounds
            self.assertIsNotNone(client)
            until = time.monotonic() + 3
            while True:
                first = service.capture(owner, window=window, client_only=True)
                color = pixel(service, owner, first, 80, 80)
                if color == b"\x20\x60\xe0\xff" or time.monotonic() >= until:
                    break
                service.release(owner, first)
                root.update()
                dwm.DwmFlush()
            self.assertEqual(first.bounds, client)
            self.assertEqual(first.dpi, window.dpi)
            self.assertGreaterEqual(first.dpi, 96)
            self.assertEqual(pixel(service, owner, first, 80, 80), b"\x20\x60\xe0\xff")
            self.assertEqual(pixel(service, owner, first, 240, 80), b"\x80\xc0\x40\xff")
            outer = service.capture(owner, window=window)
            self.assertEqual(
                pixel(
                    service,
                    owner,
                    outer,
                    client.left - outer.bounds.left + 80,
                    client.top - outer.bounds.top + 80,
                ),
                b"\x20\x60\xe0\xff",
            )
            relative = Rect(60, 60, 16, 16, window.client_bounds.space)
            crop = service.capture(owner, window=window, area=relative, client_only=True)
            self.assertEqual(crop.bounds, Rect(client.left + 60, client.top + 60, 16, 16, SCREEN))
            monitor = next(
                m for m in service.monitors() if m.left <= client.left < m.left + m.width
            )
            monitor_crop = service.capture(owner, monitor=monitor, area=crop.bounds)
            self.assertEqual(service.pixels(owner, monitor_crop), service.pixels(owner, crop))
            self.assertEqual(service.pixels(owner, crop), b"\x20\x60\xe0\xff" * 256)
            previous = _thread_dpi(c.c_void_p(-1))  # DPI_AWARENESS_CONTEXT_UNAWARE
            self.assertTrue(previous)
            try:
                unaware = service.capture(owner, window=window, area=relative, client_only=True)
            finally:
                _thread_dpi(previous)
            self.assertEqual(unaware.bounds, crop.bounds)
            self.assertEqual(service.pixels(owner, unaware), service.pixels(owner, crop))
            canvas.create_rectangle(25, 30, 165, 190, fill="#1080c0", outline="")
            root.update()
            dwm.DwmFlush()
            changed = service.capture(owner, window=window, client_only=True)
            self.assertTrue(service.changed(owner, first, changed))
            self.assertEqual(pixel(service, owner, changed, 80, 80), b"\xc0\x80\x10\xff")
            self.assertEqual(pixel(service, owner, first, 80, 80), b"\x20\x60\xe0\xff")

            overlay = tk.Toplevel(root, background="#ff00ff")
            overlay.geometry("190x140+205+170")
            overlay.attributes("-topmost", True)
            overlay.lift()
            root.update()
            dwm.DwmFlush()
            with self.assertRaises(CaptureError) as covered:
                service.capture(owner, window=window, client_only=True)
            self.assertEqual(covered.exception.code, ErrorCode.TARGET_UNAVAILABLE)
            overlay.destroy()
            root.update()
            user = c.WinDLL("user32")
            user.SetWindowDisplayAffinity.argtypes = [c.c_void_p, c.c_uint]
            self.assertTrue(user.SetWindowDisplayAffinity(window.handle, 0x11))
            try:
                with self.assertRaises(CaptureError) as protected:
                    service.capture(owner, window=window, client_only=True)
                self.assertEqual(protected.exception.code, ErrorCode.ACCESS_DENIED)
            finally:
                self.assertTrue(user.SetWindowDisplayAffinity(window.handle, 0))
            negative_monitor = next((m for m in service.monitors() if m.left < 0), None)
            if negative_monitor is not None:
                original = windows.inspect(window).bounds
                windows.move_resize(
                    window,
                    replace(
                        original, left=negative_monitor.left + 100, top=negative_monitor.top + 100
                    ),
                )
                root.update()
                dwm.DwmFlush()
                moved = service.capture(owner, window=window, area=relative, client_only=True)
                self.assertLess(moved.bounds.left, 0)
                self.assertEqual(service.pixels(owner, moved), b"\xc0\x80\x10\xff" * 256)
                print(f"CAP-01 negative screen x={moved.bounds.left}, DPI={moved.dpi}")
            root.withdraw()
            root.update()
            with self.assertRaises(CaptureError) as hidden:
                service.capture(owner, window=window, client_only=True)
            self.assertEqual(hidden.exception.code, ErrorCode.TARGET_UNAVAILABLE)
            print(f"CAP-01 fixture DPI={first.dpi}, client={client.width}x{client.height}")

import os
import sys
import unittest
from dataclasses import replace
from threading import Event
from unittest.mock import Mock, patch
from uuid import uuid4

from autopilot_studio.capture import CaptureError, CaptureMethod, CaptureService
from autopilot_studio.contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    InstanceId,
    Rect,
)
from autopilot_studio.windows import WindowManager

SCREEN = CoordinateSpace(CoordinateOrigin.SCREEN)


class CaptureMethodTests(unittest.TestCase):
    def test_explicit_windows_graphics_capture_method(self):
        self.assertEqual(CaptureMethod("wgc"), CaptureMethod.WGC)


@unittest.skipUnless(sys.platform == "win32", "requires Windows ABI")
class WindowsGraphicsCaptureAdapterTests(unittest.TestCase):
    def setUp(self):
        from autopilot_studio import _wgc_win32 as wgc

        self.wgc = wgc
        self.adapter = wgc.WindowsGraphicsCapture()
        self.monitor = Rect(-100, 0, 100, 80, SCREEN)
        self.area = Rect(-90, 12, 20, 15, SCREEN)
        self.enterContext(patch.object(wgc, "_check_input_desktop"))
        self.enterContext(patch.object(wgc, "_initialize", return_value=0))
        self.uninitialize = self.enterContext(patch.object(wgc, "_uninitialize"))
        self.release = self.enterContext(patch.object(wgc, "_release"))
        self.enterContext(patch.object(wgc, "_create_string", return_value=0))
        self.delete_string = self.enterContext(patch.object(wgc, "_delete_string"))
        self.factory = self.enterContext(patch.object(wgc, "_get_factory"))
        self.factory.side_effect = self.activate
        self.enterContext(patch.object(wgc, "_create_device", return_value=0))
        self.enterContext(patch.object(wgc, "_wrap_device", return_value=0))
        self.enterContext(patch.object(wgc, "_query", return_value=wgc._PTR(80)))
        self.enterContext(patch.object(wgc, "_method", side_effect=self.method))
        self.enterContext(patch.object(self.adapter, "monitors", return_value=(self.monitor,)))
        self.monitor_handle = self.enterContext(
            patch.object(wgc, "_monitor_from_rect", return_value=20)
        )
        self.readback = self.enterContext(patch.object(wgc, "_Readback")).return_value
        self.check = Mock()
        self.frame_width = self.monitor.width
        self.item_width = self.monitor.width
        self.texture_format = wgc._BGRA8
        self.supported = True
        self.present = [False, True]
        self.closed = []

    def activate(self, _name, iid, out):
        out._obj.value = next(
            index
            for index, key in enumerate(
                (self.wgc._SESSION_STATICS, self.wgc._ITEM_INTEROP, self.wgc._POOL_STATICS), 1
            )
            if iid is key
        )
        return 0

    def method(self, obj, slot, *_types):
        def invoke(_obj, *args):
            operation = obj.value, slot
            if operation == (1, 6):
                args[-1]._obj.value = int(self.supported)
            elif operation in ((2, 3), (2, 4), (3, 6), (11, 10), (13, 6), (80, 3)):
                args[-1]._obj.value = {
                    (2, 3): 10,
                    (2, 4): 10,
                    (3, 6): 11,
                    (11, 10): 12,
                    (13, 6): 14,
                    (80, 3): 15,
                }[operation]
            elif operation in ((10, 7), (13, 8), (15, 10)):
                size = args[-1]._obj
                size.width = self.frame_width if operation == (13, 8) else self.item_width
                size.height = self.monitor.height
                if operation == (15, 10):
                    size.format = self.texture_format
            elif operation == (11, 7):
                if self.present and self.present.pop(0):
                    args[-1]._obj.value = 13
            elif operation == (80, 6):
                self.closed.append(True)
            return 0

        return invoke

    def test_polls_closes_resources_and_copies_only_selected_pixels(self):
        self.assertIs(
            self.adapter.grab(self.area, check=self.check, deadline=float("inf")),
            self.readback.copy.return_value,
        )
        texture, box, rotation, _ = self.readback.copy.call_args.args
        self.assertEqual(texture.value, 15)
        self.assertEqual((box.left, box.top, box.right, box.bottom), (10, 12, 30, 27))
        self.assertEqual(rotation, self.wgc._IDENTITY)
        self.assertEqual(len(self.closed), 3)
        self.readback.close.assert_called_once()
        self.uninitialize.assert_called_once()
        self.assertTrue(
            {10, 11, 12, 13, 14, 15}.issubset(
                call.args[0].value for call in self.release.call_args_list
            )
        )

    def test_changed_frame_geometry_releases_resources_without_copying(self):
        self.frame_width -= 1
        with self.assertRaises(CaptureError) as changed:
            self.adapter.grab(self.area, check=self.check, deadline=float("inf"))
        self.assertEqual(changed.exception.code, ErrorCode.TARGET_UNAVAILABLE)
        self.readback.copy.assert_not_called()
        self.assertEqual(len(self.closed), 3)

    def test_native_window_path_rejects_protection_visibility_and_geometry_changes(self):
        wgc = self.wgc
        affinity = self.enterContext(patch.object(wgc, "_affinity", return_value=False))
        visible = self.enterContext(patch.object(wgc, "_visible", return_value=True))
        self.enterContext(patch.object(wgc, "_minimized", return_value=False))
        self.enterContext(patch.object(wgc, "_cloaked", return_value=False))
        bounds = self.enterContext(
            patch.object(self.adapter, "window_bounds", return_value=self.monitor)
        )
        args = {"check": self.check, "deadline": float("inf")}
        self.wgc._initialize.return_value = wgc._CHANGED_MODE
        self.assertIs(
            self.adapter.grab_window(20, self.area, **args), self.readback.copy.return_value
        )
        self.uninitialize.assert_not_called()
        with self.assertRaises(CaptureError) as outside:
            self.adapter.grab_window(20, replace(self.area, left=-101), **args)
        self.assertEqual(outside.exception.code, ErrorCode.TARGET_UNAVAILABLE)
        bounds.side_effect = [self.monitor, self.monitor, replace(self.monitor, left=-101)]
        with self.assertRaises(CaptureError) as moved:
            self.adapter.grab_window(20, self.area, **args)
        self.assertIn("geometry changed", str(moved.exception))
        bounds.side_effect = None
        visible.return_value = False
        with self.assertRaises(CaptureError) as closed:
            self.adapter.grab_window(20, self.area, **args)
        self.assertEqual(closed.exception.code, ErrorCode.TARGET_UNAVAILABLE)

        def protected(_handle, out):
            out._obj.value = 0x11
            return True

        affinity.side_effect = protected
        with self.assertRaises(CaptureError) as denied:
            self.adapter.grab_window(20, self.area, **args)
        self.assertEqual(denied.exception.code, ErrorCode.ACCESS_DENIED)

    def test_unexpected_item_geometry_and_texture_format_refuse_readback(self):
        self.item_width -= 1
        with self.assertRaises(CaptureError) as item:
            self.adapter.grab(self.area, check=self.check, deadline=float("inf"))
        self.assertIn("source geometry", str(item.exception))
        self.item_width += 1
        self.texture_format = 0
        with self.assertRaises(CaptureError) as texture:
            self.adapter.grab(self.area, check=self.check, deadline=float("inf"))
        self.assertIn("texture geometry or format", str(texture.exception))
        self.readback.copy.assert_not_called()

    def test_invisible_window_border_is_verified_and_excluded_from_the_crop(self):
        self.item_width = self.frame_width = 114
        left = -107

        def get_rect(_handle, result):
            rect = result._obj
            rect.left, rect.top, rect.right, rect.bottom = left, 0, left + 114, 80
            return True

        with (
            patch.object(self.adapter, "window_bounds", return_value=self.monitor),
            patch.object(self.wgc, "_get_window_rect", side_effect=get_rect) as full,
            patch.object(self.adapter, "verify_window"),
        ):
            self.adapter.grab_window(20, self.area, check=self.check, deadline=float("inf"))
            box = self.readback.copy.call_args.args[1]
            self.assertEqual((box.left, box.top, box.right, box.bottom), (17, 12, 37, 27))
            self.present = [True]
            self.frame_width = self.monitor.width
            self.adapter.grab_window(20, self.area, check=self.check, deadline=float("inf"))
            box = self.readback.copy.call_args.args[1]
            self.assertEqual((box.left, box.top, box.right, box.bottom), (10, 12, 30, 27))
            self.readback.copy.reset_mock()

            def moved(handle, result):
                nonlocal left
                left += 1
                return get_rect(handle, result)

            full.side_effect = moved
            with self.assertRaisesRegex(CaptureError, "geometry changed"):
                self.adapter.grab_window(20, self.area, check=self.check, deadline=float("inf"))
            full.side_effect = None
            full.return_value = False
            with self.assertRaisesRegex(CaptureError, "Cannot read full window bounds"):
                self.adapter.grab_window(20, self.area, check=self.check, deadline=float("inf"))
            self.readback.copy.assert_not_called()

    def test_unavailable_support_factory_monitor_and_expired_capture(self):
        self.supported = False
        with self.assertRaises(CaptureError) as unsupported:
            self.adapter.grab(self.area, check=self.check, deadline=float("inf"))
        self.assertEqual(unsupported.exception.code, ErrorCode.UNSUPPORTED)
        self.factory.side_effect = None
        self.factory.return_value = self.wgc._CLASS_NOT_REGISTERED
        with self.assertRaises(CaptureError) as missing:
            self.adapter.grab(self.area, check=self.check, deadline=float("inf"))
        self.assertEqual(missing.exception.code, ErrorCode.UNSUPPORTED)
        self.assertEqual(self.delete_string.call_count, 2)
        with self.assertRaises(CaptureError) as timeout:
            self.adapter.grab(self.area, check=self.check, deadline=0)
        self.assertEqual(timeout.exception.code, ErrorCode.EXECUTION_TIMEOUT)
        self.monitor_handle.return_value = None
        with self.assertRaises(CaptureError) as disconnected:
            self.adapter.grab(self.area, check=self.check, deadline=float("inf"))
        self.assertEqual(disconnected.exception.code, ErrorCode.TARGET_UNAVAILABLE)
        self.monitor_handle.side_effect = [20, 21]
        with self.assertRaises(CaptureError) as changed:
            self.adapter.grab(self.area, check=self.check, deadline=float("inf"))
        self.assertIn("Monitor geometry changed", str(changed.exception))
        with self.assertRaises(CaptureError) as spanning:
            self.adapter.grab(
                replace(self.area, width=200), check=self.check, deadline=float("inf")
            )
        self.assertEqual(spanning.exception.code, ErrorCode.UNSUPPORTED)


@unittest.skipUnless(
    sys.platform == "win32" and os.getenv("CAP03_LIVE") == "1",
    "requires an interactive desktop and explicit CAP03_LIVE=1",
)
class WindowsGraphicsCaptureTests(unittest.TestCase):
    def test_capture_window_and_monitor_then_reject_unavailable_targets(self):
        import ctypes as c
        import tkinter as tk

        from autopilot_studio._win32 import _thread_dpi

        root = tk.Tk()
        self.addCleanup(lambda: root.destroy() if not closed else None)
        closed = False
        title = f"AutoPilot CAP-03 fixture {uuid4()}"
        root.title(title)
        root.geometry("360x220+170+140")
        root.attributes("-topmost", True)
        root.configure(background="#204080")
        root.update()
        dwm = c.WinDLL("dwmapi")
        dwm.DwmFlush()

        owner = InstanceId(uuid4())
        expected = b"\x80\x40\x20\xff" * (32 * 24)
        with WindowManager() as windows, CaptureService(windows, method=CaptureMethod.WGC) as wgc:
            window = windows.select(windows.find_windows(title=title, pid=os.getpid())[0])
            region = Rect(65, 65, 32, 24, window.client_bounds.space)
            settings = {"window": window, "area": region, "client_only": True, "timeout": 3}
            crop = wgc.capture(owner, **settings)
            self.assertEqual((crop.source, crop.dpi), ("wgc:window", window.dpi))
            self.assertEqual(wgc.pixels(owner, crop), expected)
            full = wgc.capture(owner, window=window, timeout=3)
            self.assertGreater(full.bounds.width, crop.bounds.width)
            x = crop.bounds.left - full.bounds.left
            y = crop.bounds.top - full.bounds.top
            offset = y * wgc.describe(owner, full).stride_bytes + x * 4
            self.assertEqual(wgc.pixels(owner, full)[offset : offset + 4], expected[:4])

            monitor = next(
                item
                for item in wgc.monitors()
                if item.left <= crop.bounds.left < item.left + item.width
                and item.top <= crop.bounds.top < item.top + item.height
            )
            display = wgc.capture(owner, monitor=monitor, area=crop.bounds, timeout=3)
            self.assertEqual((display.bounds, display.source), (crop.bounds, "wgc:monitor"))
            self.assertEqual(wgc.pixels(owner, display), expected)
            previous = _thread_dpi(c.c_void_p(-1))  # DPI_AWARENESS_CONTEXT_UNAWARE
            self.assertTrue(previous)
            try:
                unaware = wgc.capture(owner, **settings)
            finally:
                _thread_dpi(previous)
            self.assertEqual(unaware.bounds, crop.bounds)
            self.assertEqual(wgc.pixels(owner, unaware), expected)

            overlay = tk.Toplevel(root, background="#ff00ff")
            overlay.geometry("190x140+205+170")
            overlay.attributes("-topmost", True)
            overlay.lift()
            root.update()
            dwm.DwmFlush()
            covered = wgc.capture(owner, **settings)
            self.assertEqual(wgc.pixels(owner, covered), expected)
            overlay.lower(root)
            root.update()
            dwm.DwmFlush()

            user = c.WinDLL("user32")
            user.SetWindowDisplayAffinity.argtypes = [c.c_void_p, c.c_uint]
            self.assertTrue(user.SetWindowDisplayAffinity(window.handle, 0x11))
            try:
                with self.assertRaises(CaptureError) as protected:
                    wgc.capture(owner, **settings)
                self.assertEqual(protected.exception.code, ErrorCode.ACCESS_DENIED)
                redacted = wgc.capture(owner, monitor=monitor, area=crop.bounds, timeout=3)
                self.assertIn(
                    wgc.pixels(owner, redacted),
                    (b"\xff\x00\xff\xff" * (32 * 24), b"\x00\x00\x00\xff" * (32 * 24)),
                )
            finally:
                self.assertTrue(user.SetWindowDisplayAffinity(window.handle, 0))
                overlay.destroy()
                root.update()

            negative = next((item for item in wgc.monitors() if item.left < 0), None)
            if negative is not None:
                outer = windows.inspect(window).bounds
                windows.move_resize(
                    window, replace(outer, left=negative.left + 100, top=negative.top + 100)
                )
                root.update()
                dwm.DwmFlush()
                moved = wgc.capture(owner, **settings)
                self.assertLess(moved.bounds.left, 0)
                self.assertEqual(wgc.pixels(owner, moved), expected)
                display = wgc.capture(owner, monitor=negative, area=moved.bounds, timeout=3)
                self.assertEqual(wgc.pixels(owner, display), expected)
                print(f"CAP-03 secondary x={moved.bounds.left}, DPI={moved.dpi}")

            cancel = Event()
            cancel.set()
            with self.assertRaises(CaptureError) as cancelled:
                wgc.capture(owner, cancel=cancel, **settings)
            self.assertEqual(cancelled.exception.code, ErrorCode.CANCELLED)
            root.withdraw()
            root.update()
            with self.assertRaises(CaptureError) as hidden:
                wgc.capture(owner, **settings)
            self.assertEqual(hidden.exception.code, ErrorCode.TARGET_UNAVAILABLE)
            root.destroy()
            closed = True
            with self.assertRaises(CaptureError) as lost:
                wgc.capture(owner, **settings)
            self.assertEqual(lost.exception.code, ErrorCode.TARGET_UNAVAILABLE)
            print(f"CAP-03 fixture DPI={crop.dpi}, monitor={monitor.width}x{monitor.height}")

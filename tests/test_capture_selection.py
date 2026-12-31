import os
import sys
import time
import unittest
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
LEFT = Rect(-100, 0, 100, 100, SCREEN)
RIGHT = Rect(0, 0, 100, 100, SCREEN)
AREA = Rect(-20, 10, 4, 2, SCREEN)
SPANNING = Rect(-2, 10, 4, 2, SCREEN)
PIXELS = b"\x80\x40\x20\xff"


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.owner = InstanceId(uuid4())
        self.windows = Mock()
        self.backends = {}
        for name in ("gdi", "dxgi", "wgc"):
            backend = Mock()
            backend.name = name
            backend.monitors.return_value = (LEFT, RIGHT)
            backend.desktop.return_value = Rect(-100, 0, 200, 100, SCREEN)
            backend.grab.return_value = PIXELS * (AREA.width * AREA.height)
            self.backends[name] = backend
        self.factory = self.enterContext(
            patch("autopilot_studio.capture._create_backend", side_effect=self.backends.__getitem__)
        )

    def test_auto_tries_compatible_methods_on_device_loss_and_preserves_diagnostics(self):
        self.backends["wgc"].grab.side_effect = CaptureError(ErrorCode.DEVICE_LOST, "device lost")
        with CaptureService(self.windows, method=CaptureMethod.AUTO) as capture:
            ref = capture.capture(self.owner, area=AREA)
            self.assertEqual((ref.bounds, ref.source), (AREA, "dxgi:area"))
            self.assertEqual(capture.pixels(self.owner, ref), PIXELS * 8)
            first, second = capture.attempts(self.owner, ref)
            self.assertEqual(
                (first.method, first.error.code), (CaptureMethod.WGC, ErrorCode.DEVICE_LOST)
            )
            self.assertEqual((second.method, second.error), (CaptureMethod.DXGI, None))
            self.assertEqual(
                self.backends["wgc"].grab.call_args.kwargs["deadline"],
                self.backends["dxgi"].grab.call_args.kwargs["deadline"],
            )
            self.backends["gdi"].grab.assert_not_called()
        for backend in self.backends.values():
            backend.close.assert_called_once()

    def test_auto_protection_and_manual_failure_are_terminal(self):
        with CaptureService(self.windows, method=CaptureMethod.AUTO) as capture:
            for code in (
                ErrorCode.ACCESS_DENIED,
                ErrorCode.TARGET_UNAVAILABLE,
                ErrorCode.CANCELLED,
                ErrorCode.EXECUTION_TIMEOUT,
                ErrorCode.INVALID_REQUEST,
            ):
                with self.subTest(code=code):
                    self.backends["wgc"].grab.side_effect = CaptureError(code, "terminal")
                    with self.assertRaises(CaptureError) as failure:
                        capture.capture(self.owner, area=AREA)
                    self.assertEqual(failure.exception.code, code)
                    self.assertEqual(len(failure.exception.attempts), 1)
                    self.assertEqual(capture.cached_bytes, 0)
        with CaptureService(self.windows, method=CaptureMethod.WGC) as manual:
            self.backends["wgc"].grab.side_effect = CaptureError(ErrorCode.UNSUPPORTED, "manual")
            with self.assertRaisesRegex(CaptureError, "manual"):
                manual.capture(self.owner, area=AREA)
        self.backends["dxgi"].grab.assert_not_called()
        self.backends["gdi"].grab.assert_not_called()

    def test_auto_multimonitor_geometry_uses_gdi_and_explicit_allowlist_excludes_it(self):
        with CaptureService(self.windows, method=CaptureMethod.AUTO) as capture:
            support = {status.method: status for status in capture.compatibility(area=SPANNING)}
            self.assertTrue(support[CaptureMethod.GDI].compatible)
            self.assertFalse(support[CaptureMethod.WGC].compatible)
            self.assertTrue(support[CaptureMethod.DXGI].reason)
            self.assertEqual(capture.capture(self.owner, area=SPANNING).source, "gdi:area")
        with CaptureService(
            self.windows, method=CaptureMethod.AUTO, allowed_methods=(CaptureMethod.WGC,)
        ) as capture:
            with self.assertRaises(CaptureError) as failure:
                capture.capture(self.owner, area=SPANNING)
            self.assertEqual(failure.exception.code, ErrorCode.UNSUPPORTED)
        self.backends["gdi"].grab.assert_called_once()
        self.backends["wgc"].grab.assert_not_called()

    def test_auto_never_switches_after_monitor_layout_changes(self):
        def disconnected(*args, **kwargs):
            self.backends["gdi"].monitors.return_value = (RIGHT,)
            raise CaptureError(ErrorCode.DEVICE_LOST, "layout changed")

        self.backends["wgc"].grab.side_effect = disconnected
        with CaptureService(self.windows, method=CaptureMethod.AUTO) as capture:
            with self.assertRaises(CaptureError) as failure:
                capture.capture(self.owner, area=AREA)
            self.assertEqual(failure.exception.code, ErrorCode.TARGET_UNAVAILABLE)
            self.assertEqual(capture.cached_bytes, 0)
        self.backends["dxgi"].grab.assert_not_called()

    def test_allowed_methods_can_exclude_fallback_and_all_failures_are_reported(self):
        self.backends["wgc"].grab.side_effect = CaptureError(ErrorCode.UNSUPPORTED, "no WGC")
        self.backends["dxgi"].grab.side_effect = CaptureError(ErrorCode.DEVICE_LOST, "no DXGI")
        with CaptureService(
            self.windows, method=CaptureMethod.AUTO, allowed_methods=(CaptureMethod.WGC,)
        ) as capture:
            with self.assertRaises(CaptureError) as restricted:
                capture.capture(self.owner, area=AREA)
            self.assertEqual(restricted.exception.code, ErrorCode.UNSUPPORTED)
            self.assertEqual([attempt.method for attempt in restricted.exception.attempts], ["wgc"])
        self.backends["dxgi"].grab.assert_not_called()
        with CaptureService(self.windows, method=CaptureMethod.AUTO) as capture:
            with self.assertRaises(CaptureError) as failed:
                capture.capture(self.owner, area=AREA)
            self.assertEqual(failed.exception.code, ErrorCode.DEVICE_LOST)
            self.assertEqual(
                [(attempt.method, attempt.error.message) for attempt in failed.exception.attempts],
                [("wgc", "no WGC"), ("dxgi", "no DXGI")],
            )
        self.backends["gdi"].grab.assert_not_called()

    def test_cancel_between_methods_and_diagnostics_use_frame_ownership(self):
        signal = Event()

        def cancel(*args, **kwargs):
            signal.set()
            raise CaptureError(ErrorCode.UNSUPPORTED, "no WGC")

        self.backends["wgc"].grab.side_effect = cancel
        with CaptureService(self.windows, method=CaptureMethod.AUTO) as capture:
            with self.assertRaises(CaptureError) as stopped:
                capture.capture(self.owner, area=AREA, cancel=signal)
            self.assertEqual(stopped.exception.code, ErrorCode.CANCELLED)
            self.assertEqual(len(stopped.exception.attempts), 1)
            self.backends["dxgi"].grab.assert_not_called()
            self.backends["wgc"].grab.side_effect = None
            ref = capture.capture(self.owner, area=AREA)
            with self.assertRaises(CaptureError) as foreign:
                capture.attempts(InstanceId(uuid4()), ref)
            self.assertEqual(foreign.exception.code, ErrorCode.ACCESS_DENIED)

    def test_invalid_allowlists(self):
        for kwargs in (
            {"method": CaptureMethod.GDI, "allowed_methods": (CaptureMethod.WGC,)},
            {"method": CaptureMethod.AUTO, "allowed_methods": ()},
            {"method": CaptureMethod.AUTO, "allowed_methods": (CaptureMethod.AUTO,)},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                CaptureService(self.windows, **kwargs)


@unittest.skipUnless(
    sys.platform == "win32" and os.getenv("CAP04_LIVE") == "1",
    "requires an interactive desktop and explicit CAP04_LIVE=1",
)
class WindowsSelectionTests(unittest.TestCase):
    def test_real_methods_and_allowed_switch_have_equal_fixture_pixels(self):
        import ctypes as c
        import tkinter as tk

        from autopilot_studio._wgc_win32 import WindowsGraphicsCapture

        root = tk.Tk()
        self.addCleanup(root.destroy)
        title = f"AutoPilot CAP-04 fixture {uuid4()}"
        root.title(title)
        root.geometry("360x220+170+140")
        root.attributes("-topmost", True)
        root.configure(background="#204080")
        root.update()
        dwm = c.WinDLL("dwmapi")
        dwm.DwmFlush()
        time.sleep(0.25)
        owner = InstanceId(uuid4())
        with WindowManager() as windows:
            window = windows.select(windows.find_windows(title=title, pid=os.getpid())[0])
            region = Rect(65, 65, 32, 24, window.client_bounds.space)
            area = windows.convert_rect(window, region, SCREEN)

            def fixture_frame(capture):
                # Compositor presentation can lag behind creating or repainting the Tk window.
                until = time.monotonic() + 3
                while (remaining := until - time.monotonic()) > 0:
                    ref = capture.capture(owner, area=area, timeout=remaining)
                    if capture.pixels(owner, ref) == PIXELS * (32 * 24):
                        return ref
                    capture.release(owner, ref)
                    root.update()
                    dwm.DwmFlush()
                self.fail("Capture did not contain the rendered fixture colors")

            for method in (
                CaptureMethod.GDI,
                CaptureMethod.DXGI,
                CaptureMethod.WGC,
                CaptureMethod.AUTO,
            ):
                with self.subTest(method=method), CaptureService(windows, method=method) as capture:
                    ref = fixture_frame(capture)
                    self.assertEqual(
                        ref.source,
                        f"{CaptureMethod.WGC if method == CaptureMethod.AUTO else method}:area",
                    )
            with (
                CaptureService(windows, method=CaptureMethod.AUTO) as capture,
                patch.object(
                    WindowsGraphicsCapture,
                    "grab",
                    side_effect=CaptureError(ErrorCode.DEVICE_LOST, "synthetic device loss"),
                ),
            ):
                ref = fixture_frame(capture)
                self.assertEqual(ref.source, "dxgi:area")
                self.assertEqual(capture.pixels(owner, ref), PIXELS * (32 * 24))
                self.assertEqual(
                    [attempt.method for attempt in capture.attempts(owner, ref)],
                    [CaptureMethod.WGC, CaptureMethod.DXGI],
                )
            with CaptureService(windows, method=CaptureMethod.AUTO) as capture:
                ref = capture.capture(
                    owner, window=window, area=region, client_only=True, timeout=3
                )
                self.assertEqual((ref.bounds, ref.source), (area, "wgc:window"))
                self.assertEqual(capture.pixels(owner, ref), PIXELS * (32 * 24))
                user = c.WinDLL("user32")
                user.SetWindowDisplayAffinity.argtypes = [c.c_void_p, c.c_uint]
                self.assertTrue(user.SetWindowDisplayAffinity(window.handle, 0x11))
                try:
                    with self.assertRaises(CaptureError) as protected:
                        capture.capture(
                            owner, window=window, area=region, client_only=True, timeout=3
                        )
                    self.assertEqual(protected.exception.code, ErrorCode.ACCESS_DENIED)
                    self.assertEqual(len(protected.exception.attempts), 1)
                finally:
                    self.assertTrue(user.SetWindowDisplayAffinity(window.handle, 0))
            print(f"CAP-04 fixture {area.width}x{area.height}, DPI={window.dpi}; WGC -> DXGI")

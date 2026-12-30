import os
import sys
import unittest
from uuid import uuid4

from autopilot_studio.contracts import CoordinateOrigin, CoordinateSpace, Point, Rect
from autopilot_studio.windows import WindowManager


@unittest.skipUnless(sys.platform == "win32", "requires Windows")
class WindowsCoordinateTests(unittest.TestCase):
    def test_round_trip_on_each_monitor_and_after_moving(self):
        import ctypes as c
        from ctypes import wintypes as w

        user = c.WinDLL("user32", use_last_error=True)
        shcore = c.WinDLL("shcore", use_last_error=True)
        callback_type = c.WINFUNCTYPE(w.BOOL, w.HMONITOR, w.HDC, c.POINTER(w.RECT), w.LPARAM)
        user.EnumDisplayMonitors.argtypes = [w.HDC, c.POINTER(w.RECT), callback_type, w.LPARAM]
        user.SetThreadDpiAwarenessContext.argtypes = [w.HANDLE]
        user.SetThreadDpiAwarenessContext.restype = w.HANDLE
        user.GetThreadDpiAwarenessContext.restype = w.HANDLE
        user.AreDpiAwarenessContextsEqual.argtypes = [w.HANDLE, w.HANDLE]
        user.CreateWindowExW.argtypes = [
            w.DWORD,
            w.LPCWSTR,
            w.LPCWSTR,
            w.DWORD,
            c.c_int,
            c.c_int,
            c.c_int,
            c.c_int,
            w.HWND,
            w.HMENU,
            w.HINSTANCE,
            w.LPVOID,
        ]
        user.CreateWindowExW.restype = w.HWND
        user.DestroyWindow.argtypes = [w.HWND]
        user.GetWindowRect.argtypes = [w.HWND, c.POINTER(w.RECT)]
        user.ClientToScreen.argtypes = [w.HWND, c.POINTER(w.POINT)]
        user.MonitorFromWindow.argtypes = [w.HWND, w.DWORD]
        user.MonitorFromWindow.restype = w.HMONITOR
        shcore.GetScaleFactorForMonitor.argtypes = [w.HMONITOR, c.POINTER(c.c_int)]

        monitors = []

        @callback_type
        def append(monitor, unused_dc, rect, unused_data):
            area = rect.contents
            monitors.append((monitor, area.left, area.top, area.right, area.bottom))
            return True

        previous = user.SetThreadDpiAwarenessContext(c.c_void_p(-4))
        self.assertTrue(previous)
        hwnd = None
        observed_dpis = set()
        observed_negative = False
        try:
            self.assertTrue(user.EnumDisplayMonitors(None, None, append, 0))
            self.assertTrue(monitors)
            screen = CoordinateSpace(CoordinateOrigin.SCREEN)
            _, left, top, _, _ = monitors[0]
            hwnd = user.CreateWindowExW(
                0,
                "BUTTON",
                f"AutoPilot coordinate test {uuid4()}",
                0x10CF0000,
                left + 40,
                top + 50,
                310,
                240,
                None,
                None,
                None,
                None,
            )
            self.assertTrue(hwnd)
            with WindowManager() as manager:
                window = manager.select(manager.find_windows(hwnd=hwnd)[0])
                client = CoordinateSpace(CoordinateOrigin.CLIENT, window.window_id)
                outer = CoordinateSpace(CoordinateOrigin.WINDOW, window.window_id)
                local_point = Point(12, 19, client)
                for monitor, left, top, right, bottom in monitors:
                    with self.subTest(origin=(left, top)):
                        before = manager.convert_point(window, local_point, screen)
                        manager.move_resize(window, Rect(left + 60, top + 70, 330, 250, screen))
                        self.assertEqual(user.MonitorFromWindow(hwnd, 2), monitor)
                        details = manager.inspect(window)
                        scale = c.c_int()
                        self.assertEqual(
                            shcore.GetScaleFactorForMonitor(monitor, c.byref(scale)), 0
                        )
                        self.assertEqual(details.window.dpi, round(96 * scale.value / 100))
                        observed_dpis.add(details.window.dpi)
                        native_client = w.POINT(local_point.x, local_point.y)
                        native_outer = w.RECT()
                        self.assertTrue(user.ClientToScreen(hwnd, c.byref(native_client)))
                        self.assertTrue(user.GetWindowRect(hwnd, c.byref(native_outer)))
                        desktop = Point(native_client.x, native_client.y, screen)
                        self.assertNotEqual(before, desktop)
                        observed_negative |= desktop.x < 0 or desktop.y < 0
                        window_point = Point(
                            desktop.x - native_outer.left, desktop.y - native_outer.top, outer
                        )
                        for source in (local_point, window_point, desktop):
                            for target in (local_point, window_point, desktop):
                                self.assertEqual(
                                    manager.convert_point(window, source, target.space), target
                                )
                        region = Rect(local_point.x, local_point.y, 31, 29, client)
                        translated = manager.convert_rect(window, region, screen)
                        self.assertEqual(translated, Rect(desktop.x, desktop.y, 31, 29, screen))
                        self.assertEqual(manager.convert_rect(window, translated, client), region)
                        unaware = c.c_void_p(-1)
                        aware = user.SetThreadDpiAwarenessContext(unaware)
                        self.assertTrue(aware)
                        try:
                            self.assertEqual(
                                manager.convert_point(window, local_point, screen), desktop
                            )
                            self.assertTrue(
                                user.AreDpiAwarenessContextsEqual(
                                    user.GetThreadDpiAwarenessContext(), unaware
                                )
                            )
                        finally:
                            user.SetThreadDpiAwarenessContext(aware)
        finally:
            if hwnd:
                user.DestroyWindow(hwnd)
            user.SetThreadDpiAwarenessContext(previous)

        expected = os.getenv("WIN02_EXPECT_DPIS")
        if expected:
            self.assertGreaterEqual(len(monitors), 2)
            self.assertTrue(observed_negative)
            self.assertTrue(set(map(int, expected.split(","))) <= observed_dpis, observed_dpis)
        print(
            f"WIN-02 monitors={len(monitors)}, DPI={sorted(observed_dpis)}, negative={observed_negative}"
        )

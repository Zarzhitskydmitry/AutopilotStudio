import os
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from autopilot_studio.contracts import CoordinateOrigin, CoordinateSpace, ErrorCode, Point, Rect
from autopilot_studio.windows import (
    ProcessInfo,
    WindowCandidate,
    WindowError,
    WindowManager,
    WindowState,
)


class FakeWindows:
    def __init__(self):
        created = datetime(2026, 1, 1, tzinfo=timezone.utc)
        first = ProcessInfo(42, "Demo.exe", created)
        second = ProcessInfo(53, "Other.exe", created)
        self.processes = {42: first, 53: second}
        self.windows = {
            101: WindowCandidate(101, 2, first, "Éditor A"),
            102: WindowCandidate(102, 3, first, "Editor B"),
            103: WindowCandidate(103, 4, second, "Editor B"),
        }
        self.markers = set()
        self.actions = []
        self.cursor = 102
        self.denied = False
        self.replace_during_bind = False
        self.destroy_during_geometry = False
        self.window_geometry = (-10, 4, 500, 300), (-2, 35, 480, 260), 96, WindowState.NORMAL

    def list_processes(self):
        return tuple(self.processes.values())

    def process(self, pid):
        return self.processes.get(pid)

    def window_handles(self):
        return tuple(self.windows) + (999,)

    def candidate(self, handle, *, include_title=True):
        return self.windows.get(handle)

    def cursor_window(self):
        return self.cursor

    def bind(self, handle, marker):
        if self.denied:
            raise WindowError(ErrorCode.ACCESS_DENIED, "fixture denied")
        self.markers.add((handle, marker))
        if self.replace_during_bind:
            self.windows[handle] = replace(self.windows[handle], process=self.processes[53])

    def has_marker(self, handle, marker):
        return (handle, marker) in self.markers

    def unbind(self, handle, marker):
        self.markers.discard((handle, marker))

    def geometry(self, handle):
        if self.destroy_during_geometry:
            self.markers.clear()
        return self.window_geometry

    def move_resize(self, handle, bounds):
        self.actions.append(("move_resize", handle, bounds))

    def show(self, handle, state):
        self.actions.append(("show", handle, state))


class WindowManagerTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeWindows()
        self.manager = WindowManager(self.backend)
        self.addCleanup(self.manager.close)
        self.screen = CoordinateSpace(CoordinateOrigin.SCREEN)

    def test_combines_filters_without_discarding_other_matches(self):
        self.assertEqual([w.handle for w in self.manager.find_windows(title="ÉDIT")], [101])
        self.assertEqual(
            [w.handle for w in self.manager.find_windows(title="editor", exe="OTHER.EXE")],
            [103],
        )
        self.assertEqual([w.handle for w in self.manager.find_windows(pid=42)], [101, 102])
        self.assertEqual([w.handle for w in self.manager.find_windows(hwnd=102)], [102])
        self.assertEqual(self.manager.find_windows(hwnd=999), ())
        self.assertEqual(len(self.manager.find_processes()), 2)
        self.assertEqual(
            self.manager.find_processes(pid=42, exe="demo.EXE"), (self.backend.processes[42],)
        )
        self.assertEqual(self.manager.find_processes(exe="DEM"), ())
        self.assertEqual(self.manager.select_process(42), self.backend.processes[42])
        with self.assertRaises(WindowError) as error:
            self.manager.select_process(999)
        self.assertEqual(error.exception.code, ErrorCode.TARGET_UNAVAILABLE)
        with self.assertRaises(WindowError):
            self.manager.find_windows(hwnd=-1)

    def test_selects_independently_and_checks_before_management(self):
        first = self.manager.select(self.manager.find_windows(hwnd=101)[0])
        second = self.manager.select_at_cursor()
        self.assertEqual(second.handle, 102)
        self.assertNotEqual(first.window_id, second.window_id)
        details = self.manager.inspect(first)
        self.assertEqual(details.bounds, Rect(-10, 4, 500, 300, self.screen))
        self.assertEqual(details.window.client_bounds.space.reference, first.window_id)
        target = Rect(-100, 25, 300, 240, self.screen)
        self.manager.move_resize(second, target)
        self.manager.minimize(first)
        self.manager.restore(first)
        self.assertEqual(
            self.backend.actions,
            [
                ("move_resize", 102, target),
                ("show", 101, WindowState.MINIMIZED),
                ("show", 101, WindowState.NORMAL),
            ],
        )
        for invalid in (Rect(0, 0, 0, 1, self.screen), details.window.client_bounds):
            with self.assertRaises(WindowError) as error:
                self.manager.move_resize(first, invalid)
            self.assertEqual(error.exception.code, ErrorCode.INVALID_REQUEST)
        self.manager.release(first)
        with self.assertRaises(WindowError):
            self.manager.inspect(first)
        self.manager.close()
        self.assertFalse(self.backend.markers)

    def test_rejects_recycled_handle_even_in_same_process(self):
        candidate = self.manager.find_windows(hwnd=101)[0]
        old = self.manager.select(candidate)
        self.backend.markers.clear()
        with self.assertRaises(WindowError) as error:
            self.manager.minimize(old)
        self.assertEqual(error.exception.code, ErrorCode.TARGET_UNAVAILABLE)
        self.assertEqual(self.backend.actions, [])
        fresh = self.manager.select(candidate)
        self.assertNotEqual(old.window_id, fresh.window_id)
        self.manager.release(old)
        self.assertEqual(self.manager.inspect(fresh).window, fresh)
        with self.assertRaises(WindowError):
            self.manager.inspect(replace(fresh, handle=102))
        self.assertEqual(self.manager.inspect(fresh).window, fresh)

    def test_rejects_pid_reuse_and_closure_between_checks(self):
        candidate = self.manager.find_windows(hwnd=101)[0]
        old = self.manager.select(candidate)
        restarted = replace(
            candidate.process, created_at=candidate.process.created_at + timedelta(seconds=1)
        )
        self.backend.windows[101] = replace(candidate, process=restarted)
        with self.assertRaises(WindowError):
            self.manager.inspect(old)
        with self.assertRaises(WindowError):
            self.manager.select(candidate)
        new = self.manager.select(self.backend.windows[101])
        self.backend.destroy_during_geometry = True
        with self.assertRaises(WindowError):
            self.manager.inspect(new)

    def test_bind_race_rolls_back_and_denial_is_reported(self):
        candidate = self.manager.find_windows(hwnd=101)[0]
        self.backend.replace_during_bind = True
        with self.assertRaises(WindowError):
            self.manager.select(candidate)
        self.assertFalse(self.backend.markers)
        self.backend.denied = True
        with self.assertRaises(WindowError) as error:
            self.manager.select(self.backend.windows[101])
        self.assertEqual(error.exception.code, ErrorCode.ACCESS_DENIED)
        self.backend.cursor = None
        with self.assertRaises(WindowError):
            self.manager.select_at_cursor()

    def test_geometry_failure_keeps_a_live_binding(self):
        bound = self.manager.select(self.manager.find_windows(hwnd=101)[0])
        busy = WindowError(ErrorCode.TARGET_UNAVAILABLE, "fixture geometry unavailable")
        with patch.object(self.backend, "geometry", side_effect=busy):
            with self.assertRaisesRegex(WindowError, "fixture geometry unavailable"):
                self.manager.inspect(bound)
        self.assertEqual(self.manager.inspect(bound).window, bound)

    def test_round_trips_use_physical_pixels_at_both_dpis(self):
        bound = self.manager.select(self.manager.find_windows(hwnd=101)[0])
        client = CoordinateSpace(CoordinateOrigin.CLIENT, bound.window_id)
        outer = CoordinateSpace(CoordinateOrigin.WINDOW, bound.window_id)
        for dpi, outer_xy, client_xy in (
            (96, (-10, 4), (-2, 35)),
            (144, (-1200, -160), (-1188, -114)),
        ):
            with self.subTest(dpi=dpi):
                self.backend.window_geometry = (
                    (*outer_xy, 500, 300),
                    (*client_xy, 480, 260),
                    dpi,
                    WindowState.NORMAL,
                )
                details = self.manager.inspect(bound)
                self.assertEqual(details.window.dpi, dpi)
                self.assertEqual(details.window.client_bounds, Rect(0, 0, 480, 260, client))
                self.assertEqual(
                    details.client_screen_bounds, Rect(*client_xy, 480, 260, self.screen)
                )
                point = Point(4, -7, client)
                screen = Point(client_xy[0] + 4, client_xy[1] - 7, self.screen)
                frame = Point(screen.x - outer_xy[0], screen.y - outer_xy[1], outer)
                for source in (point, screen, frame):
                    for target in (point, screen, frame):
                        self.assertEqual(
                            self.manager.convert_point(bound, source, target.space), target
                        )
                area = Rect(-3, 5, 0, 33, outer)
                converted = self.manager.convert_rect(bound, area, client)
                self.assertEqual(
                    converted,
                    Rect(
                        outer_xy[0] - client_xy[0] - 3,
                        outer_xy[1] - client_xy[1] + 5,
                        0,
                        33,
                        client,
                    ),
                )
                self.assertEqual(self.manager.convert_rect(bound, converted, outer), area)

    def test_rejects_foreign_spaces_minimized_and_lost_windows(self):
        bound = self.manager.select(self.manager.find_windows(hwnd=101)[0])
        client = CoordinateSpace(CoordinateOrigin.CLIENT, bound.window_id)
        point = Point(15, 25, self.screen)
        for bad in (
            CoordinateSpace(CoordinateOrigin.WINDOW, uuid4()),
            CoordinateSpace(CoordinateOrigin.FRAME, uuid4()),
        ):
            with self.subTest(space=bad):
                with self.assertRaises(WindowError) as error:
                    self.manager.convert_point(bound, point, bad)
                self.assertEqual(error.exception.code, ErrorCode.INVALID_REQUEST)
                with self.assertRaises(WindowError):
                    self.manager.convert_point(bound, Point(5, 6, bad), self.screen)
        self.backend.window_geometry = (*self.backend.window_geometry[:3], WindowState.MINIMIZED)
        with self.assertRaises(WindowError) as minimized:
            self.manager.convert_point(bound, point, client)
        self.assertEqual(minimized.exception.code, ErrorCode.TARGET_UNAVAILABLE)
        self.backend.markers.clear()
        with self.assertRaisesRegex(WindowError, "binding lost"):
            self.manager.convert_rect(bound, Rect(0, 0, 10, 10, self.screen), client)

    def test_default_backend_is_explicitly_unsupported_off_windows(self):
        with patch("autopilot_studio.windows.sys.platform", "linux"):
            with self.assertRaises(WindowError) as error:
                WindowManager()
        self.assertEqual(error.exception.code, ErrorCode.UNSUPPORTED)


@unittest.skipUnless(sys.platform == "win32", "requires Windows ctypes bindings")
class WindowsInteropErrorTests(unittest.TestCase):
    def test_process_gone_or_inaccessible_keeps_snapshot_consistent(self):
        from autopilot_studio import _win32

        backend = _win32.Win32Backend()
        with patch.object(_win32, "_open_process", return_value=None):
            self.assertIsNone(backend.process(1))
        with patch.object(_win32, "_process_times", return_value=False):
            self.assertIsNone(backend.process(os.getpid()))
        with patch.object(_win32, "_process_times", return_value=True):
            self.assertIsNone(backend.process(os.getpid()))
        with patch.object(_win32, "_image_name", return_value=False):
            self.assertIsNone(backend.process(os.getpid()))
        with patch.object(_win32, "_wait", return_value=0):
            self.assertIsNone(backend.process(os.getpid()))
        with patch.object(_win32, "_snapshot", return_value=_win32._INVALID_HANDLE):
            with self.assertRaisesRegex(WindowError, "Enumerating processes"):
                backend.list_processes()
        with patch.object(_win32, "_first", return_value=False):
            with patch.object(_win32.c, "get_last_error", return_value=87):
                with self.assertRaisesRegex(WindowError, "Reading the process snapshot"):
                    backend.list_processes()

    def test_candidate_closes_or_changes_owner_during_lookup(self):
        from autopilot_studio import _win32

        backend = _win32.Win32Backend()
        with patch.object(_win32, "_ancestor", return_value=101):
            with patch.object(_win32, "_owner", return_value=0):
                self.assertIsNone(backend.candidate(101))
            with patch.object(_win32, "_owner", return_value=1):
                with patch.object(backend, "process", return_value=None):
                    self.assertIsNone(backend.candidate(101))
            fake = ProcessInfo(42, "Demo.exe", datetime.now(timezone.utc))
            with patch.object(_win32, "_owner", side_effect=[2, 0]):
                with patch.object(backend, "process", return_value=fake):
                    self.assertIsNone(backend.candidate(101))

    def test_native_failures_are_reported_with_no_false_success(self):
        from autopilot_studio import _win32

        backend = _win32.Win32Backend()
        bounds = Rect(0, 0, 320, 240, CoordinateSpace(CoordinateOrigin.SCREEN))
        operations = (
            ("_enum_windows", backend.window_handles, "Enumerating windows"),
            ("_cursor", backend.cursor_window, "Reading the cursor"),
            ("_set_prop", lambda: backend.bind(101, uuid4()), "Marking the selected window"),
            ("_window_info", lambda: backend.geometry(101), "Reading window geometry"),
            (
                "_thread_dpi",
                lambda: backend.geometry(101),
                "Selecting the physical-pixel DPI context",
            ),
            ("_move_resize", lambda: backend.move_resize(101, bounds), "Requesting new bounds"),
            ("_show", lambda: backend.show(101, WindowState.NORMAL), "Requesting a window state"),
        )
        for symbol, operation, message in operations:
            with self.subTest(symbol=symbol), patch.object(_win32, symbol, return_value=0):
                with patch.object(_win32.c, "get_last_error", return_value=5):
                    with self.assertRaisesRegex(WindowError, message) as error:
                        operation()
                    self.assertEqual(error.exception.code, ErrorCode.ACCESS_DENIED)
        with patch.object(_win32, "_cursor", return_value=True):
            with patch.object(_win32, "_from_point", return_value=None):
                self.assertIsNone(backend.cursor_window())
        with patch.multiple(
            _win32,
            _window_info=lambda *_: True,
            _dpi=lambda *_: 0,
        ):
            with self.assertRaisesRegex(WindowError, "DPI is unavailable"):
                backend.geometry(101)


@unittest.skipUnless(sys.platform == "win32", "requires Windows")
class WindowsIntegrationTests(unittest.TestCase):
    def test_real_top_level_windows_and_process(self):
        import ctypes
        import time
        from ctypes import wintypes

        from autopilot_studio import _win32

        user = ctypes.WinDLL("user32", use_last_error=True)
        user.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        user.CreateWindowExW.restype = wintypes.HWND
        user.DestroyWindow.argtypes = [wintypes.HWND]
        user.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user.DispatchMessageW.restype = ctypes.c_ssize_t
        user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        title = f"AutoPilot test {uuid4()}"
        handles = set()

        def create(x):
            hwnd = user.CreateWindowExW(
                0, "BUTTON", title, 0x10CF0000, x, 35, 430, 270, None, None, None, None
            )
            if not hwnd:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.add(hwnd)
            return hwnd

        def wait_state(manager, window, state):
            deadline = time.monotonic() + 2
            message = wintypes.MSG()
            while time.monotonic() < deadline:
                while user.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
                    user.DispatchMessageW(ctypes.byref(message))
                if manager.inspect(window).state == state:
                    return
                time.sleep(0.01)
            self.fail(f"Window did not enter {state}")

        try:
            first, second = create(45), create(510)
            with WindowManager() as manager:
                exe = Path(sys.executable).name
                self.assertEqual(
                    manager.select_process(os.getpid()).executable.casefold(), exe.casefold()
                )
                self.assertEqual(
                    [p.pid for p in manager.find_processes(pid=os.getpid(), exe=exe)], [os.getpid()]
                )
                found = manager.find_windows(title=title, pid=os.getpid(), exe=exe)
                self.assertEqual({candidate.handle for candidate in found}, handles)
                window = manager.select(manager.find_windows(hwnd=first)[0])
                self.assertGreater(manager.inspect(window).window.client_bounds.width, 0)
                position = Rect(65, 75, 450, 310, CoordinateSpace(CoordinateOrigin.SCREEN))
                manager.move_resize(window, position)
                self.assertEqual(manager.inspect(window).bounds, position)
                user.ShowWindow(first, 3)
                wait_state(manager, window, WindowState.MAXIMIZED)
                manager.minimize(window)
                wait_state(manager, window, WindowState.MINIMIZED)
                manager.restore(window)
                # Windows can restore a minimized, previously maximized window to maximized.
                wait_state(manager, window, WindowState.MAXIMIZED)
                user.ShowWindow(first, 1)
                wait_state(manager, window, WindowState.NORMAL)
                user.ShowWindow(first, 0)
                self.assertEqual(manager.inspect(window).state, WindowState.HIDDEN)
                user.ShowWindow(first, 1)
                self.assertTrue(_win32._move_resize(first, -1, 0, 0, 0, 0, 0x13))
                hit = manager.inspect(window).bounds

                def cursor_at_fixture(pointer):
                    point = ctypes.cast(pointer, ctypes.POINTER(wintypes.POINT)).contents
                    point.x, point.y = hit.left + 100, hit.top + 100
                    return True

                with patch.object(_win32, "_cursor", side_effect=cursor_at_fixture):
                    pointed = manager.select_at_cursor()
                self.assertEqual(pointed.handle, first)
                self.assertTrue(user.DestroyWindow(first))
                handles.remove(first)
                with self.assertRaises(WindowError) as error:
                    manager.inspect(window)
                self.assertEqual(error.exception.code, ErrorCode.TARGET_UNAVAILABLE)
                replacement = manager.select(manager.find_windows(title=title, hwnd=second)[0])
                self.assertNotEqual(replacement.window_id, window.window_id)
        finally:
            for hwnd in handles:
                user.DestroyWindow(hwnd)

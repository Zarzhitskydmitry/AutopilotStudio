import os
import sys
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from autopilot_studio.contracts import (
    Click,
    CoordinateOrigin,
    CoordinateSpace,
    Drag,
    ErrorCode,
    Input,
    InputMode,
    InstanceId,
    KeyChord,
    KeyPress,
    KeySequence,
    MouseButton,
    MouseMove,
    Point,
    Press,
    Scroll,
    TextInput,
)
from autopilot_studio.input import EventKind, InputController, InputEvent
from autopilot_studio.windows import WindowError, WindowManager


class InputTests(unittest.TestCase):
    def setUp(self):
        self.windows = Mock()
        self.native = Mock()
        self.native.send.side_effect = len
        self.native.foreground.return_value = 912
        self.native.hit.return_value = 912
        self.window = self.windows.inspect.return_value.window
        self.window.handle = 912
        self.point = Point(0, 0, CoordinateSpace(CoordinateOrigin.SCREEN))
        self.windows.convert_point.side_effect = lambda _, point, space: Point(
            point.x, point.y, space
        )
        self.controller = InputController(self.windows, self.native)
        self.owner = InstanceId(uuid4())

    def command(self, action, mode=InputMode.ACTIVE):
        return Input(self.window, mode, action, self.owner)

    def test_existing_keypress_is_sent_to_the_selected_foreground_window(self):
        self.native.foreground.return_value = 912
        self.assertIsNone(self.controller.execute(self.command(KeyPress("A"))))
        events = self.native.send.call_args.args[0]
        self.assertEqual([(e.value, e.up) for e in events], [(65, False), (65, True)])

    def test_invalid_target_or_unsupported_background_sends_nothing(self):
        self.native.foreground.return_value = 913
        point = Point(0, 0, CoordinateSpace(CoordinateOrigin.SCREEN))
        with self.assertRaises(WindowError) as error:
            self.controller.execute(self.command(Click(point)))
        self.assertEqual(error.exception.code, ErrorCode.TARGET_UNAVAILABLE)
        with self.assertRaises(WindowError) as error:
            self.controller.execute(self.command(KeyPress("A"), InputMode.BACKGROUND))
        self.assertEqual(error.exception.code, ErrorCode.UNSUPPORTED)
        self.native.send.assert_not_called()

    def test_partial_submission_releases_its_new_hold(self):
        self.native.foreground.return_value = 912
        self.native.send.side_effect = [1, 1]
        with self.assertRaises(WindowError):
            self.controller.execute(self.command(KeyPress("A")))
        cleanup = self.native.send.call_args.args[0]
        self.assertEqual([(e.value, e.up) for e in cleanup], [(65, True)])

    def test_timing_chord_and_sequence(self):
        sequence = KeySequence(
            (KeyPress("B", Press.DOWN), KeyPress("B", Press.UP), KeyChord(("Ctrl", "A"), 0.02)),
            interval=0.01,
        )
        with patch("autopilot_studio.input.sleep") as delay:
            self.controller.execute(self.command(sequence))
        batches = [item.args[0] for item in self.native.send.call_args_list]
        self.assertEqual(
            [[(e.value, e.up) for e in events] for events in batches],
            [[(66, False)], [(66, True)], [(17, False), (65, False)], [(65, True), (17, True)]],
        )
        self.assertEqual([x.args[0] for x in delay.call_args_list], [0.01, 0.01, 0.02])

    def test_unicode_surrogates(self):
        self.controller.execute(self.command(TextInput("Ж🙂")))
        events = self.native.send.call_args.args[0]
        self.assertEqual([e.value for e in events[::2]], [0x416, 0xD83D, 0xDE42])
        self.assertTrue(all(e.kind is EventKind.UNICODE and e.up for e in events[1::2]))

    def test_click_drag_move_and_scroll(self):
        end = Point(-50, 20, self.point.space)
        with patch("autopilot_studio.input.sleep"):
            self.controller.execute(self.command(Click(self.point, MouseButton.RIGHT, count=2)))
            self.controller.execute(self.command(Click(self.point, hold=0.01)))
            self.controller.execute(self.command(Drag(self.point, end, duration=0.04)))
            self.native.cursor.return_value = end
            self.controller.execute(self.command(MouseMove(self.point, duration=0.04)))
            self.controller.execute(self.command(Scroll(end, -120, horizontal=True)))
        events = [e for batch in self.native.send.call_args_list for e in batch.args[0]]
        self.assertEqual(sum(e.kind is EventKind.BUTTON and e.value == 2 for e in events), 4)
        self.assertTrue(any(e.kind is EventKind.MOVE and e.point == end for e in events))
        self.assertEqual(events[-1], InputEvent(EventKind.HWHEEL, -120))

    def test_rejects_invalid_plans_before_sending(self):
        for action in (
            KeyPress("bad"),
            KeyPress("A", Press.UP, 1),
            KeyChord(("A", "A")),
            KeySequence(()),
            TextInput(""),
            TextInput("\ud800"),
            Click(self.point, count=3),
            Scroll(self.point, 0),
            MouseMove(self.point, -1),
        ):
            with self.subTest(action=action), self.assertRaises(WindowError) as error:
                self.controller.execute(self.command(action))
            self.assertEqual(error.exception.code, ErrorCode.INVALID_REQUEST)
        self.native.send.assert_not_called()

    def test_background_requires_explicit_capability_and_never_uses_physical_input(self):
        adapter = Mock()
        command = self.command(KeyPress("A"), InputMode.BACKGROUND)
        controller = InputController(self.windows, self.native, adapter)
        adapter.supports.return_value = False
        with self.assertRaises(WindowError):
            controller.execute(command)
        adapter.execute.assert_not_called()
        adapter.supports.return_value = True
        controller.execute(command)
        adapter.execute.assert_called_once_with(command)
        self.native.send.assert_not_called()

    def test_occlusion_and_cleanup_failure(self):
        self.native.hit.return_value = 913
        with self.assertRaises(WindowError):
            self.controller.execute(self.command(Click(self.point)))
        self.native.send.assert_not_called()
        self.native.send.side_effect = [1, 0]
        with self.assertRaisesRegex(WindowError, "cleanup"):
            self.controller.execute(self.command(KeyPress("A")))

    def test_frame_and_unsupported_platform_are_explicit_errors(self):
        from dataclasses import replace

        with self.assertRaises(WindowError) as error:
            self.controller.execute(replace(self.command(KeyPress("A")), frame=Mock()))
        self.assertEqual(error.exception.code, ErrorCode.STALE_FRAME)
        with patch("autopilot_studio.input.sys.platform", "linux"), self.assertRaises(WindowError):
            InputController(self.windows)


@unittest.skipUnless(sys.platform == "win32", "requires Win32")
class Win32EncodingTests(unittest.TestCase):
    def test_encoding_uses_signed_wheel_and_virtual_desktop(self):
        from autopilot_studio import _input_win32 as win

        with patch.object(win, "_metrics", side_effect=[-1000, -50, 2000, 100]):
            point = Point(-500, 0, CoordinateSpace(CoordinateOrigin.SCREEN))
            native = win._encode(InputEvent(EventKind.MOVE, point=point))
        self.assertEqual(native.payload.mouse.dwFlags, 0xC001)
        self.assertLess(native.payload.mouse.dx, native.payload.mouse.dy)
        with patch.object(win, "_metrics", side_effect=[0, 0, 100, 100]):
            with self.assertRaises(WindowError):
                win._encode(InputEvent(EventKind.MOVE, point=point))
        wheel = win._encode(InputEvent(EventKind.HWHEEL, -120)).payload.mouse
        self.assertEqual((wheel.dwFlags, wheel.mouseData), (0x1000, 2**32 - 120))
        with patch.object(win, "_cursor", return_value=0), self.assertRaises(WindowError):
            win.Win32Input().cursor()
        with patch.object(win, "_foreground", return_value=None):
            self.assertIsNone(win.Win32Input().foreground())
        with patch.object(win, "_from_point", return_value=None):
            self.assertIsNone(win.Win32Input().hit(point))

    def test_native_adapter_prepares_events_and_reports_the_os_count(self):
        import ctypes
        from ctypes import wintypes

        from autopilot_studio import _input_win32 as win

        self.assertIsInstance(InputController(Mock())._active, win.Win32Input)
        adapter = win.Win32Input()
        with patch.object(win, "_foreground", return_value=101):
            self.assertEqual(adapter.foreground(), 101)
        screen = CoordinateSpace(CoordinateOrigin.SCREEN)
        point = Point(-50, 25, screen)
        with patch.object(win, "_from_point", return_value=102):
            with patch.object(win, "_ancestor", return_value=101):
                self.assertEqual(adapter.hit(point), 101)

        def cursor(buffer):
            value = ctypes.cast(buffer, ctypes.POINTER(wintypes.POINT)).contents
            value.x, value.y = point.x, point.y
            return True

        with patch.object(win, "_cursor", side_effect=cursor):
            self.assertEqual(adapter.cursor(), point)
        with patch.object(win, "_send", return_value=2) as send:
            batch = (
                InputEvent(EventKind.UNICODE, ord("Ж")),
                InputEvent(EventKind.BUTTON, 4, up=True),
                InputEvent(EventKind.KEY, 37, up=True),
            )
            self.assertEqual(adapter.send(batch), 2)
        count, events, size = send.call_args.args
        self.assertEqual((count, size), (3, ctypes.sizeof(win._Input)))
        self.assertEqual(events[0].payload.keyboard.wScan, ord("Ж"))
        self.assertEqual(events[1].payload.mouse.dwFlags, 0x0040)
        self.assertEqual(events[2].payload.keyboard.dwFlags, 0x0003)


@unittest.skipUnless(
    sys.platform == "win32" and os.getenv("INPUT01_LIVE") == "1",
    "requires an interactive Windows desktop and explicit INPUT01_LIVE=1",
)
class Win32DeliveryTests(unittest.TestCase):
    def test_events_reach_only_the_test_window(self):
        import ctypes
        import tkinter as tk

        from autopilot_studio._input_win32 import Win32Input

        native = Win32Input()
        cursor = native.cursor()
        root = tk.Tk()
        self.addCleanup(root.destroy)
        user = ctypes.WinDLL("user32")
        user.SetPhysicalCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        self.addCleanup(user.SetPhysicalCursorPos, cursor.x, cursor.y)
        title = f"AutoPilot INPUT-01 fixture {uuid4()}"
        root.title(title)
        root.geometry("480x320+150+100")
        root.attributes("-topmost", True)
        entry = tk.Entry(root)
        entry.pack(fill="x")
        surface = tk.Canvas(root)
        surface.pack(fill="both", expand=True)
        observed = []
        for widget, item, label in (
            (entry, "<KeyPress>", "key-down"),
            (entry, "<KeyRelease>", "key-up"),
            (surface, "<ButtonPress-1>", "mouse-down"),
            (surface, "<ButtonRelease-1>", "mouse-up"),
            (surface, "<B1-Motion>", "drag"),
            (surface, "<MouseWheel>", "wheel"),
        ):
            widget.bind(item, lambda event, tag=label: observed.append((tag, event.keysym)))
        root.update()
        entry.focus_force()
        root.update()
        with WindowManager() as windows:
            window = windows.select(windows.find_windows(title=title, pid=os.getpid())[0])
            user.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            user.SetForegroundWindow(window.handle)
            deadline = time.monotonic() + 25
            while native.foreground() != window.handle and time.monotonic() < deadline:
                root.update()
                time.sleep(0.02)
            self.assertEqual(native.foreground(), window.handle)
            entry.focus_force()
            root.update()
            self.assertIs(root.focus_get(), entry)
            controller = InputController(windows)
            owner = InstanceId(uuid4())
            screen = CoordinateSpace(CoordinateOrigin.SCREEN)
            client = windows.inspect(window).client_screen_bounds
            start = Point(client.left + 60, client.top + 85, screen)
            end = Point(start.x + 70, start.y + 35, screen)

            def execute(action):
                controller.execute(Input(window, InputMode.ACTIVE, action, owner))
                deadline = time.monotonic() + 0.06
                while time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.005)

            execute(KeyPress("F6", Press.DOWN))
            execute(KeyPress("F6", Press.UP))
            execute(KeyChord(("Ctrl", "A")))
            execute(TextInput("Ж"))
            self.assertEqual(entry.get(), "Ж")
            execute(MouseMove(end))
            execute(MouseMove(start, 0.05))
            execute(Click(start, count=2))
            self.assertEqual(sum(kind == "mouse-down" for kind, _ in observed), 2)
            self.assertEqual(sum(kind == "mouse-up" for kind, _ in observed), 2)
            execute(Drag(start, end, duration=0.1))
            execute(Scroll(end, 120))
            for tag in ("key-down", "key-up", "mouse-down", "mouse-up", "drag", "wheel"):
                self.assertIn(tag, {kind for kind, _ in observed})
            self.assertIn(("key-down", "F6"), observed)
            self.assertIn(("key-up", "F6"), observed)

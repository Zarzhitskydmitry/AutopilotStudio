import os
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Barrier, Event
from unittest.mock import Mock, patch
from uuid import uuid4

from autopilot_studio.contracts import (
    Click,
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    Input,
    InputMode,
    InstanceId,
    KeyPress,
    KeySequence,
    Point,
    Press,
)
from autopilot_studio.input import InputController
from autopilot_studio.input_queue import InputQueue
from autopilot_studio.windows import WindowError, WindowManager


class InputQueueTests(unittest.TestCase):
    def setUp(self):
        windows = Mock()
        self.window = windows.inspect.return_value.window
        self.window.handle = 912
        self.native = Mock()
        self.native.foreground.return_value = 912
        self.native.is_down.return_value = False
        self.native.send.side_effect = len
        self.queue = InputQueue(InputController(windows, self.native), capacity=1)
        self.addCleanup(self.queue.close)
        self.a, self.b = InstanceId(uuid4()), InstanceId(uuid4())

    def submit(self, owner, action, **kwargs):
        return self.queue.submit(Input(self.window, InputMode.ACTIVE, action, owner), **kwargs)

    def events(self):
        return [
            (event.value, event.up)
            for call in self.native.send.call_args_list
            for event in call.args[0]
        ]

    def assert_code(self, code, method, *args):
        with self.assertRaises(WindowError) as raised:
            method(*args)
        self.assertEqual(raised.exception.code, code)

    def test_fifo_between_clients(self):
        sent = Event()
        proceed = Event()

        def send(events):
            sent.set()
            self.assertTrue(proceed.wait(2))
            return len(events)

        self.native.send.side_effect = send
        first = self.submit(self.a, KeySequence((KeyPress("A"), KeyPress("B"))))
        try:
            self.assertTrue(sent.wait(2))
            second = self.submit(self.b, KeyPress("C"))
        finally:
            proceed.set()
        first.result(2)
        second.result(2)
        self.assertEqual(
            self.events(),
            [(65, False), (65, True), (66, False), (66, True), (67, False), (67, True)],
        )

    def test_expired_permission_while_waiting_does_not_send_input(self):
        from autopilot_studio._permissions import PermissionBroker, TrustMode
        from autopilot_studio.contracts import ProjectId, RunError

        entered, proceed = Event(), Event()
        clock = [0.0]
        lease = PermissionBroker(clock=lambda: clock[0]).issue(
            self.b, ProjectId(uuid4()), TrustMode.USER, deadline=1
        )

        def send(events):
            entered.set()
            self.assertTrue(proceed.wait(2))
            return len(events)

        self.native.send.side_effect = send
        first = self.submit(self.a, KeyPress("A"))
        try:
            self.assertTrue(entered.wait(2))
            second = self.submit(self.b, KeyPress("B"), authorize=lambda: lease.check("desktop"))
            clock[0] = 1
        finally:
            proceed.set()
        first.result(2)
        with self.assertRaises(RunError) as error:
            second.result(2)
        self.assertEqual(error.exception.code, ErrorCode.ACCESS_DENIED)
        self.assertEqual(self.events(), [(65, False), (65, True)])

    def test_owner_cleanup_and_admission(self):
        self.submit(self.a, KeyPress("A", Press.DOWN)).result(2)
        self.submit(self.b, KeyPress("B", Press.DOWN)).result(2)
        self.queue.stop_owner(self.a).result(2)
        self.assert_code(ErrorCode.CANCELLED, self.submit, self.a, KeyPress("C"))
        self.assertEqual(self.events(), [(65, False), (66, False), (65, True)])
        self.submit(self.b, KeyPress("B", Press.UP)).result(2)
        self.assertEqual(self.events()[-1], (66, True))

    def test_emergency_interrupts_wait_and_bypasses_capacity(self):
        started = Event()
        self.native.send.side_effect = lambda events: (started.set(), len(events))[1]
        active = self.submit(self.a, KeyPress("A", hold=30))
        self.assertTrue(started.wait(2))
        pending = self.submit(self.b, KeyPress("B"))
        self.assert_code(ErrorCode.QUEUE_FULL, self.submit, self.b, KeyPress("C"))
        stop = self.queue.emergency_stop()
        self.assertIs(stop, self.queue.emergency_stop())
        stop.result(2)
        self.assert_code(ErrorCode.CANCELLED, active.result, 2)
        self.assert_code(ErrorCode.CANCELLED, pending.result, 2)
        self.assert_code(ErrorCode.CANCELLED, self.submit, self.b, KeyPress("B"))
        self.queue.resume()
        self.assert_code(ErrorCode.CANCELLED, self.submit, self.a, KeyPress("C"))
        self.submit(InstanceId(uuid4()), KeyPress("C")).result(2)
        self.assertEqual(self.events(), [(65, False), (65, True), (67, False), (67, True)])

    def test_execution_timeout_releases_hold(self):
        call = self.submit(self.a, KeyPress("A", hold=30), timeout=0.1)
        self.assert_code(ErrorCode.EXECUTION_TIMEOUT, call.result, 2)
        self.assertEqual(self.events(), [(65, False), (65, True)])
        self.assert_code(ErrorCode.CANCELLED, self.submit, self.a, KeyPress("A"))

    def test_failed_release_keeps_ownership_and_blocks_resume(self):
        self.native.send.side_effect = [1, 0, 1]
        self.submit(self.a, KeyPress("A", Press.DOWN)).result(2)
        self.assert_code(ErrorCode.TARGET_UNAVAILABLE, self.queue.emergency_stop().result, 2)
        self.assert_code(ErrorCode.CANCELLED, self.queue.resume)
        self.queue.emergency_stop().result(2)
        self.queue.resume()
        self.assertEqual(self.events(), [(65, False), (65, True), (65, True)])

    def test_does_not_release_foreign_or_preexisting_keys(self):
        self.submit(self.a, KeyPress("A", Press.DOWN)).result(2)
        self.assert_code(
            ErrorCode.ACCESS_DENIED, self.submit(self.b, KeyPress("A", Press.UP)).result, 2
        )
        self.native.is_down.return_value = True
        self.assert_code(
            ErrorCode.ACCESS_DENIED,
            self.submit(InstanceId(uuid4()), KeyPress("B")).result,
            2,
        )
        self.assertEqual(self.events(), [(65, False)])

    def test_partial_batch_releases_only_accepted_events(self):
        self.native.send.side_effect = [1, 1]
        self.assert_code(ErrorCode.TARGET_UNAVAILABLE, self.submit(self.a, KeyPress("A")).result, 2)
        self.assertEqual(self.events(), [(65, False), (65, True), (65, True)])

    def test_mouse_hold_blocks_other_commands_and_owner_failure_releases_it(self):
        point = Point(0, 0, CoordinateSpace(CoordinateOrigin.SCREEN))
        self.native.hit.return_value = self.window.handle
        self.queue._controller._windows.convert_point.return_value = point
        self.submit(self.a, Click(point, press=Press.DOWN)).result(2)
        self.assert_code(ErrorCode.ACCESS_DENIED, self.submit(self.b, KeyPress("B")).result, 2)
        self.native.foreground.return_value = 0
        self.assert_code(ErrorCode.TARGET_UNAVAILABLE, self.submit(self.a, KeyPress("A")).result, 2)
        self.assertEqual(self.events(), [(0, False), (1, False), (1, True)])

    def test_owner_stop_preserves_another_clients_pending_command(self):
        started = Event()
        self.native.send.side_effect = lambda events: (started.set(), len(events))[1]
        active = self.submit(self.a, KeyPress("A", hold=30))
        self.assertTrue(started.wait(2))
        other = self.submit(self.b, KeyPress("B"))
        with self.assertRaises(TimeoutError):
            other.result(0)
        self.queue.stop_owner(self.a).result(2)
        self.assert_code(ErrorCode.CANCELLED, active.result, 2)
        other.result(2)
        self.assertEqual(self.events(), [(65, False), (65, True), (66, False), (66, True)])

    def test_owner_stop_drops_its_pending_command(self):
        started = Event()
        self.native.send.side_effect = lambda events: (started.set(), len(events))[1]
        self.submit(self.a, KeyPress("A", hold=30))
        self.assertTrue(started.wait(2))
        pending = self.submit(self.a, KeyPress("B"))
        self.queue.stop_owner(self.a).result(2)
        self.assert_code(ErrorCode.CANCELLED, pending.result, 2)
        self.assertEqual(self.events(), [(65, False), (65, True)])

    def test_hold_cannot_leak_into_a_different_window(self):
        self.window.window_id = uuid4()
        self.submit(self.a, KeyPress("A", Press.DOWN)).result(2)
        other = Mock(window_id=uuid4(), handle=912)
        call = self.queue.submit(Input(other, InputMode.ACTIVE, KeyPress("B"), self.b))
        self.assert_code(ErrorCode.ACCESS_DENIED, call.result, 2)
        self.assertEqual(self.events(), [(65, False)])

    def test_failed_execution_and_cleanup_preserve_both_errors(self):
        self.native.send.side_effect = [1, 0, 1]
        call = self.submit(self.a, KeyPress("A"))
        with self.assertRaises(WindowError) as raised:
            call.result(2)
        self.assertEqual(raised.exception.code, ErrorCode.TARGET_UNAVAILABLE)
        self.assertIsInstance(raised.exception.__cause__, WindowError)
        self.queue.stop_owner(self.a).result(2)
        self.assertEqual(self.events()[-1], (65, True))

    def test_owner_stop_can_retry_failed_cleanup(self):
        self.native.send.side_effect = [1, 0, 1]
        self.submit(self.a, KeyPress("A", Press.DOWN)).result(2)
        self.assert_code(ErrorCode.TARGET_UNAVAILABLE, self.queue.stop_owner(self.a).result, 2)
        self.queue.stop_owner(self.a).result(2)
        self.assertEqual(self.events(), [(65, False), (65, True), (65, True)])

    def test_rejects_bad_configuration_background_and_submissions_after_close(self):
        with self.assertRaises(ValueError):
            InputQueue(self.queue._controller, capacity=0)
        with self.assertRaises(ValueError):
            self.submit(self.a, KeyPress("A"), timeout=float("inf"))
        self.assert_code(
            ErrorCode.UNSUPPORTED,
            self.queue.submit,
            Input(self.window, InputMode.BACKGROUND, KeyPress("A"), self.a),
        )
        self.assert_code(ErrorCode.CANCELLED, self.queue.resume)
        self.queue.close()
        self.assert_code(ErrorCode.CANCELLED, self.submit, self.a, KeyPress("A"))
        self.assert_code(ErrorCode.CANCELLED, self.queue.stop_owner, self.a)


@unittest.skipUnless(sys.platform == "win32", "requires Win32 bindings")
class HotkeyTests(unittest.TestCase):
    def test_register_dispatch_and_unregister_on_the_same_thread(self):
        from autopilot_studio import _hotkey_win32 as hotkey

        observed = Event()
        queue = Mock()
        queue.emergency_stop.side_effect = observed.set

        def read(message, *_):
            message._obj.wParam = 1
            return True

        with (
            patch.object(hotkey, "_register", return_value=True) as register,
            patch.object(hotkey, "_peek", side_effect=read),
            patch.object(hotkey, "_unregister", return_value=True) as unregister,
            hotkey.EmergencyHotkey(queue, hotkey.HotkeyModifiers.CTRL, 0x78),
        ):
            self.assertTrue(observed.wait(2))
        register.assert_called_once_with(None, 1, 0x4002, 0x78)
        unregister.assert_called_once_with(None, 1)

    def test_reports_invalid_options_and_registration_failure(self):
        from autopilot_studio import _hotkey_win32 as hotkey

        queue = Mock()
        with self.assertRaises(ValueError):
            hotkey.EmergencyHotkey(queue, hotkey.HotkeyModifiers(0), 0x78)
        with self.assertRaises(ValueError):
            hotkey.EmergencyHotkey(queue, hotkey.HotkeyModifiers.CTRL, 0x7B)
        with patch.object(hotkey, "_register", return_value=False), self.assertRaises(WindowError):
            hotkey.EmergencyHotkey(queue, hotkey.HotkeyModifiers.CTRL, 0x78)
        queue.emergency_stop.assert_not_called()

    def test_listener_failure_requests_stop_and_surfaces_on_close(self):
        from autopilot_studio import _hotkey_win32 as hotkey

        with (
            patch.object(hotkey, "_register", return_value=True),
            patch.object(hotkey, "_peek", side_effect=RuntimeError("test listener failure")),
            patch.object(hotkey, "_unregister", return_value=False),
        ):
            queue = Mock()
            listener = hotkey.EmergencyHotkey(queue, hotkey.HotkeyModifiers.CTRL, 0x78)
            with self.assertRaises(WindowError):
                listener.close()
        queue.emergency_stop.assert_called_once()


@unittest.skipUnless(
    sys.platform == "win32" and os.getenv("INPUT02_LIVE") == "1",
    "requires an interactive Windows desktop and explicit INPUT02_LIVE=1",
)
class WindowsQueueTests(unittest.TestCase):
    def test_two_clients_and_global_stop_in_the_fixture_window(self):
        import ctypes
        import tkinter as tk

        from autopilot_studio._hotkey_win32 import EmergencyHotkey, HotkeyModifiers
        from autopilot_studio._input_win32 import Win32Input
        from autopilot_studio.input import EventKind, InputEvent

        root = tk.Tk()
        self.addCleanup(root.destroy)
        title = f"AutoPilot INPUT-02 fixture {uuid4()}"
        root.title(title)
        root.geometry("480x320+150+100")
        root.attributes("-topmost", True)
        observed = []
        root.bind("<KeyPress>", lambda event: observed.append((event.keysym, False)))
        root.bind("<KeyRelease>", lambda event: observed.append((event.keysym, True)))
        root.update()
        root.focus_force()
        root.update()
        native = Win32Input()
        a, b = InstanceId(uuid4()), InstanceId(uuid4())

        def pump_until(predicate, timeout=5):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                root.update()
                if predicate():
                    return
                time.sleep(0.01)
            self.fail(f"Timed out while waiting for fixture events: {observed}")

        def finish(ticket):
            pump_until(ticket.done)
            ticket.result(0)

        with WindowManager() as windows:
            window = windows.select(windows.find_windows(title=title, pid=os.getpid())[0])
            user = ctypes.WinDLL("user32")
            user.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            user.SetForegroundWindow(window.handle)
            pump_until(lambda: native.foreground() == window.handle, timeout=45)
            queue = InputQueue(InputController(windows, native))
            hotkey = None
            start = Barrier(2)

            def submit(owner, action):
                return queue.submit(Input(window, InputMode.ACTIVE, action, owner))

            def client(owner, keys):
                start.wait(2)
                return submit(owner, KeySequence(tuple(KeyPress(key) for key in keys), 0.05))

            try:
                with ThreadPoolExecutor(2) as clients:
                    first = clients.submit(client, a, ("F6", "F7"))
                    second = clients.submit(client, b, ("F8", "F9"))
                    finish(first.result(2))
                    finish(second.result(2))
                pump_until(lambda: len(observed) >= 8)
                order = [key for key, up in observed if not up]
                self.assertIn(order, [["F6", "F7", "F8", "F9"], ["F8", "F9", "F6", "F7"]])
                observed.clear()
                finish(submit(a, KeyPress("F6", Press.DOWN)))
                finish(submit(b, KeyPress("F7", Press.DOWN)))
                pump_until(lambda: len(observed) >= 2)
                finish(queue.stop_owner(a))
                pump_until(lambda: ("F6", True) in observed)
                self.assertNotIn(("F7", True), observed)
                with self.assertRaises(WindowError) as stopped:
                    submit(a, KeyPress("F8"))
                self.assertEqual(stopped.exception.code, ErrorCode.CANCELLED)

                hotkey = EmergencyHotkey(queue, HotkeyModifiers.CTRL | HotkeyModifiers.SHIFT, 0x79)
                running = submit(b, KeyPress("F8", hold=30))
                pump_until(lambda: ("F8", False) in observed)
                pending = submit(b, KeyPress("F9"))
                combo = (0x11, 0x10, 0x79)
                self.assertEqual(native.foreground(), window.handle)
                self.assertFalse(
                    any(native.is_down(InputEvent(EventKind.KEY, key)) for key in combo)
                )
                queued = tuple(InputEvent(EventKind.KEY, key) for key in combo)
                queued += tuple(InputEvent(EventKind.KEY, key, True) for key in reversed(combo))
                self.assertEqual(native.send(queued), len(queued))
                pump_until(lambda: ("F8", True) in observed and ("F7", True) in observed)
                self.assertNotIn(("F9", False), observed)
                for ticket in (running, pending):
                    with self.assertRaises(WindowError) as cancelled:
                        ticket.result(2)
                    self.assertEqual(cancelled.exception.code, ErrorCode.CANCELLED)
                finish(queue.emergency_stop())
                queue.resume()
                finish(submit(InstanceId(uuid4()), KeyPress("F9")))
                pump_until(lambda: ("F9", True) in observed)
            finally:
                try:
                    if hotkey is not None:
                        hotkey.close()
                finally:
                    finish(queue.emergency_stop())
                    queue.close()

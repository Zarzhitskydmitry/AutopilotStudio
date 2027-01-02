import ctypes
import io
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import Future
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from autopilot_studio import ipc
from autopilot_studio._desktop_broker import DesktopBroker, DesktopGrant, DesktopOwner
from autopilot_studio.capture import CaptureMethod
from autopilot_studio.contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    FrameRef,
    InstanceId,
    InstanceState,
    KeyChord,
    KeyPress,
    KeySequence,
    OperationError,
    Point,
    Press,
    ProjectId,
    Rect,
    Scroll,
    TextInput,
)
from autopilot_studio.desktop import ManagedDesktop, _action_data, _decode_action
from autopilot_studio.dispatcher import RuntimeClient
from autopilot_studio.input_queue import InputTicket
from autopilot_studio.performance import MIB, PROFILES
from autopilot_studio.runtime import RunError, RunManager, RunSpec
from autopilot_studio.windows import WindowError


class DesktopContracts(unittest.TestCase):
    def test_denies_invalid_grants_and_limits_desktop_work(self):
        with patch("autopilot_studio._desktop_broker.WindowManager") as factory:
            broker = DesktopBroker()
            self.addCleanup(broker.close)
            owner = InstanceId(uuid4())
            with self.assertRaises(ValueError):
                DesktopGrant(("fixture",))
            scope = DesktopOwner(DesktopGrant(("fixture",), True, True))
            scope.pending = Future()
            with self.assertRaisesRegex(RunError, "One desktop"):
                broker.submit(owner, scope, "select", {"title": "fixture", "pid": None})
            scope.pending = None
            scope.cancel.set()
            with self.assertRaisesRegex(RunError, "revoked"):
                broker._call(owner, scope, "select", {})
            scope.cancel.clear()
            with self.assertRaises(ValueError):
                broker._call(owner, scope, "select", {"title": "fixture", "pid": True})
            factory.return_value.find_windows.return_value = ()
            with self.assertRaises(RunError) as missing:
                broker._call(owner, scope, "select", {"title": "fixture", "pid": None})
            self.assertEqual(missing.exception.code, ErrorCode.TARGET_UNAVAILABLE)
            scope.windows = {uuid4(): Mock() for _ in range(16)}
            with self.assertRaisesRegex(RunError, "binding limit"):
                broker._call(owner, scope, "select", {"title": "fixture", "pid": None})
            target = str(next(iter(scope.windows)))
            with self.assertRaises(ValueError):
                broker._call(owner, scope, "input", {"id": None, "timeout": 1})
            with self.assertRaises(ValueError):
                broker._call(owner, scope, "input", {"id": target, "timeout": 0})
            with self.assertRaisesRegex(RunError, "independent guard"):
                broker._call(
                    owner,
                    scope,
                    "input",
                    {"id": target, "timeout": 1, "action": ["key", "F6", "tap", 0]},
                )
            with self.assertRaisesRegex(RunError, "not granted"):
                broker._call(owner, scope, "unknown", {"id": target, "timeout": 1})
            for name in ("input", "capture"):
                with patch.object(scope.cancel, "is_set", side_effect=[False, True]):
                    with self.assertRaisesRegex(RunError, "revoked"):
                        broker._call(
                            owner,
                            scope,
                            name,
                            {"id": target, "timeout": 1, "action": ["key", "F6", "tap", 0]},
                        )
            broker._capture = Mock()
            fake = FrameRef(
                uuid4(),
                datetime.now(timezone.utc),
                "wgc",
                Rect(0, 0, 10, 10, CoordinateSpace(CoordinateOrigin.SCREEN)),
            )
            scope.frames = {uuid4(): fake for _ in range(128)}
            with self.assertRaisesRegex(RunError, "Release a previous frame"):
                broker._call(owner, scope, "capture", {"id": target, "timeout": 1})
            broker._capture.describe.side_effect = WindowError(ErrorCode.CANCELLED, "cancel")
            with self.assertRaisesRegex(WindowError, "cancel"):
                broker._call(owner, scope, "capture", {"id": target, "timeout": 1})
            broker._capture.describe.side_effect = [
                WindowError(ErrorCode.STALE_FRAME, "expired")
            ] * 128
            broker._capture.describe.side_effect = [
                *broker._capture.describe.side_effect,
                SimpleNamespace(width=10, height=10),
            ]
            broker._capture.capture.return_value = fake
            broker._call(owner, scope, "capture", {"id": target, "timeout": 1})
            self.assertEqual(tuple(scope.frames), (fake.frame_id,))

    def test_wire_actions_and_client_results(self):
        screen = CoordinateSpace(CoordinateOrigin.SCREEN)
        point = Point(-10, 4, screen)
        from autopilot_studio.contracts import Click, Drag, MouseMove

        for value in (
            KeyPress("F6", Press.DOWN),
            KeyChord(("Ctrl", "A")),
            KeySequence((KeyPress("B"),)),
            TextInput("пример"),
            Click(point),
            MouseMove(point),
            Drag(point, point),
            Scroll(point, -120, True),
        ):
            with self.subTest(value=value):
                self.assertEqual(value, _decode_action(_action_data(value), uuid4()))
        for invalid in (
            ["key", "A", "up", True],
            ["click", [True, 1, "screen"], "left", "tap", 1, 0, 0],
            ["move", [3, 5, "frame"], 0],
            ["sequence", [["move", [3, 5, "screen"], 0]], 0],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                _decode_action(invalid, uuid4())
        with patch("autopilot_studio.desktop.request") as request:
            window_id, frame_id = uuid4(), uuid4()
            request.side_effect = [
                {"id": str(window_id)},
                {},
                {"id": str(frame_id), "width": 20, "height": 30, "source": "wgc"},
                {},
            ]
            desktop = ManagedDesktop()
            window = desktop.select("fixture", pid=8)
            self.assertEqual(window.id, window_id)
            desktop.send(window, KeyPress("F6"))
            frame = desktop.capture(window)
            self.assertEqual((frame.id, frame.width, frame.height), (frame_id, 20, 30))
            desktop.release(frame)
            self.assertEqual(
                [call.args[0] for call in request.call_args_list],
                ["desktop.select", "desktop.input", "desktop.capture", "desktop.release"],
            )

    def test_broker_cleans_windows_frames_and_input_by_owner(self):
        with (
            patch("autopilot_studio._desktop_broker.WindowManager") as window_factory,
            patch("autopilot_studio._desktop_broker.CaptureService") as capture_factory,
            patch("autopilot_studio._desktop_broker.InputQueue") as queue_factory,
        ):
            broker = DesktopBroker(Mock(), limits=PROFILES["eco"])
            self.addCleanup(broker.close)
            windows = window_factory.return_value
            capture = capture_factory.return_value
            queue = queue_factory.return_value
            target = windows.select.return_value
            target.window_id = uuid4()
            fixture = SimpleNamespace(title="fixture")
            windows.find_windows.return_value = (fixture,)
            windows.inspect.return_value = fixture
            frame_id = uuid4()
            capture.capture.return_value = FrameRef(
                frame_id,
                datetime.now(timezone.utc),
                "wgc",
                Rect(0, 0, 20, 30, CoordinateSpace(CoordinateOrigin.SCREEN)),
            )
            capture.describe.return_value = SimpleNamespace(width=20, height=30)
            owner, other = InstanceId(uuid4()), InstanceId(uuid4())
            grant = DesktopGrant(("fixture",), True, True)
            context, peer = DesktopOwner(grant), DesktopOwner(grant)

            def call(name, data, identity=owner, scope=context):
                return broker.submit(identity, scope, name, data).result(3)

            with self.assertRaises(RunError):
                call("select", {"title": "different", "pid": None})
            selected = call("select", {"title": "fixture", "pid": None})
            with self.assertRaises(RunError):
                call("capture", {**selected, "timeout": 1}, other, peer)
            frame = call("capture", {**selected, "timeout": 1})
            capture_factory.assert_called_once_with(
                windows,
                method=CaptureMethod.GDI,
                total_bytes=64 * MIB,
                owner_bytes=24 * MIB,
                max_fps=12,
            )
            self.assertEqual(frame["id"], str(frame_id))
            with self.assertRaises(RunError):
                call("release", {"id": str(frame_id)}, other, peer)
            self.assertEqual(
                call("input", {**selected, "timeout": 1, "action": ["key", "F6", "tap", 0]}), {}
            )
            call("release", {"id": str(frame_id)})
            capture.release.assert_called_once_with(owner, capture.capture.return_value)
            broker.revoke(owner, context)
            with self.assertRaisesRegex(RunError, "revoked"):
                call("capture", {**selected, "timeout": 1})
            broker.finish(owner, context, 2)
            windows.release.assert_called_once_with(target)
            capture.release_owner.assert_called_once_with(owner)
            queue.stop_owner.assert_called_once_with(owner)
            queue.forget_owner.assert_called_once_with(owner)
            queue.stop_owner.return_value.result.assert_called_once()
            self.assertIs(broker.emergency_stop(), queue.emergency_stop.return_value)
            broker.allow_launch()
            broker.allow_launch()
            queue.resume.assert_called_once()

    @unittest.skipUnless(sys.platform == "win32", "requires Windows adapter")
    def test_guard_does_not_release_unaccepted_input(self):
        from autopilot_studio._desktop_watchdog import WatchdogInput, _event, _event_data
        from autopilot_studio.input import EventKind, InputEvent

        down = InputEvent(EventKind.KEY, 122)
        other = InputEvent(EventKind.KEY, 123)
        native = Mock()
        native.send.side_effect = [1, 0, 1]
        guard = WatchdogInput(native)
        self.assertEqual(guard.send((down, other)), 1)
        self.assertTrue(guard.cleanup())
        self.assertEqual(native.send.call_args.args[0], (InputEvent(EventKind.KEY, 122, True),))
        mouse = InputEvent(
            EventKind.MOVE, point=Point(42, -60, CoordinateSpace(CoordinateOrigin.SCREEN))
        )
        self.assertEqual(_event(_event_data(mouse)), mouse)


@unittest.skipUnless(sys.platform == "win32", "requires Windows adapter")
class WatchdogContracts(unittest.TestCase):
    def test_guard_does_not_send_without_input_lease_and_reports_failed_release(self):
        from autopilot_studio import _desktop_watchdog as guard

        with TemporaryDirectory() as directory:
            path = Path(directory) / "safety"
            job, native = Mock(), Mock()
            writer = io.BytesIO()
            call = ipc.Request(uuid4(), "send", {"events": [["key", 122, False, None]]})
            shutdown = ipc.Request(uuid4(), "shutdown", {})
            packets = ipc.encode(call) + ipc.encode(shutdown)
            with patch.object(guard._run_pipe, "Listener", side_effect=OSError):
                guard._serve_guard(job, path, io.BytesIO(packets), writer, native)
            writer.seek(0)
            self.assertEqual(ipc.read(writer).error.code, ErrorCode.TARGET_UNAVAILABLE)
            native.send.assert_not_called()
            native.send.side_effect = [1, *([0] * 6)]
            with patch.object(guard._run_pipe, "Listener"):
                with self.assertRaisesRegex(RuntimeError, "not confirmed"):
                    guard._serve_guard(job, path, io.BytesIO(packets), io.BytesIO(), native)
            self.assertEqual(path.read_bytes(), b"pending\n")
            invalid = (("send", {"events": False}), ("unknown", {}))
            for name, payload in invalid:
                request = ipc.Request(uuid4(), name, payload)
                with patch.object(guard._run_pipe, "Listener"), self.assertRaises(ValueError):
                    guard._serve_guard(
                        job, path, io.BytesIO(ipc.encode(request)), io.BytesIO(), Mock()
                    )

    def test_watchdog_wire_owns_holds_and_terminates_on_dispatcher_loss(self):
        from autopilot_studio import _desktop_watchdog as guard
        from autopilot_studio.input import EventKind, InputEvent

        with TemporaryDirectory() as directory:
            path = Path(directory) / "state"
            job, native = Mock(), Mock()
            native.foreground.return_value = 10
            native.send.return_value = 1
            messages = [
                ipc.Request(uuid4(), "heartbeat", {}),
                ipc.Request(uuid4(), "send", {"target": 99, "events": [["key", 122, False, None]]}),
                ipc.Request(uuid4(), "send", {"target": 10, "events": [["key", 122, False, None]]}),
            ]
            writer = io.BytesIO()
            with patch.object(guard._run_pipe, "Listener") as lease:
                guard._serve_guard(
                    job, path, io.BytesIO(b"".join(map(ipc.encode, messages))), writer, native
                )
            self.assertEqual(path.read_bytes(), b"blocked\n")
            job.terminate.assert_called_once()
            lease.return_value.close.assert_called_once()
            self.assertEqual(
                native.send.call_args_list[0].args[0], (InputEvent(EventKind.KEY, 122),)
            )
            self.assertEqual(
                native.send.call_args_list[1].args[0], (InputEvent(EventKind.KEY, 122, True),)
            )
            writer.seek(0)
            self.assertIsInstance(ipc.read(writer), ipc.Success)
            self.assertEqual(ipc.read(writer).error.code, ErrorCode.TARGET_UNAVAILABLE)
            self.assertEqual(ipc.read(writer).result, {"count": 1})
            stopped = Event()
            job.terminate.side_effect = stopped.set

            class BlockingStream:
                def read(self, size):
                    if not stopped.wait(2):
                        raise TimeoutError("Heartbeat did not expire")
                    return b""

            job.reset_mock()
            with patch.object(guard, "_HEARTBEAT", 0.01):
                guard._serve_guard(job, path, BlockingStream(), io.BytesIO(), native)
            self.assertTrue(stopped.is_set())
            self.assertEqual(path.read_bytes(), b"blocked\n")

    def test_adapter_and_guard_startup_protocol(self):
        from autopilot_studio import _desktop_watchdog as guard
        from autopilot_studio.input import EventKind, InputEvent

        with TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            args = ["fixture", "10", str(state), "runtime"]
            state.with_suffix(".armed").write_bytes(b"old")
            with (
                patch.object(guard.sys, "argv", args),
                patch.object(guard._run_pipe, "Listener") as lease,
                patch.object(guard, "ProcessJob") as job,
                patch.object(guard, "_serve_guard") as serve,
                patch.object(guard.sys, "stdin", SimpleNamespace(buffer=io.BytesIO())),
                patch.object(guard.sys, "stdout", SimpleNamespace(buffer=io.BytesIO())),
            ):
                self.assertEqual(guard.main(), 0)
                self.assertFalse(state.with_suffix(".armed").exists())
                self.assertEqual(state.read_bytes(), b"pending\n")
                serve.assert_called_once()
                job.return_value.close.assert_called_once()
                lease.return_value.close.assert_called_once()
            writer, reader = io.BytesIO(), io.BytesIO()
            real_read = ipc.read

            def answer(_):
                writer.seek(0)
                requests = tuple(iter(lambda: real_read(writer), None))
                request = requests[-1]
                if request.name == "send" and request.arguments.get("target") == 99:
                    return ipc.Failure(
                        request.request_id, OperationError(ErrorCode.TARGET_UNAVAILABLE, "fake")
                    )
                return ipc.Success(request.request_id, {"count": 1})

            with (
                patch.object(guard.subprocess, "Popen") as process,
                patch.object(guard, "Win32Input") as native,
                patch.object(guard.ipc, "read", side_effect=answer),
            ):
                process.return_value.stdin = writer
                process.return_value.stdout = reader
                adapter = guard.DesktopWatchdog(state, "runtime")
                event = InputEvent(EventKind.KEY, 122)
                self.assertEqual(adapter.send((event,)), 1)
                self.assertIs(
                    adapter.hit(Point(0, 0, CoordinateSpace(CoordinateOrigin.SCREEN))),
                    native.return_value.hit.return_value,
                )
                adapter.is_down(event)
                adapter.cursor()
                adapter.foreground()
                with self.assertRaisesRegex(WindowError, "fake"):
                    adapter.send_checked(
                        SimpleNamespace(window=SimpleNamespace(handle=99)), (event,)
                    )
                adapter.close(clean=True)

    def test_guard_normal_shutdown_is_not_an_emergency(self):
        from autopilot_studio import _desktop_watchdog as guard

        with TemporaryDirectory() as directory:
            path = Path(directory) / "safety"
            job = Mock()
            guard._serve_guard(
                job,
                path,
                io.BytesIO(ipc.encode(ipc.Request(uuid4(), "shutdown", {}))),
                io.BytesIO(),
                Mock(),
            )
            job.terminate.assert_not_called()
            job.wait_empty.assert_called_once()
            self.assertFalse(path.exists())


@unittest.skipUnless(sys.platform == "win32", "requires Windows process jobs")
class EmergencyTests(unittest.TestCase):
    def test_emergency_waits_for_the_global_input_cleanup_result(self):
        for failure in (None, WindowError(ErrorCode.TARGET_UNAVAILABLE, "release refused")):
            with self.subTest(failure=failure), RunManager() as manager:
                ticket = InputTicket()
                manager._broker = Mock()
                manager._broker.emergency_stop.return_value = ticket
                op = manager.emergency_stop()
                self.assertFalse(manager.operation(op).done)
                if failure is None:
                    ticket._completion.set_result(None)
                    self.assertIsNone(manager.wait_operation(op, timeout=1).error)
                    manager.allow_launch()
                    manager._broker.allow_launch.assert_called_once()
                else:
                    ticket._completion.set_exception(failure)
                    self.assertIsNotNone(manager.wait_operation(op, timeout=1).error)
                    with self.assertRaises(RunError):
                        manager.allow_launch()

    def test_emergency_remains_blocked_after_failed_state_write(self):
        from autopilot_studio._safety_state import write_state

        with TemporaryDirectory() as directory:
            state = Path(directory) / "safety"
            with patch("autopilot_studio._safety_state.os.fsync", side_effect=OSError):
                with self.assertRaises(OSError):
                    write_state(state, b"pending\n")
                self.assertEqual(list(state.parent.iterdir()), [])
            with RunManager(safety_path=state) as manager:
                with patch.object(manager, "_persist_safety", side_effect=[None, OSError]):
                    result = manager.wait_operation(manager.emergency_stop(), timeout=1)
                    self.assertIsNotNone(result.error)
                with self.assertRaises(RunError):
                    manager.allow_launch()
            with RunManager(safety_path=state) as manager:
                with patch.object(manager, "_persist_safety", side_effect=OSError):
                    self.assertIsNotNone(
                        manager.wait_operation(manager.emergency_stop(), timeout=1).error
                    )
            with RunManager(safety_path=state) as manager:
                manager.wait_operation(manager.emergency_stop(), timeout=1)
                with patch.object(manager, "_persist_safety", side_effect=OSError):
                    with self.assertRaisesRegex(RunError, "persist launch"):
                        manager.allow_launch()
            with patch.object(Path, "open", side_effect=PermissionError):
                with RunManager(safety_path=state) as manager:
                    with self.assertRaises(RunError):
                        manager.allow_launch()

    def test_worker_ipc_dispatches_desktop_requests_from_its_own_scope(self):
        with (
            TemporaryDirectory() as directory,
            RunManager() as manager,
            patch("autopilot_studio._desktop_broker.WindowManager") as factory,
        ):
            windows = factory.return_value
            windows.find_windows.return_value = (SimpleNamespace(title="fixture"),)
            script = Path(directory) / "ipc_fixture.py"
            script.write_text(
                """
import sys
from autopilot_studio._script_worker import request
from autopilot_studio.api import ManagedDesktop, RunError
desktop = ManagedDesktop()
if sys.argv[1] == "allowed":
    window = desktop.select("fixture")
    for fields, code in (({}, "invalid_request"),
                         ({"id": "00000000-0000-0000-0000-000000000000"}, "access_denied")):
        try:
            request("desktop.capture", fields)
        except RunError as error:
            assert error.code == code
        else:
            raise AssertionError("Invalid resource request was accepted")
else:
    try:
        desktop.select("fixture")
    except RunError as error:
        assert error.code == "access_denied"
    else:
        raise AssertionError("Missing grant was accepted")
print("verified", flush=True)
""",
                encoding="utf-8",
            )
            for value, grant in (
                ("denied", DesktopGrant()),
                ("allowed", DesktopGrant(("fixture",), capture=True)),
            ):
                result = manager.wait_operation(
                    manager.start(
                        RunSpec(
                            ProjectId(uuid4()),
                            script,
                            (value,),
                            trusted=True,
                            capture_output=True,
                            desktop=grant,
                        )
                    ),
                    timeout=5,
                )
                end = time.monotonic() + 6
                while not manager.info(result.instance_id).cleanup_confirmed:
                    self.assertLess(time.monotonic(), end)
                    time.sleep(0.01)
                self.assertIn(
                    "verified", [item.text for item in manager.journal(result.instance_id)]
                )
            windows.release.assert_called_once_with(windows.select.return_value)

    def test_emergency_is_idempotent_and_requires_explicit_permission(self):
        with TemporaryDirectory() as directory, RunManager() as manager:
            path = Path(directory) / "fixture.py"
            path.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
            spec = RunSpec(ProjectId(uuid4()), path, trusted=True)
            operation = manager.wait_operation(manager.start(spec), timeout=5)
            stop = manager.emergency_stop()
            self.assertEqual(stop, manager.emergency_stop())
            with self.assertRaises(RunError) as blocked:
                manager.start(spec)
            self.assertEqual(blocked.exception.code, ErrorCode.ACCESS_DENIED)
            self.assertIsNone(manager.wait_operation(stop, timeout=8).error)
            info = manager.info(operation.instance_id)
            self.assertTrue(info.cleanup_confirmed)
            self.assertEqual(info.status.state, InstanceState.STOPPED)
            manager.allow_launch()
            self.assertIsNone(manager.wait_operation(manager.start(spec), timeout=5).error)

    def test_persistent_stop_marker_and_script_watchdog(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.py"
            path.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
            state = Path(directory) / "state"
            spec = RunSpec(ProjectId(uuid4()), path, trusted=True, run_timeout=0.3)
            with RunManager(safety_path=state) as manager:
                running = manager.wait_operation(manager.start(spec), timeout=5)
                end = time.monotonic() + 6
                while manager.info(running.instance_id).status.state != InstanceState.FAILED:
                    self.assertLess(time.monotonic(), end)
                    time.sleep(0.01)
                info = manager.info(running.instance_id)
                self.assertEqual(info.error.code, ErrorCode.EXECUTION_TIMEOUT)
                self.assertTrue(info.cleanup_confirmed)
                manager.wait_operation(manager.emergency_stop(), timeout=6)
            with RunManager(safety_path=state) as recovered:
                with self.assertRaises(RunError):
                    recovered.start(spec)
                recovered.allow_launch()
            state.write_bytes(b"damaged")
            with RunManager(safety_path=state) as uncertain:
                with self.assertRaises(RunError):
                    uncertain.allow_launch()
                self.assertIsNotNone(
                    uncertain.wait_operation(uncertain.emergency_stop(), timeout=6).error
                )


@unittest.skipUnless(
    sys.platform == "win32" and os.getenv("RUN03_LIVE") == "1",
    "requires interactive Windows and explicit RUN03_LIVE=1",
)
class WindowsBrokerTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk

        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.namespace = "run03-" + uuid4().hex[:12]
        self.project = str(uuid4())
        self.root = tk.Tk()
        self.addCleanup(self.root.destroy)
        self.second = tk.Toplevel(self.root)
        suffix = uuid4().hex[:8]
        self.root.title(f"AutoPilot RUN-03 first {suffix}")
        self.second.title(f"AutoPilot RUN-03 second {suffix}")
        self.root.geometry("300x140+160+160")
        self.second.geometry("300x140+490+160")
        for window in (self.root, self.second):
            window.attributes("-topmost", True)
            tk.Entry(window).pack()
        self.root.update()
        self.user = ctypes.WinDLL("user32")
        self.user.GetForegroundWindow.restype = ctypes.c_void_p
        self.user.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        self.on_escape = self.user.GetForegroundWindow()
        self.addCleanup(self.user.SetForegroundWindow, self.on_escape)

    def activate(self, window):
        from autopilot_studio.windows import WindowManager

        with WindowManager() as windows:
            candidate = windows.find_windows(title=window.title(), pid=os.getpid())[0]
        window.lift()
        window.focus_force()
        self.user.SetForegroundWindow(candidate.handle)
        self.eventually(lambda: self.user.GetForegroundWindow() == candidate.handle, timeout=30)
        return candidate.handle

    def eventually(self, condition, *, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if result := condition():
                return result
            time.sleep(0.02)
        self.fail("Windows fixture did not reach the expected condition")

    @contextmanager
    def dispatcher(self, *, hotkey="off"):
        environment = os.environ.copy()
        environment["AUTOPILOT_STUDIO_STATE_DIR"] = str(self.directory)
        environment["AUTOPILOT_EMERGENCY_HOTKEY"] = hotkey
        process = subprocess.Popen(
            [
                sys._base_executable,
                "-B",
                "-m",
                "autopilot_studio.dispatcher",
                "--namespace",
                self.namespace,
                "_serve",
                "--idle",
                "5",
            ],
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:

            def connect():
                try:
                    return RuntimeClient(namespace=self.namespace, timeout=1, autostart=False)
                except OSError:
                    if process.poll() is not None:
                        self.fail(process.stderr.read().decode(errors="replace"))
                    return None

            with self.eventually(connect) as client:
                yield client, process
        except Exception as error:
            if process.poll() is not None:
                error.add_note(process.stderr.read().decode(errors="replace"))
            raise
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=8)
            process.stderr.close()

    def start(self, client, name, source, *windows):
        script = self.directory / f"{name}.py"
        script.write_text(source, encoding="utf-8")
        operation = client.call(
            "start",
            {
                "script": str(script),
                "trusted": True,
                "project_id": self.project,
                "args": [window.title() for window in windows],
                "capture_output": True,
                "desktop": {
                    "titles": [window.title() for window in windows],
                    "input": True,
                    "capture": True,
                },
            },
        )
        done = self.result(client, operation)
        self.assertIsNone(done["error"])
        return done["instance_id"]

    def result(self, client, operation):
        def find():
            result = client.call("get_operation", {"operation_id": str(operation)})
            return result if result["done"] else None

        return self.eventually(find)

    def journal(self, client, instance):
        entries = client.call("journal", {"instance_id": instance})["entries"]
        return [entry["text"] for entry in entries if entry["kind"] == "output"]

    def test_one_run_captures_two_windows_and_detects_loss(self):
        closed = self.directory / "window-closed"
        with self.dispatcher() as (client, _):
            instance = self.start(
                client,
                "capture",
                """
import sys, time
from pathlib import Path
from autopilot_studio.api import ManagedDesktop, RunError
desktop = ManagedDesktop()
first = desktop.select(sys.argv[1])
second = desktop.select(sys.argv[2])
assert desktop.capture(first).width > 0
assert desktop.capture(second).height > 0
print("two frames", flush=True)
while not Path("window-closed").exists():
    time.sleep(.025)
try:
    desktop.capture(second)
except RunError as error:
    assert error.code == "target_unavailable"
else:
    raise AssertionError("Lost window was captured")
print("lost target", flush=True)
""",
                self.root,
                self.second,
            )
            self.eventually(lambda: "two frames" in self.journal(client, instance))
            self.second.destroy()
            self.root.update()
            closed.touch()
            self.eventually(lambda: "lost target" in self.journal(client, instance))
            self.eventually(
                lambda: client.call("info", {"instance_id": instance})["cleanup_confirmed"]
            )

    def test_two_windows_and_hotkey_release_owned_resources(self):
        from autopilot_studio._input_win32 import Win32Input
        from autopilot_studio.input import EventKind, InputEvent

        key = InputEvent(EventKind.KEY, 0x7A)  # F11
        native = Win32Input()
        self.activate(self.root)
        with self.dispatcher(hotkey="ctrl+shift+f10") as (client, _):
            first = self.start(
                client,
                "hold",
                """
import sys, time
from autopilot_studio.api import KeyPress, ManagedDesktop, Press
d = ManagedDesktop()
w = d.select(sys.argv[1])
frame = d.capture(w)
assert frame.width > 0
d.send(w, KeyPress("F11", Press.DOWN))
print("owned", flush=True)
time.sleep(40)
""",
                self.root,
            )
            self.eventually(lambda: "owned" in self.journal(client, first))
            self.assertTrue(native.is_down(key))
            self.activate(self.second)
            second = self.start(
                client,
                "other",
                """
import sys, time
from autopilot_studio.api import KeyPress, ManagedDesktop, RunError
d = ManagedDesktop()
w = d.select(sys.argv[1])
frame = d.capture(w)
try:
    d.send(w, KeyPress("F8"))
except RunError as error:
    assert error.code == "access_denied"
else:
    raise AssertionError("Conflicting input was delivered")
d.release(frame)
print("conflict refused", flush=True)
time.sleep(40)
""",
                self.second,
            )
            self.eventually(lambda: "conflict refused" in self.journal(client, second))
            self.assertTrue(native.is_down(key))
            keys = (0x11, 0x10, 0x79)
            self.assertFalse(
                any(native.is_down(InputEvent(EventKind.KEY, value)) for value in keys)
            )
            accepted = native.send(tuple(InputEvent(EventKind.KEY, value) for value in keys))
            try:
                self.assertEqual(accepted, 3)
                self.eventually(
                    lambda: client.call("info", {"instance_id": first})["cleanup_confirmed"]
                )
            finally:
                if accepted:
                    native.send(
                        tuple(InputEvent(EventKind.KEY, v, True) for v in reversed(keys[:accepted]))
                    )
            self.eventually(
                lambda: client.call("info", {"instance_id": second})["cleanup_confirmed"]
            )
            self.assertFalse(native.is_down(key))
            with RuntimeClient(
                namespace=self.namespace, emergency=True, autostart=False
            ) as priority:
                self.assertIsNone(self.result(client, priority.call("emergency-stop"))["error"])
            self.assertTrue(client.call("allow-launch", {"confirm": True})["allowed"])

    def test_dispatcher_crash_releases_key_and_persists_block(self):
        from autopilot_studio._input_win32 import Win32Input
        from autopilot_studio.input import EventKind, InputEvent

        key = InputEvent(EventKind.KEY, 0x7A)
        native = Win32Input()
        self.activate(self.root)
        with self.dispatcher() as (client, process):
            instance = self.start(
                client,
                "crash",
                """
import subprocess, sys, time
from autopilot_studio.api import KeyPress, ManagedDesktop, Press
d = ManagedDesktop()
w = d.select(sys.argv[1])
d.capture(w)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(50)"])
d.send(w, KeyPress("F11", Press.DOWN))
print(child.pid, flush=True)
time.sleep(50)
""",
                self.root,
            )
            child = int(self.eventually(lambda: next(iter(self.journal(client, instance)), None)))
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            kernel.OpenProcess.restype = ctypes.c_void_p
            kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            kernel.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = kernel.OpenProcess(0x00100000, False, child)
            self.assertTrue(handle)
            try:
                self.assertTrue(native.is_down(key))
                process.kill()
                process.wait(timeout=8)
                self.assertEqual(kernel.WaitForSingleObject(handle, 7000), 0)
                self.eventually(lambda: not native.is_down(key))
                self.eventually(
                    lambda: any(
                        marker.read_bytes() == b"blocked\n"
                        for marker in (self.directory / "safety").glob("*.state")
                    )
                )
            finally:
                kernel.CloseHandle(handle)
        with self.dispatcher() as (client, _):
            with self.assertRaises(RunError) as denied:
                client.call(
                    "start",
                    {
                        "script": str(self.directory / "crash.py"),
                        "trusted": True,
                        "project_id": self.project,
                    },
                )
            self.assertEqual(denied.exception.code, ErrorCode.ACCESS_DENIED)
            self.assertTrue(client.call("allow-launch", {"confirm": True})["allowed"])

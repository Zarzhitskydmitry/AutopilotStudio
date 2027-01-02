import hashlib
import os
import socket
import sys
import time
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import Mock, patch
from uuid import uuid4
from zipfile import ZipFile

from autopilot_studio._restricted_runtime import RestrictedRuntime, check_platform
from autopilot_studio.contracts import ErrorCode, RunError


class RestrictedBundleTests(unittest.TestCase):
    def test_worker_stdin_stays_disconnected_when_windows_denies_nul(self):
        from autopilot_studio import _script_worker

        with (
            patch.object(_script_worker, "os", wraps=os) as operating_system,
            patch.object(_script_worker, "open", side_effect=PermissionError, create=True),
            patch.object(_script_worker, "_writer"),
            patch.object(sys, "stdin"),
            patch.object(sys, "__stdin__"),
        ):
            operating_system.dup.side_effect = (101, 102)
            operating_system.fdopen.side_effect = (BytesIO(), BytesIO())
            self.assertEqual(_script_worker.main(), 2)  # No broker reply in this fixture.
            operating_system.close.assert_called_once_with(0)
            operating_system.dup2.assert_called_once_with(2, 1)
            self.assertIs(sys.stdin, sys.__stdin__)
            self.assertEqual(sys.stdin.read(), "")
            sys.stdin.close()

    def test_digest_and_windows_path_validation(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "runtime.zip"
            destination = root / "stage"
            destination.mkdir()
            with ZipFile(archive, "w") as bundle:
                bundle.writestr("Lib/..\\outside.py", b"pass")
            runtime = RestrictedRuntime(archive, "0" * 64)
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                runtime._copy_runtime(destination)
            runtime = RestrictedRuntime(archive, hashlib.sha256(archive.read_bytes()).hexdigest())
            with self.assertRaisesRegex(ValueError, "Invalid restricted runtime entry"):
                runtime._copy_runtime(destination)
            self.assertEqual(list(destination.iterdir()), [])

    def test_incomplete_or_ambiguous_runtime_is_rejected(self):
        fixtures = (
            (("bootstrap.py",), "Unexpected restricted runtime file"),
            (("project/start.py",), "Unexpected restricted runtime directory"),
            (("Lib/Example.py", "lib/example.py"), "Duplicate restricted runtime file"),
            (("Lib/", "Lib/site-packages/unused.py"), "Incomplete restricted runtime archive"),
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for index, (names, error) in enumerate(fixtures):
                with self.subTest(names=names):
                    archive = root / f"runtime-{index}.zip"
                    destination = root / f"stage-{index}"
                    destination.mkdir()
                    with ZipFile(archive, "w") as bundle:
                        for name in names:
                            bundle.writestr(name, b"pass")
                    runtime = RestrictedRuntime(
                        archive, hashlib.sha256(archive.read_bytes()).hexdigest()
                    )
                    with self.assertRaisesRegex(ValueError, error):
                        runtime._copy_runtime(destination)

    def test_runtime_limits_and_unsupported_platform_fail_closed(self):
        with patch("autopilot_studio._restricted_runtime.sys.platform", "linux"):
            with self.assertRaises(RunError) as platform:
                check_platform()
            self.assertEqual(platform.exception.code, ErrorCode.UNSUPPORTED)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "runtime.zip"
            script = root / "entry.py"
            script.write_bytes(b"pass")
            with ZipFile(archive, "w") as bundle:
                bundle.writestr("Lib/example.py", b"pass")
            runtime = RestrictedRuntime(archive, hashlib.sha256(archive.read_bytes()).hexdigest())
            with patch("autopilot_studio._restricted_runtime._MAX_ARCHIVE", 1):
                with self.assertRaisesRegex(ValueError, "archive is too large"):
                    runtime._copy_runtime(root)
            with patch("autopilot_studio._restricted_runtime._MAX_EXPANDED", 1):
                with self.assertRaisesRegex(ValueError, "exceeds the extraction limits"):
                    runtime._copy_runtime(root)
            with (
                patch("autopilot_studio._restricted_runtime.check_platform"),
                patch("autopilot_studio._restricted_runtime._MAX_SCRIPT", 1),
            ):
                with self.assertRaises(RunError) as invocation:
                    runtime.stage(root, script)
            self.assertEqual(invocation.exception.code, ErrorCode.INVALID_REQUEST)

    @unittest.skipUnless(sys.platform == "win32", "requires the Windows version API")
    def test_unverified_windows_revision_rejects_restricted_mode(self):
        with patch("autopilot_studio._restricted_runtime._VERIFIED_WINDOWS", set()):
            with self.assertRaisesRegex(RunError, "unavailable on this Windows build"):
                check_platform()

    @unittest.skipUnless(sys.platform == "win32", "requires the Windows dispatcher")
    def test_supervisor_selects_only_the_verified_container_worker(self):
        from autopilot_studio import ipc
        from autopilot_studio._permissions import TrustMode
        from autopilot_studio.runtime import RunManager, RunSpec

        messages = (
            ipc.Hello(ipc.VERSION),
            ipc.Request(uuid4(), "ready", {}),
            ipc.Request(uuid4(), "finished", {"exception": ""}),
        )
        process = Mock(
            pid=42,
            stdin=BytesIO(),
            stdout=BytesIO(b"".join(ipc.encode(message) for message in messages)),
            stderr=None,
        )
        process.poll.return_value = process.wait.return_value = 0
        job = Mock()
        with (
            TemporaryDirectory() as directory,
            patch.object(RestrictedRuntime, "configured") as configured,
            patch("autopilot_studio.runtime.check_platform"),
            patch("autopilot_studio.runtime.subprocess.Popen") as unrestricted,
            patch("autopilot_studio._appcontainer_win32.Container") as container_factory,
        ):
            root = Path(directory)
            script = root / "example.py"
            script.write_bytes(b"pass")
            container = container_factory.return_value
            container.root = root / "isolated"
            container.launch.return_value = process, job
            configured.return_value.stage.return_value = container.root / "entry.py"
            with RunManager() as manager:
                with self.assertRaises(RunError) as incompatible:
                    manager.start(
                        RunSpec(
                            uuid4(), script, trust_mode=TrustMode.RESTRICTED, capture_output=True
                        )
                    )
                self.assertEqual(incompatible.exception.code, ErrorCode.UNSUPPORTED)
                configured.return_value.stage.side_effect = RunError(
                    ErrorCode.UNSUPPORTED, "Restricted CPython bundle failed verification"
                )
                denied = manager.start(RunSpec(uuid4(), script, trust_mode=TrustMode.RESTRICTED))
                rejected = manager.wait_operation(denied, timeout=5)
                self.assertEqual(rejected.error.code, ErrorCode.UNSUPPORTED)
                container.launch.assert_not_called()
                staging = Event()
                release = Event()

                def wait_for_cancel(*_):
                    staging.set()
                    self.assertTrue(release.wait(5))
                    return container.root / "entry.py"

                configured.return_value.stage.side_effect = wait_for_cancel
                cancelled = manager.start(RunSpec(uuid4(), script, trust_mode=TrustMode.RESTRICTED))
                try:
                    self.assertTrue(staging.wait(5))
                    manager.cancel_operation(cancelled)
                finally:
                    release.set()
                cancelled_result = manager.wait_operation(cancelled, timeout=5)
                self.assertEqual(cancelled_result.error.code, ErrorCode.CANCELLED)
                self.assertTrue(manager.info(cancelled_result.instance_id).cleanup_confirmed)
                container.launch.assert_not_called()
                configured.return_value.stage.reset_mock(side_effect=True)
                operation = manager.start(RunSpec(uuid4(), script, trust_mode=TrustMode.RESTRICTED))
                started = manager.wait_operation(operation, timeout=5)
                self.assertIsNone(started.error)
                deadline = time.monotonic() + 5
                while not manager.info(started.instance_id).cleanup_confirmed:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
            configured.return_value.stage.assert_called_once_with(container.root, script.resolve())
            container.launch.assert_called_once()
            self.assertEqual(container.launch.call_args.args[0], container.root / "python.exe")
            unrestricted.assert_not_called()
            self.assertEqual(container.close.call_count, 3)
            process.close.assert_called_once_with()


@unittest.skipUnless(
    sys.platform == "win32" and os.getenv("SEC02_PRODUCT_LIVE") == "1",
    "requires a provisioned CPython bundle and verified Windows",
)
class RestrictedDispatcherTests(unittest.TestCase):
    def test_bad_bundle_never_runs_the_user_script(self):
        from autopilot_studio._permissions import TrustMode
        from autopilot_studio.runtime import RunManager, RunSpec

        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, {"AUTOPILOT_RESTRICTED_RUNTIME_SHA256": "0" * 64}),
            RunManager() as manager,
        ):
            root = Path(directory)
            entry = root / "entry.py"
            marker = root / "ran.txt"
            entry.write_text(f"open({str(marker)!r}, 'w').close()", encoding="utf-8")
            operation = manager.start(RunSpec(uuid4(), entry, trust_mode=TrustMode.RESTRICTED))
            result = manager.wait_operation(operation, timeout=12)
            self.assertIsNotNone(result.error)
            self.assertEqual(result.error.code, ErrorCode.UNSUPPORTED)
            self.assertEqual(result.error.message, "Restricted CPython bundle failed verification")
            self.assertTrue(manager.info(result.instance_id).cleanup_confirmed)
            self.assertFalse(marker.exists())

    def test_real_dispatcher_starts_lpac_and_brokers_explicit_grants(self):
        from autopilot_studio._run_pipe import address
        from autopilot_studio.dispatcher import RuntimeClient, serve

        self.assertIsNotNone(RestrictedRuntime.configured())
        namespace = f"sec02-{uuid4().hex[:12]}"
        endpoint, _ = address(namespace)
        shutdown = Event()
        server = Thread(target=serve, args=(namespace,), kwargs={"shutdown": shutdown}, daemon=True)
        server.start()

        def finish_server():
            shutdown.set()
            server.join(timeout=12)
            self.assertFalse(server.is_alive(), "Dispatcher cleanup timed out")

        self.addCleanup(finish_server)
        deadline = time.monotonic() + 8
        while True:
            try:
                dispatcher = RuntimeClient(namespace=namespace, autostart=False)
            except FileNotFoundError:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            else:
                break
        with (
            TemporaryDirectory() as directory,
            socket.socket() as listener,
            dispatcher,
        ):
            root = Path(directory)
            outside = root / "private.txt"
            outside.write_text("synthetic private data", encoding="utf-8")
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                control, _ = listener.accept()
                control.close()

            script = root / "entry.py"
            script.write_text(
                f"""
import ctypes
import os
import subprocess
import sys
from pathlib import Path

assert Path(__file__).parent == Path.cwd()
assert sys.stdin.read() == ""
assert ctypes.windll.kernel32.GetCurrentProcessId() == os.getpid()
assert ctypes.CFUNCTYPE(ctypes.c_int)(lambda: 42)() == 42
try:
    user32 = ctypes.WinDLL("user32.dll", use_last_error=True)
except OSError as error:
    assert error.winerror in (5, 1114), error
else:
    user32.OpenInputDesktop.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    user32.OpenInputDesktop.restype = ctypes.c_void_p
    assert not user32.OpenInputDesktop(0, False, 1)

def denied(operation):
    try:
        operation()
    except PermissionError:
        return
    raise AssertionError("Private file accessible")

private = Path({str(outside)!r})
denied(private.read_bytes)
denied(lambda: private.write_bytes(b"unexpected"))
try:
    open({endpoint!r}, "rb").close()
except OSError:
    pass
else:
    raise AssertionError("Management channel accessible")
try:
    subprocess.run([sys.executable, "-V"], timeout=3, check=True)
except OSError as error:
    assert error.winerror in (5, 367), error
else:
    raise AssertionError("Child process started")
try:
    import socket
except ImportError as error:
    assert "WSAStartup" in str(error), error
else:
    try:
        with socket.create_connection(("127.0.0.1", {port}), timeout=2):
            raise AssertionError("Loopback access")
    except OSError:
        pass

from autopilot_studio.api import ErrorCode, ProjectChannel, RunError

channel = ProjectChannel("fixture")
assert channel.compare_exchange("probe", None, "ok") == 1
entry = channel.read("probe")
assert entry is not None and entry.revision == 1 and entry.value == "ok"
try:
    ProjectChannel("forbidden").read("probe")
except RunError as error:
    assert error.code == ErrorCode.ACCESS_DENIED
else:
    raise AssertionError("Broker allowed an ungranted namespace")
""",
                encoding="utf-8",
            )
            request = {
                "script": str(script),
                "project_id": str(uuid4()),
                "trust_mode": "restricted",
                "grants": {"fixture": ["read", "write"]},
            }
            with self.assertRaises(RunError) as incompatible:
                dispatcher.call("start", {**request, "capture_output": True})
            self.assertEqual(incompatible.exception.code, ErrorCode.UNSUPPORTED)

            operation = dispatcher.call("start", request)
            deadline = time.monotonic() + 35
            while True:
                ready = dispatcher.call("get_operation", {"operation_id": str(operation)})
                if ready["done"]:
                    break
                self.assertLess(time.monotonic(), deadline, ready)
                time.sleep(0.05)
            instance = {"instance_id": ready["instance_id"]}
            if ready["error"] is not None:
                self.fail(
                    f"Restricted worker did not become ready: {dispatcher.call('info', instance)}"
                )
            while True:
                result = dispatcher.call("info", instance)
                if result["cleanup_confirmed"]:
                    break
                self.assertLess(time.monotonic(), deadline, result)
                time.sleep(0.05)
            self.assertIsNone(result["error"], result)
            self.assertEqual(result["exit_code"], 0, result)
            permissions = dispatcher.call("permissions", instance)
            self.assertEqual(permissions["mode"], "restricted")
            self.assertEqual(
                [row["event"] for row in permissions["audit"]],
                ["issued", "allowed", "allowed", "denied"],
            )
            self.assertEqual(outside.read_text(encoding="utf-8"), "synthetic private data")
            listener.setblocking(False)
            with self.assertRaises(BlockingIOError):
                listener.accept()

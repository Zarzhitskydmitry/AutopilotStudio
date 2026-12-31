import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from uuid import uuid4

from autopilot_studio import ipc
from autopilot_studio.contracts import ErrorCode
from autopilot_studio.dispatcher import RuntimeClient, serve
from autopilot_studio.runtime import RunError


@unittest.skipUnless(
    sys.platform == "win32" and os.getenv("RUN01_LIVE") == "1",
    "requires Windows logon-local named pipes and explicit RUN01_LIVE=1",
)
class DispatcherTests(unittest.TestCase):
    def setUp(self):
        self.namespace = "run-test-" + uuid4().hex
        self.directory = Path(self.enterContext(TemporaryDirectory()))

    @contextmanager
    def service(self):
        stop = Event()
        thread = Thread(
            target=serve, args=(self.namespace,), kwargs={"shutdown": stop}, daemon=True
        )
        thread.start()
        try:
            self.connect().close()
            yield
        finally:
            stop.set()
            thread.join(8)
            self.assertFalse(thread.is_alive())

    def connect(self):
        until = time.monotonic() + 5
        while True:
            try:
                return RuntimeClient(namespace=self.namespace, autostart=False)
            except OSError as error:
                if getattr(error, "winerror", None) != 2 or time.monotonic() >= until:
                    raise
                time.sleep(0.02)

    def settled(self, client, operation):
        until = time.monotonic() + 8
        while time.monotonic() < until:
            result = client.call("get_operation", {"operation_id": str(operation)})
            if result["done"]:
                return result
            time.sleep(0.02)
        self.fail("Dispatcher did not finish the operation")

    def test_pipe_negotiates_and_reconnects_with_events_and_stable_operation_id(self):
        from autopilot_studio import _run_pipe

        script = self.directory / "run.py"
        script.write_text(
            "from autopilot_studio.runtime import checkpoint\n"
            "import time\n"
            "while True:\n"
            "    checkpoint()\n"
            "    time.sleep(.025)\n",
            encoding="utf-8",
        )
        with self.service():
            peer = _run_pipe.connect(_run_pipe.address(self.namespace))
            try:
                peer.deadline = time.monotonic() + 3
                ipc.write(peer, ipc.Hello(ipc.VERSION + 1))
                answer = ipc.read(peer)
                self.assertEqual(answer.error.code, ErrorCode.VERSION_MISMATCH)
            finally:
                peer.close()
            with self.connect() as client:
                snapshot = client.call("snapshot")
                with self.assertRaises(RunError) as malformed:
                    client.call(
                        "start",
                        {"script": str(script), "trusted": "yes", "project_id": str(uuid4())},
                    )
                self.assertEqual(malformed.exception.code, ErrorCode.INVALID_REQUEST)
                with self.assertRaises(RunError) as untrusted:
                    client.call("start", {"script": str(script), "project_id": str(uuid4())})
                self.assertEqual(untrusted.exception.code, ErrorCode.ACCESS_DENIED)
                operation = client.call(
                    "start", {"script": str(script), "trusted": True, "project_id": str(uuid4())}
                )
            with self.connect() as other, self.connect() as third:
                result = self.settled(other, operation)
                instance = result["instance_id"]
                self.assertEqual(other.call("snapshot"), third.call("snapshot"))
                events = other.call(
                    "events",
                    {"dispatcher_id": snapshot["dispatcher_id"], "after": snapshot["sequence"]},
                )["events"]
                self.assertEqual(
                    [event["sequence"] for event in events], list(range(1, len(events) + 1))
                )
                self.assertTrue(any(event["operation_id"] == str(operation) for event in events))
                self.assertEqual(
                    result, third.call("get_operation", {"operation_id": str(operation)})
                )
                self.assertEqual(third.call("info", {"instance_id": instance})["state"], "running")
                stop = other.call("stop", {"instance_id": instance})
                self.assertIsNone(self.settled(third, stop)["error"])
                self.assertEqual(third.call("info", {"instance_id": instance})["state"], "stopped")

    def test_two_first_connections_share_one_separate_dispatcher_and_it_exits_on_idle(self):
        from unittest.mock import patch

        from autopilot_studio import dispatcher

        launch = dispatcher._launch
        with patch.object(dispatcher, "_launch", side_effect=lambda name: launch(name, idle=0.35)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                one = pool.submit(RuntimeClient, namespace=self.namespace)
                two = pool.submit(RuntimeClient, namespace=self.namespace)
                with one.result(6) as first, two.result(6) as second:
                    snapshot = first.call("snapshot")
                    self.assertEqual(snapshot, second.call("snapshot"))
                    self.assertFalse(snapshot["instances"])
        time.sleep(0.7)
        with self.assertRaises(FileNotFoundError):
            RuntimeClient(namespace=self.namespace, autostart=False)

    def test_command_line_runs_against_the_same_dispatcher(self):
        from json import loads

        script = self.directory / "run.py"
        script.write_text(
            "from autopilot_studio.project import ProjectChannel\n"
            "channel = ProjectChannel('shared')\n"
            "assert channel.compare_exchange('flag', None, True) == 1\n"
            "assert channel.read('flag').value is True\n"
            "print('CLI fixture')\n",
            encoding="utf-8",
        )
        with self.service(), self.connect() as client:
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "autopilot_studio",
                    "run",
                    "--namespace",
                    self.namespace,
                    "start",
                    str(script),
                    "--trust",
                    "--project",
                    str(uuid4()),
                    "--capture-output",
                    "--grant",
                    "shared=read,write",
                ],
                check=True,
                capture_output=True,
                timeout=7,
                env=os.environ.copy(),
            )
            operation = loads(result.stdout)["operation_id"]
            done = self.settled(client, operation)
            self.assertIsNone(done["error"])
            instance = done["instance_id"]
            until = time.monotonic() + 4
            while time.monotonic() < until:
                if any(
                    entry["text"] == "CLI fixture"
                    for entry in client.call("journal", {"instance_id": instance})["entries"]
                ):
                    break
                time.sleep(0.02)
            else:
                self.fail("CLI script output was missing")

    def test_full_connection_limit_keeps_existing_sessions_alive(self):
        with self.service(), ExitStack() as stack:
            clients = [stack.enter_context(self.connect()) for _ in range(32)]
            with self.assertRaises(TimeoutError):
                RuntimeClient(namespace=self.namespace, autostart=False, timeout=0.12)
            self.assertEqual(clients[0].call("snapshot"), clients[-1].call("snapshot"))
            with RuntimeClient(
                namespace=self.namespace, emergency=True, autostart=False
            ) as priority:
                stopped = priority.call("emergency-stop")
            self.assertIsNone(self.settled(clients[0], stopped)["error"])
            self.assertTrue(clients[0].call("allow-launch", {"confirm": True})["allowed"])
            clients[-1].close()
            with self.connect() as resumed:
                self.assertEqual(resumed.call("snapshot"), clients[0].call("snapshot"))

    def test_dispatcher_crash_terminates_its_owned_worker(self):
        import ctypes as c
        from ctypes import wintypes as w

        script = self.directory / "blocking.py"
        script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
        process = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-m",
                "autopilot_studio.dispatcher",
                "--namespace",
                self.namespace,
                "_serve",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        handle = None
        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        kernel.OpenProcess.restype = w.HANDLE
        kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
        kernel.WaitForSingleObject.restype = w.DWORD
        kernel.CloseHandle.argtypes = [w.HANDLE]
        try:
            with self.connect() as client:
                launched = client.call(
                    "start", {"script": str(script), "trusted": True, "project_id": str(uuid4())}
                )
                instance = self.settled(client, launched)["instance_id"]
                pid = client.call("info", {"instance_id": instance})["pid"]
                handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
                self.assertTrue(handle)
                self.assertEqual(kernel.WaitForSingleObject(handle, 0), 258)
                process.kill()
                process.wait(timeout=5)
                self.assertEqual(kernel.WaitForSingleObject(handle, 5000), 0)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            if handle:
                kernel.CloseHandle(handle)

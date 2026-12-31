import asyncio
import os
import sys
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
from time import sleep as pause
from unittest.mock import patch
from uuid import uuid4

from autopilot_studio._project_state import ProjectState, parse_grants
from autopilot_studio.contracts import ErrorCode, InstanceState, ProjectId
from autopilot_studio.project import ProjectChannel, sleep, sleep_async
from autopilot_studio.runtime import RunError, RunManager, RunSpec


class ProjectStateTests(unittest.TestCase):
    def test_namespace_quotas_and_invalid_versions(self):
        state = ProjectState()
        project = ProjectId(uuid4())
        grants = parse_grants({"shared": ["write", "subscribe"]})

        def call(command, **fields):
            return state.call(project, grants, command, {"namespace": "shared", **fields})

        for i in range(128):
            self.assertEqual(call("write", key=str(i), revision=None, value=0), {"revision": i + 1})
        with self.assertRaises(RunError) as full:
            call("write", key="extra", revision=None, value=0)
        self.assertEqual(full.exception.code, ErrorCode.QUEUE_FULL)
        with self.assertRaises(RunError) as oversize:
            call("write", key="0", revision=1, value="a" * 8192)
        self.assertEqual(oversize.exception.code, ErrorCode.INVALID_REQUEST)
        for arguments in (
            ("event", {"after": True}),
            ("event", {"after": 1}),
            ("write", {"key": "0", "revision": 0, "value": 2}),
            ("unknown", {}),
        ):
            with self.subTest(arguments=arguments), self.assertRaises((ValueError, RunError)):
                call(arguments[0], **arguments[1])
        for _ in range(63):
            state.call(
                ProjectId(uuid4()),
                grants,
                "write",
                {"namespace": "shared", "key": "k", "revision": None, "value": 1},
            )
        with self.assertRaises(RunError) as full:
            state.call(
                ProjectId(uuid4()),
                grants,
                "write",
                {"namespace": "shared", "key": "k", "revision": None, "value": 1},
            )
        self.assertEqual(full.exception.code, ErrorCode.QUEUE_FULL)

    def test_compare_exchange_and_project_namespace_permissions(self):
        state = ProjectState()
        project, other = ProjectId(uuid4()), ProjectId(uuid4())
        grants = parse_grants({"shared": ["read", "write"], "other": ["read"]})

        def call(command, **fields):
            return state.call(project, grants, command, {"namespace": "shared", **fields})

        self.assertEqual(call("read", key="item"), {})
        self.assertEqual(call("write", key="item", revision=None, value=None), {"revision": 1})
        self.assertEqual(call("write", key="item", revision=None, value=2), {})
        self.assertEqual(call("read", key="item"), {"revision": 1, "value": None})
        self.assertEqual(call("delete", key="item", revision=2), {"deleted": False})
        self.assertEqual(call("delete", key="item", revision=1), {"deleted": True})
        self.assertEqual(call("write", key="item", revision=None, value=4), {"revision": 2})
        self.assertEqual(
            state.call(other, grants, "read", {"namespace": "shared", "key": "item"}), {}
        )
        with self.assertRaises(RunError) as denied:
            call("publish", topic="ready", value=True)
        self.assertEqual(denied.exception.code, ErrorCode.ACCESS_DENIED)
        with self.assertRaises(ValueError):
            call("read", key="item", project_id=str(other))

    def test_event_cursor_retention_and_permissions(self):
        state = ProjectState()
        project = ProjectId(uuid4())
        grants = parse_grants({"shared": ["publish", "subscribe"]})

        def call(command, **fields):
            return state.call(project, grants, command, {"namespace": "shared", **fields})

        self.assertEqual(call("cursor"), {"sequence": 0})
        self.assertEqual(call("event", after=0), {})
        for value in range(129):
            self.assertEqual(call("publish", topic="ready", value=value), {"sequence": value + 1})
        with self.assertRaises(RunError):
            call("event", after=0)
        self.assertEqual(call("cursor"), {"sequence": 129})
        self.assertEqual(
            call("event", after=128), {"sequence": 129, "topic": "ready", "value": 128}
        )
        self.assertEqual(call("event", after=129), {})

    def test_validation_and_unmanaged_api(self):
        for malformed in ([], {"shared": []}, {"shared": ["unknown"]}, {"": ["write"]}):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                parse_grants(malformed)
        with self.assertRaisesRegex(RuntimeError, "managed script"):
            ProjectChannel("shared").read("item")
        for delay in (-1, float("nan"), float("inf"), True):
            with self.subTest(delay=delay), self.assertRaises(ValueError):
                sleep(delay)
        self.assertIsNone(sleep(0))
        cancelled = Event()
        cancelled.set()
        with self.assertRaises(RunError) as error:
            sleep(10, cancel=cancelled)
        self.assertEqual(error.exception.code, ErrorCode.CANCELLED)
        asyncio.run(sleep_async(0))

    def test_script_waits_deliver_events_and_cancel_after_wait_started(self):
        channel = ProjectChannel("shared")
        with patch("autopilot_studio.project.project_request") as call:
            call.side_effect = [
                {"sequence": 3},
                {"deleted": True},
                {"revision": 1},
                {},
                {},
                {"sequence": 4, "topic": "done", "value": True},
                {},
                {"sequence": 4, "topic": "done", "value": True},
            ]
            self.assertEqual(channel.cursor(), 3)
            self.assertTrue(channel.delete("item", 1))
            self.assertEqual(channel.compare_exchange("item", None, 2), 1)
            self.assertIsNone(channel.wait_event(3, timeout=0))
            self.assertEqual(channel.wait_event(3, timeout=1).topic, "done")
            self.assertEqual(asyncio.run(channel.wait_event_async(3, timeout=1)).value, True)
            cancel = Event()
            call.side_effect = None
            call.return_value = {}
            with patch.object(cancel, "wait", side_effect=lambda _: cancel.set()):
                with self.assertRaises(RunError) as interrupted:
                    channel.wait_event(3, timeout=10, cancel=cancel)
            self.assertEqual(interrupted.exception.code, ErrorCode.CANCELLED)
            call.return_value = {"revision": 4, "value": None}
            self.assertEqual(channel.read("item").revision, 4)
            call.return_value = {"sequence": 5}
            self.assertEqual(channel.publish("done", None), 5)
        asyncio.run(sleep_async(0.01))
        sleep(0.01)


@unittest.skipUnless(sys.platform == "win32", "requires Windows process jobs")
class WindowsProjectTests(unittest.TestCase):
    def test_two_processes_atomic_updates_events_and_project_isolation(self):
        with TemporaryDirectory() as directory, RunManager() as manager:
            path = Path(directory) / "fixture.py"
            path.write_text(
                """
import asyncio
import json
import math
import re
import sqlite3
import sys
from threading import Event, Thread
from autopilot_studio.project import ProjectChannel, sleep_async
from autopilot_studio.runtime import RunError
from autopilot_studio.contracts import ErrorCode

channel = ProjectChannel("shared")
role = sys.argv[1]
if role == "writer":
    def increment():
        for _ in range(20):
            while True:
                entry = channel.read("counter")
                if channel.compare_exchange("counter", entry.revision if entry else None,
                                            entry.value + 1 if entry else 1):
                    break
    thread = Thread(target=increment)
    thread.start()
    increment()
    thread.join()
    channel.publish("done", {"ok": True})
elif role == "reader":
    async def verify():
        first = await channel.wait_event_async(0, timeout=5)
        second = await channel.wait_event_async(first.sequence, timeout=5)
        assert first.topic == second.topic == "done"
        assert channel.read("counter").value == 80
        assert await channel.wait_event_async(second.sequence, timeout=0) is None
        with sqlite3.connect(":memory:") as db:
            row = db.execute("SELECT ?", (math.isqrt(81),)).fetchone()
        assert re.fullmatch("9", json.dumps(row[0]))
        timer = asyncio.create_task(sleep_async(30))
        await asyncio.sleep(.01)
        timer.cancel()
        try:
            await timer
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("timer completed instead of cancelling")
        await sleep_async(.02)
    asyncio.run(verify())
    cancel = Event()
    cancel.set()
    try:
        channel.wait_event(0, timeout=5, cancel=cancel)
    except RunError as error:
        assert error.code == ErrorCode.CANCELLED
    else:
        raise AssertionError("wait did not cancel")
elif role == "other":
    assert channel.read("counter") is None
    assert channel.wait_event(0, timeout=0.03) is None
else:
    try:
        channel.read("counter")
    except RunError as error:
        assert error.code == ErrorCode.ACCESS_DENIED
    else:
        raise AssertionError("read granted unexpectedly")
print("verified", flush=True)
""",
                encoding="utf-8",
            )
            project = ProjectId(uuid4())
            grants = parse_grants({"shared": ["read", "write", "publish", "subscribe"]})
            runs = [
                manager.wait_operation(
                    manager.start(
                        RunSpec(
                            project if role != "other" else ProjectId(uuid4()),
                            path,
                            (role,),
                            trusted=True,
                            capture_output=True,
                            grants=() if role == "denied" else grants,
                        )
                    ),
                    timeout=8,
                ).instance_id
                for role in ("writer", "writer", "reader", "other", "denied")
            ]
            deadline = monotonic() + 10
            while any(
                manager.info(run).status.state not in (InstanceState.STOPPED, InstanceState.FAILED)
                for run in runs
            ):
                self.assertLess(monotonic(), deadline)
                pause(0.02)
            for run in runs:
                self.assertEqual(
                    manager.info(run).status.state, InstanceState.STOPPED, manager.journal(run)
                )
                self.assertIn("verified", [entry.text for entry in manager.journal(run)])

    def test_pause_resume_and_stop_cooperate_with_project_wait(self):
        with TemporaryDirectory() as directory, RunManager() as manager:
            path = Path(directory) / "wait.py"
            path.write_text(
                "from autopilot_studio.project import ProjectChannel\n"
                "channel = ProjectChannel('shared')\n"
                "from autopilot_studio.runtime import RunError\n"
                "try:\n    channel.wait_event(True, timeout=0)\n"
                "except RunError as error:\n    assert error.code == 'invalid_request'\n"
                "else:\n    raise AssertionError('invalid cursor accepted')\n"
                "print('waiting', flush=True)\n"
                "channel.wait_event(channel.cursor(), timeout=30)\n"
                "raise AssertionError('wait was not interrupted')\n",
                encoding="utf-8",
            )
            operation = manager.start(
                RunSpec(
                    ProjectId(uuid4()),
                    path,
                    trusted=True,
                    capture_output=True,
                    grants=parse_grants({"shared": ["subscribe"]}),
                )
            )
            run = manager.wait_operation(operation, timeout=8).instance_id
            deadline = monotonic() + 5
            while not any(entry.text == "waiting" for entry in manager.journal(run)):
                self.assertLess(monotonic(), deadline, manager.journal(run))
                pause(0.01)
            self.assertIsNone(manager.wait_operation(manager.pause(run), timeout=8).error)
            self.assertEqual(manager.info(run).status.state, InstanceState.PAUSED)
            self.assertIsNone(manager.wait_operation(manager.resume(run), timeout=8).error)
            self.assertIsNone(manager.wait_operation(manager.stop(run), timeout=8).error)
            info = manager.info(run)
            self.assertFalse(info.forced)
            self.assertEqual(info.status.state, InstanceState.STOPPED)

    @unittest.skipUnless(os.getenv("RUN02_LOOPBACK") == "1", "requires explicit RUN02_LOOPBACK=1")
    def test_trusted_script_uses_http_only_against_loopback_fixture(self):
        class Fixture(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"test": 81}')

            def log_message(self, *_):
                pass

        with (
            TemporaryDirectory() as directory,
            RunManager() as manager,
            HTTPServer(("127.0.0.1", 0), Fixture) as server,
        ):
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                root = Path(directory)
                (root / "fixture.json").write_text('{"expected": 9}', encoding="utf-8")
                path = root / "fetch.py"
                path.write_text(
                    "import json, math, sys, urllib.request\n"
                    "from pathlib import Path\n"
                    "client = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "with client.open(sys.argv[1], timeout=3) as reply:\n"
                    "    assert math.isqrt(json.load(reply)['test']) == "
                    "json.loads(Path('fixture.json').read_text())['expected']\n"
                    "print('loopback verified', flush=True)\n",
                    encoding="utf-8",
                )
                url = f"http://127.0.0.1:{server.server_port}/"
                project = ProjectId(uuid4())
                with self.assertRaises(RunError) as denied:
                    manager.start(RunSpec(project, path, (url,)))
                self.assertEqual(denied.exception.code, ErrorCode.ACCESS_DENIED)
                operation = manager.start(
                    RunSpec(project, path, (url,), trusted=True, capture_output=True)
                )
                run = manager.wait_operation(operation, timeout=8).instance_id
                deadline = monotonic() + 5
                while manager.info(run).status.state not in (
                    InstanceState.STOPPED,
                    InstanceState.FAILED,
                ):
                    self.assertLess(monotonic(), deadline)
                    pause(0.01)
                self.assertIn("loopback verified", [entry.text for entry in manager.journal(run)])
                self.assertEqual(manager.info(run).status.state, InstanceState.STOPPED)
            finally:
                server.shutdown()
                thread.join()

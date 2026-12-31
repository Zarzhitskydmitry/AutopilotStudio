import sys
import time
import unittest
from io import BytesIO
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch
from uuid import uuid4

from autopilot_studio import ipc, runtime
from autopilot_studio.contracts import ErrorCode, InstanceState, ProjectId
from autopilot_studio.runtime import RunError, RunManager, RunSpec


@unittest.skipUnless(sys.platform == "win32", "requires Windows process jobs")
class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory()))
        self.manager = self.enterContext(
            RunManager(start_timeout=5, control_timeout=0.25, stop_grace=0.25)
        )
        self.project = ProjectId(uuid4())

    def script(self, text):
        script = self.path / f"{uuid4()}.py"
        script.write_text(text, encoding="utf-8")
        return script

    def settled(self, operation):
        result = self.manager.wait_operation(operation, timeout=8)
        return result

    def eventually(self, condition):
        until = time.monotonic() + 6
        while time.monotonic() < until:
            if condition():
                return
            time.sleep(0.01)
        self.fail("Worker did not reach the expected condition")

    def test_independent_launches_pause_resume_stop_restart_and_logs(self):
        script = self.script(
            "from autopilot_studio.runtime import checkpoint\n"
            "import time\n"
            "while True:\n"
            "    checkpoint()\n"
            "    print('tick', flush=True)\n"
            "    time.sleep(0.025)\n"
        )
        spec = RunSpec(self.project, script, trusted=True, capture_output=True)
        first = self.settled(self.manager.start(spec)).instance_id
        second = self.settled(self.manager.start(spec)).instance_id
        self.assertNotEqual(first, second)
        self.assertNotEqual(self.manager.info(first).pid, self.manager.info(second).pid)
        self.eventually(lambda: any(entry.text == "tick" for entry in self.manager.journal(first)))
        self.assertIsNone(self.settled(self.manager.pause(first)).error)
        self.assertEqual(self.manager.info(first).status.state, InstanceState.PAUSED)
        self.assertEqual(self.manager.info(second).status.state, InstanceState.RUNNING)
        self.assertIsNone(self.settled(self.manager.resume(first)).error)
        self.assertEqual(self.manager.info(first).status.state, InstanceState.RUNNING)
        restart = self.settled(self.manager.restart(first))
        self.assertIsNone(restart.error)
        self.assertNotEqual(restart.instance_id, first)
        self.assertEqual(self.manager.info(first).status.state, InstanceState.STOPPED)
        self.assertIsNone(self.settled(self.manager.stop(restart.instance_id)).error)
        self.assertIsNone(self.settled(self.manager.stop(second)).error)

    def test_blocking_script_pause_timeout_then_forced_stop_and_failed_run(self):
        path = self.script("import time\nprint('ready', flush=True)\ntime.sleep(30)\n")
        started = self.settled(
            self.manager.start(RunSpec(self.project, path, trusted=True, capture_output=True))
        )
        self.assertIsNone(started.error)
        self.eventually(
            lambda: any(
                entry.text == "ready" for entry in self.manager.journal(started.instance_id)
            )
        )
        paused = self.settled(self.manager.pause(started.instance_id))
        self.assertEqual(paused.error.code, ErrorCode.EXECUTION_TIMEOUT)
        self.assertEqual(self.manager.info(started.instance_id).status.state, InstanceState.PAUSING)
        stopped = self.settled(self.manager.stop(started.instance_id))
        self.assertIsNone(stopped.error)
        self.assertTrue(self.manager.info(started.instance_id).forced)
        error = self.script("raise RuntimeError('private exception')\n")
        failure = self.settled(self.manager.start(RunSpec(self.project, error, trusted=True)))
        self.eventually(
            lambda: self.manager.info(failure.instance_id).status.state == InstanceState.FAILED
        )
        info = self.manager.info(failure.instance_id)
        self.assertIsNotNone(info.error)
        self.assertEqual(info.error.message, "Script raised RuntimeError")
        journal = self.manager.journal(failure.instance_id)
        self.assertIn(("error", "Script raised RuntimeError"), [(e.kind, e.text) for e in journal])
        self.assertNotIn("private exception", repr(journal))

    def test_trust_is_required_before_any_worker_is_created(self):
        script = self.script("raise SystemExit(4)\n")
        with self.assertRaises(RunError) as error:
            self.manager.start(RunSpec(self.project, script))
        self.assertEqual(error.exception.code, ErrorCode.ACCESS_DENIED)
        self.assertFalse(self.manager.snapshot().instances)

    def test_worker_readiness_timeout_force_and_limits(self):
        script = self.script("import time\ntime.sleep(30)\n")
        spec = RunSpec(self.project, script, trusted=True)
        with patch("autopilot_studio.runtime._BOOTSTRAP", "import time; time.sleep(30)"):
            with RunManager(start_timeout=0.15, max_active=1) as manager:
                pending = manager.start(spec)
                with self.assertRaises(RunError) as full:
                    manager.start(spec)
                self.assertEqual(full.exception.code, ErrorCode.QUEUE_FULL)
                with self.assertRaises(TimeoutError):
                    manager.wait_operation(pending, timeout=0.001)
                result = manager.wait_operation(pending, timeout=5)
                self.assertEqual(result.error.code, ErrorCode.EXECUTION_TIMEOUT)
                state = manager.info(result.instance_id)
                self.assertEqual(state.status.state, InstanceState.FAILED)
                self.assertTrue(state.cleanup_confirmed)
                self.assertNotEqual(state.exit_code, None)

    def test_cancel_pending_start_without_starting_user_script(self):
        marker = self.path / "started.txt"
        script = self.script(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
        spec = RunSpec(self.project, script, trusted=True)
        with patch("autopilot_studio.runtime._BOOTSTRAP", "import time; time.sleep(30)"):
            operation = self.manager.start(spec)
            self.manager.cancel_operation(operation)
            result = self.settled(operation)
        self.assertEqual(result.error.code, ErrorCode.CANCELLED)
        self.assertFalse(marker.exists())
        self.assertTrue(self.manager.info(result.instance_id).cleanup_confirmed)
        with self.assertRaises(RunError) as denied:
            self.manager.cancel_operation(operation)
        self.assertEqual(denied.exception.code, ErrorCode.UNSUPPORTED)

    def test_expired_operation_and_event_cursor_are_observable(self):
        path = self.script("raise SystemExit(0)\n")
        result = self.settled(self.manager.start(RunSpec(self.project, path, trusted=True)))
        self.eventually(
            lambda: self.manager.info(result.instance_id).status.state == InstanceState.STOPPED
        )
        self.assertTrue(self.manager.info(result.instance_id).cleanup_confirmed)
        with self.assertRaises(RunError):
            self.manager.events(uuid4(), 0)
        with self.manager._condition:
            self.manager._completed[result.operation_id] -= 901
        with self.assertRaises(RunError) as expired:
            self.manager.operation(result.operation_id)
        self.assertEqual(expired.exception.code, ErrorCode.TARGET_UNAVAILABLE)

    def test_validation_and_terminal_restart(self):
        script = self.script("pass\n")
        for spec in (
            RunSpec(self.project, script, args=("x" * 1025,), trusted=True),
            RunSpec(self.project, self.path, trusted=True),
            RunSpec(self.project, self.path / "missing.py", trusted=True),
        ):
            with self.subTest(script=spec.script), self.assertRaises(RunError):
                self.manager.start(spec)
        with self.assertRaises(ValueError):
            RunManager(max_active=0)
        with self.assertRaises(ValueError):
            RunManager(start_timeout=0)
        started = self.settled(self.manager.start(RunSpec(self.project, script, trusted=True)))
        self.eventually(
            lambda: self.manager.info(started.instance_id).status.state == InstanceState.STOPPED
        )
        for command in (self.manager.pause, self.manager.resume, self.manager.stop):
            with self.subTest(command=command), self.assertRaises(RunError):
                command(started.instance_id)
        result = self.settled(self.manager.restart(started.instance_id))
        self.assertNotEqual(result.instance_id, started.instance_id)
        self.manager.close()
        with self.assertRaises(RunError) as closed:
            self.manager.start(RunSpec(self.project, script, trusted=True))
        self.assertEqual(closed.exception.code, ErrorCode.CANCELLED)
        with self.assertRaises(RunError):
            self.manager.info(uuid4())

    def test_resume_supersedes_pause_before_checkpoint(self):
        script = self.script("import time\nprint('blocking',flush=True)\ntime.sleep(30)\n")
        started = self.settled(
            self.manager.start(RunSpec(self.project, script, trusted=True, capture_output=True))
        )
        self.eventually(
            lambda: any(
                entry.text == "blocking" for entry in self.manager.journal(started.instance_id)
            )
        )
        pause = self.manager.pause(started.instance_id)
        resumed = self.settled(self.manager.resume(started.instance_id))
        self.assertIsNone(resumed.error)
        self.assertEqual(self.settled(pause).error.code, ErrorCode.CANCELLED)
        self.assertIsNone(self.settled(self.manager.stop(started.instance_id, force=True)).error)

    def test_late_resume_ack_updates_state_without_overwriting_timeout_result(self):
        script = self.script(
            "from autopilot_studio.runtime import checkpoint\n"
            "import time\n"
            "while True:\n"
            "    checkpoint()\n"
            "    time.sleep(.025)\n"
        )
        started = self.settled(self.manager.start(RunSpec(self.project, script, trusted=True)))
        self.assertIsNone(self.settled(self.manager.pause(started.instance_id)).error)
        actual_send = self.manager._send_command
        with patch.object(self.manager, "_send_command") as delayed:
            operation = self.manager.resume(started.instance_id)
        self.assertEqual(self.settled(operation).error.code, ErrorCode.EXECUTION_TIMEOUT)
        self.assertEqual(self.manager.info(started.instance_id).status.state, InstanceState.PAUSED)
        with self.manager._condition:
            actual_send(*delayed.call_args.args)
        self.eventually(
            lambda: self.manager.info(started.instance_id).status.state == InstanceState.RUNNING
        )
        self.assertEqual(self.manager.operation(operation).error.code, ErrorCode.EXECUTION_TIMEOUT)

    def test_failed_job_assignment_and_unconfirmed_cleanup_have_distinct_status(self):
        from autopilot_studio import _run_job

        script = self.script("import time\ntime.sleep(30)\n")
        spec = RunSpec(self.project, script, trusted=True)
        with patch.object(_run_job, "ProcessJob", side_effect=OSError("test job unavailable")):
            unavailable = self.settled(self.manager.start(spec))
        self.assertEqual(unavailable.error.code, ErrorCode.UNSUPPORTED)
        self.assertTrue(self.manager.info(unavailable.instance_id).cleanup_confirmed)
        active = self.settled(self.manager.start(spec))
        with patch.object(_run_job.ProcessJob, "cleanup", side_effect=TimeoutError):
            stopped = self.settled(self.manager.stop(active.instance_id, force=True))
        self.assertEqual(stopped.error.code, ErrorCode.EXECUTION_TIMEOUT)
        self.assertFalse(self.manager.info(active.instance_id).cleanup_confirmed)
        self.assertEqual(self.manager.info(active.instance_id).status.state, InstanceState.FAILED)
        process = self.manager._lookup(active.instance_id).process
        self.assertIsNotNone(process.poll())
        self.assertTrue(process.stdin.closed)
        self.assertTrue(process.stdout.closed)
        with self.assertRaises(RunError):
            self.manager.restart(active.instance_id)

    def test_invalid_worker_message_fails_only_the_target_process(self):
        script = self.script("pass\n")
        source = "import sys; sys.stdout.buffer.write(bytes(4)); sys.stdout.buffer.flush()"
        with patch.object(runtime, "_BOOTSTRAP", source):
            operation = self.manager.start(RunSpec(self.project, script, trusted=True))
            failed = self.settled(operation)
        self.assertEqual(failed.error.code, ErrorCode.TARGET_UNAVAILABLE)
        self.assertTrue(self.manager.info(failed.instance_id).cleanup_confirmed)
        later = self.settled(self.manager.start(RunSpec(self.project, script, trusted=True)))
        self.assertIsNone(later.error)

    def test_bad_worker_negotiation_is_reported(self):
        script = self.script("pass\n")
        source = (
            "import sys; sys.path.insert(0,sys.argv[1]); from autopilot_studio import ipc; "
            "ipc.write(sys.stdout.buffer, ipc.Hello(ipc.VERSION + 1)); ipc.read(sys.stdin.buffer)"
        )
        with patch.object(runtime, "_BOOTSTRAP", source):
            failed = self.settled(self.manager.start(RunSpec(self.project, script, trusted=True)))
        self.assertEqual(failed.error.code, ErrorCode.VERSION_MISMATCH)

    def test_stop_cancels_pending_pause_and_rejects_bad_worker_messages(self):
        script = self.script("import time\nprint('blocking',flush=True)\ntime.sleep(30)\n")
        started = self.settled(
            self.manager.start(RunSpec(self.project, script, trusted=True, capture_output=True))
        )
        self.eventually(
            lambda: any(
                entry.text == "blocking" for entry in self.manager.journal(started.instance_id)
            )
        )
        with self.manager._condition:
            worker = self.manager._lookup(started.instance_id)
            session = ipc.ServerSession()
            session.receive(ipc.Hello(ipc.VERSION))
            for name in ("unrelated", "finished"):
                with self.assertRaises(ipc.ProtocolError):
                    self.manager._receive(worker, session, ipc.Request(uuid4(), name, {}))
            pause = self.manager.pause(started.instance_id)
            stop = self.manager.stop(started.instance_id, force=True)
        self.assertEqual(self.settled(pause).error.code, ErrorCode.CANCELLED)
        self.assertIsNone(self.settled(stop).error)

    def test_inbox_bounds_reject_excess_messages_and_bad_frames(self):
        valid = ipc.encode(ipc.Hello(ipc.VERSION))
        for data in (valid, bytes(4)):
            with self.subTest(data=data):
                inbox = Queue(maxsize=1)
                inbox.put_nowait(ipc.Hello(ipc.VERSION))
                stopped, drained = Event(), Event()
                pipe = Mock(stdout=BytesIO(data))
                runtime._read_worker(pipe, inbox, drained, stopped)
                self.assertTrue(drained.is_set())
                self.assertTrue(stopped.is_set())

    def test_ordinary_operation_budget_refuses_without_creating_an_operation(self):
        with self.manager._condition:
            for _ in range(128):
                self.manager._accept(uuid4())
            with self.assertRaises(RunError) as full:
                self.manager._accept(uuid4())
            self.assertEqual(full.exception.code, ErrorCode.QUEUE_FULL)
        self.assertFalse(self.manager.snapshot().instances)

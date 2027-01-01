import ctypes as c
import io
import subprocess
import sys
import time
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch
from uuid import uuid4

from autopilot_studio import _script_worker as worker
from autopilot_studio import ipc
from autopilot_studio.contracts import ErrorCode, OperationError, RunError
from autopilot_studio.runtime import checkpoint


class WorkerProtocolTests(unittest.TestCase):
    def setUp(self):
        for name, value in (
            ("_writer", None),
            ("_pause", None),
            ("_acknowledged", None),
            ("_stopped", False),
            ("_responses", {}),
        ):
            self.enterContext(patch.object(worker, name, value))
        self.enterContext(patch.object(worker.sys, "argv", ["worker"]))
        self.enterContext(patch.object(worker.sys, "path", worker.sys.path[:]))

    def test_checkpoints_require_a_worker_and_pause_is_acknowledged_once(self):
        with self.assertRaises(RuntimeError):
            checkpoint()
        worker._writer = io.BytesIO()
        request = uuid4()
        worker._pause = request

        def resume():
            worker._pause = None

        with patch.object(worker._condition, "wait", side_effect=resume):
            checkpoint()
        worker._writer.seek(0)
        self.assertEqual(ipc.read(worker._writer), ipc.Success(request, {}))
        worker._stopped = True
        with self.assertRaises(SystemExit):
            checkpoint()

    def test_control_resumes_stops_and_treats_invalid_messages_as_disconnect(self):
        for name in ("stop", "unknown"):
            worker._stopped = False
            worker._writer = io.BytesIO()
            resume = ipc.Request(uuid4(), "resume", {})
            requests = (ipc.Request(uuid4(), "pause", {}), resume, ipc.Request(uuid4(), name, {}))
            worker._control(io.BytesIO(b"".join(ipc.encode(request) for request in requests)))
            self.assertTrue(worker._stopped)
            worker._writer.seek(0)
            self.assertEqual(ipc.read(worker._writer), ipc.Success(resume.request_id, {}))
        worker._control(io.BytesIO(b"\x00"))

    def test_project_request_correlates_replies_and_releases_slots(self):
        worker._writer = io.BytesIO()
        denial = OperationError(ErrorCode.ACCESS_DENIED, "denied")
        for reply in (ipc.Success(uuid4(), {"sequence": 3}), ipc.Failure(uuid4(), denial)):
            with (
                self.subTest(reply=reply),
                patch.object(worker, "uuid4", return_value=reply.request_id),
            ):

                def sent(request):
                    self.assertEqual(request.name, "project.cursor")
                    worker._control(io.BytesIO(ipc.encode(reply)))

                worker._stopped = False
                with patch.object(worker, "_send", side_effect=sent):
                    if isinstance(reply, ipc.Success):
                        self.assertEqual(worker.project_request("cursor", {}), reply.result)
                    else:
                        with self.assertRaises(RunError) as rejected:
                            worker.project_request("cursor", {})
                        self.assertEqual(rejected.exception.code, ErrorCode.ACCESS_DENIED)
                self.assertFalse(worker._responses)
        worker._stopped = False
        with patch.object(worker, "_send", side_effect=OSError):
            with self.assertRaises(RunError) as unavailable:
                worker.project_request("cursor", {})
        self.assertEqual(unavailable.exception.code, ErrorCode.TARGET_UNAVAILABLE)
        with patch.object(worker, "_responses", {uuid4(): None for _ in range(16)}):
            with self.assertRaises(RunError) as saturated:
                worker.project_request("cursor", {})
        self.assertEqual(saturated.exception.code, ErrorCode.QUEUE_FULL)

    def test_unmatched_reply_and_stop_cancel_pending_request(self):
        worker._writer = io.BytesIO()
        stray = ipc.Success(uuid4(), {})
        stop = ipc.Request(uuid4(), "stop", {})
        for reply in (stray, stop, ipc.Hello(ipc.VERSION)):
            worker._stopped = False
            with patch.object(
                worker,
                "_send",
                side_effect=lambda _: worker._control(io.BytesIO(ipc.encode(reply))),
            ):
                with self.assertRaises(SystemExit):
                    worker.project_request("cursor", {})
            self.assertFalse(worker._responses)

    def test_worker_waits_for_begin_and_reports_only_error_kind(self):
        script = str(Path.cwd() / "fixture.py")
        begin = ipc.Request(uuid4(), "begin", {"script": script, "args": ["arg"]})
        scenarios = (
            (ipc.HelloResult(ipc.VERSION + 1), begin, None, 2),
            (ipc.HelloResult(ipc.VERSION), ipc.Request(uuid4(), "unexpected", {}), None, 2),
            (
                ipc.HelloResult(ipc.VERSION),
                ipc.Request(uuid4(), "begin", {"script": script}),
                None,
                2,
            ),
            (ipc.HelloResult(ipc.VERSION), begin, None, 0),
            (ipc.HelloResult(ipc.VERSION), begin, worker._StopScript(), 0),
            (ipc.HelloResult(ipc.VERSION), begin, SystemExit(4), 1),
            (ipc.HelloResult(ipc.VERSION), begin, RuntimeError("private"), 1),
            (
                ipc.HelloResult(ipc.VERSION),
                ipc.Request(uuid4(), "begin", {**begin.arguments, "diagnostic": "debug"}),
                RuntimeError("private"),
                1,
            ),
            (
                ipc.HelloResult(ipc.VERSION),
                ipc.Request(uuid4(), "begin", {**begin.arguments, "diagnostic": "profile"}),
                None,
                0,
            ),
        )
        for hello, command, failure, expected in scenarios:
            with self.subTest(command=command.name, failure=type(failure).__name__):
                writer = io.BytesIO()
                reader = io.BytesIO(ipc.encode(hello) + ipc.encode(command))
                with (
                    patch.object(worker.os, "dup", return_value=0),
                    patch.object(worker.os, "fdopen", side_effect=(reader, writer)),
                    patch.object(worker.os, "dup2"),
                    patch.object(worker.os, "chdir"),
                    patch.object(worker, "Thread"),
                    patch.object(worker.site, "main"),
                    patch.object(worker.runpy, "run_path", side_effect=failure) as run,
                ):
                    self.assertEqual(worker.main(), expected)
                self.assertEqual(run.call_count, int(expected != 2))
                self.assertNotIn(b"private", writer.getvalue())


@unittest.skipUnless(sys.platform == "win32", "requires Windows ABI")
class WindowsRuntimeBoundaryTests(unittest.TestCase):
    def test_job_failure_closes_ownership_handles(self):
        from autopilot_studio import _run_job as job

        for breaks in ("_create", "_set", "_open", "_assign"):
            with (
                self.subTest(breaks=breaks),
                patch.object(job, "_create", return_value=1),
                patch.object(job, "_set", return_value=1),
                patch.object(job, "_open", return_value=2),
                patch.object(job, "_assign", return_value=1),
                patch.object(job, "_close") as close,
                patch.object(job, breaks, return_value=0),
                self.assertRaises(OSError),
            ):
                job.ProcessJob(3)
            if breaks != "_create":
                close.assert_any_call(1)
            if breaks == "_assign":
                close.assert_any_call(2)

    def test_job_confirmation_and_deadline(self):
        from autopilot_studio import _run_job as job

        with (
            patch.object(job, "_create", return_value=1),
            patch.object(job, "_set", return_value=1),
            patch.object(job, "_open", return_value=2),
            patch.object(job, "_assign", return_value=1),
            patch.object(job, "_close"),
            patch.object(job, "_query", return_value=0),
        ):
            ownership = job.ProcessJob(3)
            process = Mock(spec=subprocess.Popen)
            with self.assertRaises(OSError):
                ownership.active()
            with (
                patch.object(ownership, "active", return_value=1),
                patch.object(job, "_terminate", return_value=0),
            ):
                with self.assertRaises(OSError):
                    ownership.cleanup(process, 1)
            with (
                patch.object(ownership, "active", return_value=1),
                patch.object(job, "_terminate", return_value=1),
            ):
                with self.assertRaises(TimeoutError):
                    ownership.cleanup(process, 0)
            ownership.close()

    def test_logon_sid_boundaries_and_client_verifies_server(self):
        from autopilot_studio import _run_pipe as pipe

        with self.assertRaises(ValueError):
            pipe.address("invalid/?")
        with patch.object(pipe, "_open_token", return_value=0), self.assertRaises(OSError):
            pipe._logon_sid(1)
        for breaks in ("length", "read", "groups", "sid"):

            def token_info(_token, _kind, buffer, _size, needed):
                if buffer is None:
                    c.cast(needed, c.POINTER(pipe.w.DWORD)).contents.value = (
                        0 if breaks == "length" else c.sizeof(pipe._TokenGroups)
                    )
                    return 0
                c.cast(buffer, c.POINTER(pipe._TokenGroups)).contents.count = int(
                    breaks != "groups"
                )
                return int(breaks != "read")

            with (
                self.subTest(breaks=breaks),
                patch.object(pipe, "_open_token", return_value=1),
                patch.object(pipe, "_token_info", side_effect=token_info),
                patch.object(pipe, "_sid_string", return_value=0),
                patch.object(pipe, "_close") as close,
                self.assertRaises(OSError),
            ):
                pipe._logon_sid(1)
            close.assert_called_once()

        for breaks in ("_server_pid", "_open_process", "_set_state", "_logon_sid"):
            value = "foreign" if breaks == "_logon_sid" else 0
            with (
                self.subTest(breaks=breaks),
                patch.object(pipe, "_create_file", return_value=10),
                patch.object(pipe, "_server_pid", return_value=1),
                patch.object(pipe, "_open_process", return_value=11),
                patch.object(pipe, "_set_state", return_value=1),
                patch.object(pipe, "_logon_sid", return_value="same"),
                patch.object(pipe, "_close") as close,
                patch.object(pipe, breaks, return_value=value),
                self.assertRaises(OSError),
            ):
                pipe.connect(("fixture", "same"))
            close.assert_any_call(10)

    def test_pipe_io_reports_shutdown_timeout_and_bad_endpoint(self):
        from autopilot_studio import _run_pipe as pipe

        link = pipe.PipeLink(1, Event())
        self.assertEqual(link.read(0), b"")
        with (
            patch.object(pipe, "_read_file", return_value=0),
            patch.object(pipe.c, "get_last_error", return_value=5),
        ):
            with self.assertRaises(OSError):
                link.read(1)
        with patch.object(pipe, "_write_file", return_value=0):
            with self.assertRaises(OSError):
                link.write(b"output")
        with patch.object(pipe, "_write_file", return_value=1):
            self.assertEqual(link.write(b""), 0)
        link.deadline = time.monotonic() - 1
        with self.assertRaises(TimeoutError):
            link.read(1)
        link._shutdown.set()
        with self.assertRaisesRegex(OSError, "shutting down"):
            link.read(1)
        with patch.object(pipe, "_security_string", return_value=0), self.assertRaises(OSError):
            pipe.Listener(("fixture", "S-1-5-5-0-0"), Event())
        with (
            patch.object(pipe, "_security_string", return_value=1),
            patch.object(pipe, "_create_pipe", return_value=pipe._invalid),
            self.assertRaises(OSError),
        ):
            pipe.Listener(("fixture", "S-1-5-5-0-0"), Event())

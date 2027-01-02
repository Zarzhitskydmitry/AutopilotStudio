import io
import os
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from autopilot_studio import dispatcher, ipc
from autopilot_studio.contracts import (
    ErrorCode,
    InstanceId,
    InstanceSnapshot,
    InstanceState,
    InstanceStatus,
    OperationId,
    ProjectId,
)
from autopilot_studio.runtime import JournalEntry, OperationStatus, RunError, RunInfo


class Wire:
    def __init__(self, *messages):
        self.reader = io.BytesIO(b"".join(ipc.encode(message) for message in messages))
        self.writer = io.BytesIO()
        self.deadline = None

    def read(self, size):
        return self.reader.read(size)

    def write(self, data):
        return self.writer.write(data)

    def flush(self):
        pass

    def replies(self):
        self.writer.seek(0)
        return list(iter(lambda: ipc.read(self.writer), None))


class DispatcherContractTests(unittest.TestCase):
    def test_priority_channel_accepts_only_emergency_stop(self):
        forbidden = ipc.Request(uuid4(), "snapshot", {})
        stop = ipc.Request(uuid4(), "emergency-stop", {})
        self.manager.emergency_stop.return_value = self.operation
        link = Wire(ipc.Hello(ipc.VERSION), forbidden, stop)
        dispatcher._session(self.manager, link, emergency_only=True)
        hello, denied, confirmed = link.replies()
        self.assertEqual(hello, ipc.HelloResult(ipc.VERSION))
        self.assertEqual(denied.error.code, ErrorCode.INVALID_REQUEST)
        self.assertEqual(confirmed, ipc.Accepted(stop.request_id, self.operation))
        self.manager.snapshot.assert_not_called()

    def test_cli_builds_desktop_grant_watchdog_and_emergency_requests(self):
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        client.call.return_value = self.operation
        with (
            patch.object(dispatcher, "RuntimeClient", return_value=client) as factory,
            patch("builtins.print"),
        ):
            self.assertEqual(
                dispatcher.main(
                    [
                        "start",
                        "fixture.py",
                        "--project",
                        str(self.status.project_id),
                        "--trust",
                        "--allow-window",
                        "fixture",
                        "--allow-input",
                        "--allow-capture",
                        "--run-timeout",
                        "6",
                    ]
                ),
                0,
            )
            method, data = client.call.call_args.args
            self.assertEqual(method, "start")
            self.assertEqual(
                data["desktop"], {"titles": ["fixture"], "input": True, "capture": True}
            )
            self.assertEqual(data["run_timeout"], 6)
            dispatcher._dispatch(self.manager, ipc.Request(uuid4(), method, data))
            parsed = self.manager.start.call_args.args[0]
            self.assertEqual(parsed.desktop.titles, ("fixture",))
            self.assertEqual(parsed.run_timeout, 6)
            for bad in ({"desktop": 5}, {"desktop": {"titles": 5}}, {"run_timeout": True}):
                with self.assertRaises(ValueError):
                    dispatcher._dispatch(
                        self.manager, ipc.Request(uuid4(), method, {**data, **bad})
                    )
            self.assertEqual(dispatcher.main(["emergency-stop"]), 0)
            factory.assert_called_with(namespace="runtime", emergency=True)
            self.assertEqual(dispatcher.main(["allow-launch", "--confirm"]), 0)
            client.call.assert_called_with("allow-launch", {"confirm": True})
        with self.assertRaises(RunError):
            dispatcher._dispatch(
                self.manager, ipc.Request(uuid4(), "allow-launch", {"confirm": False})
            )

    @unittest.skipUnless(dispatcher.sys.platform == "win32", "requires Windows adapter wiring")
    def test_independent_watchdog_and_hotkey_configuration(self):
        signal = self.manager.emergency_stop
        with patch("autopilot_studio._hotkey_win32.EmergencyHotkey") as hotkey:
            self.assertIsNone(dispatcher._hotkey("OFF", self.manager))
            with self.assertRaises(ValueError):
                dispatcher._hotkey("ctrl+ctrl+f10", self.manager)
            self.assertIs(dispatcher._hotkey("ctrl+alt+pause", self.manager), hotkey.return_value)
            self.assertEqual(hotkey.call_args.args[2], 0x13)
            self.assertIs(hotkey.call_args.kwargs["on_stop"], signal)
        with (
            patch.dict(os.environ, {"AUTOPILOT_STUDIO_STATE_DIR": str(Path.cwd())}),
            patch.object(dispatcher._run_pipe, "Listener") as listener,
            patch("autopilot_studio._desktop_watchdog.DesktopWatchdog") as watchdog,
            patch.object(dispatcher, "_hotkey") as configured,
            patch.object(dispatcher, "_serve_connections") as connections,
        ):
            dispatcher.serve("runtime", independent=True)
            self.assertEqual(listener.call_count, 2)
            self.assertTrue(str(watchdog.call_args.args[0]).endswith(".runtime.state"))
            self.assertIs(connections.call_args.args[5], watchdog.return_value)
            watchdog.return_value.close.assert_called_once_with(clean=True)
            configured.return_value.close.assert_called_once()

    def setUp(self):
        self.manager = Mock()
        self.instance = InstanceId(uuid4())
        self.operation = OperationId(uuid4())
        self.dispatcher = uuid4()
        self.status = InstanceStatus(self.instance, ProjectId(uuid4()), InstanceState.RUNNING)
        self.manager.snapshot.return_value = InstanceSnapshot(self.dispatcher, 3, (self.status,))
        self.manager.info.return_value = RunInfo(self.status, 12, 1.0, None, False, False)
        self.manager.operation.return_value = OperationStatus(self.operation, self.instance, True)
        self.manager.journal.return_value = (
            JournalEntry(datetime.now(timezone.utc), "state", "running"),
        )
        self.manager.events.return_value = (ipc.Event(self.dispatcher, 4, "instance_state", {}),)
        for command in ("start", "pause", "resume", "stop", "restart"):
            getattr(self.manager, command).return_value = self.operation

    def test_requests_and_results_roundtrip_on_one_negotiated_stream(self):
        commands = [
            (
                "start",
                {
                    "script": "fixture.py",
                    "project_id": str(self.status.project_id),
                    "args": [""],
                    "trusted": True,
                },
            ),
            *(
                (command, {"instance_id": str(self.instance)})
                for command in ("pause", "resume", "stop", "restart", "info", "journal")
            ),
            ("snapshot", {}),
            ("events", {"dispatcher_id": str(self.dispatcher), "after": 3}),
            ("get_operation", {"operation_id": str(self.operation)}),
            ("cancel_operation", {"operation_id": str(self.operation)}),
        ]
        requests = [ipc.Request(uuid4(), name, args) for name, args in commands]
        link = Wire(ipc.Hello(ipc.VERSION), *requests)
        dispatcher._session(self.manager, link)
        negotiation, *replies = link.replies()
        self.assertEqual(negotiation, ipc.HelloResult(ipc.VERSION))
        self.assertEqual(
            [reply.request_id for reply in replies], [request.request_id for request in requests]
        )
        self.assertEqual([reply.operation_id for reply in replies[:5]], [self.operation] * 5)
        self.assertEqual(replies[5].result["pid"], 12)
        self.assertEqual(replies[8].result["events"][0]["sequence"], 4)
        self.assertTrue(replies[9].result["done"])

    def test_invalid_framing_session_and_queue_limit_do_not_issue_commands(self):
        request = ipc.Request(uuid4(), "snapshot", {})
        link = Wire(ipc.Hello(ipc.VERSION + 1), request)
        dispatcher._session(self.manager, link)
        self.assertEqual(link.replies()[0].error.code, ErrorCode.VERSION_MISMATCH)
        self.manager.snapshot.assert_not_called()
        link = Wire(request)
        dispatcher._session(self.manager, link)
        self.assertEqual(link.replies(), [])
        self.manager.snapshot.assert_not_called()
        self.manager.operation.side_effect = lambda key: OperationStatus(key, self.instance)
        self.manager.pause.side_effect = [OperationId(uuid4()) for _ in range(32)]
        requests = [
            ipc.Request(uuid4(), "pause", {"instance_id": str(self.instance)}) for _ in range(33)
        ]
        link = Wire(ipc.Hello(ipc.VERSION), *requests)
        dispatcher._session(self.manager, link)
        self.assertEqual(link.replies()[-1].error.code, ErrorCode.QUEUE_FULL)
        self.assertEqual(self.manager.pause.call_count, 32)

    def test_invalid_types_and_unknown_commands_have_precise_errors(self):
        cases = (
            (
                "events",
                {"dispatcher_id": str(self.dispatcher), "after": True},
                ErrorCode.INVALID_REQUEST,
            ),
            ("info", {"instance_id": str(self.instance), "extra": 1}, ErrorCode.INVALID_REQUEST),
            (
                "start",
                {"project_id": str(self.status.project_id), "script": "p.py", "args": {}},
                ErrorCode.INVALID_REQUEST,
            ),
            ("stop", {"instance_id": str(self.instance), "force": 1}, ErrorCode.INVALID_REQUEST),
            ("info", {"instance_id": ""}, ErrorCode.INVALID_REQUEST),
            ("missing", {}, ErrorCode.UNSUPPORTED),
        )
        link = Wire(
            ipc.Hello(ipc.VERSION), *(ipc.Request(uuid4(), name, args) for name, args, _ in cases)
        )
        dispatcher._session(self.manager, link)
        self.assertEqual(
            [reply.error.code for reply in link.replies()[1:]], [code for _, _, code in cases]
        )
        self.manager.start.assert_not_called()
        self.manager.stop.assert_not_called()

    def test_cli_builds_explicit_requests_without_implicit_trust(self):
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        client.call.return_value = self.operation
        commands = (
            [
                "start",
                str(Path.cwd() / "fixture.py"),
                "--project",
                str(self.status.project_id),
                "--trust",
                "--grant",
                "shared=read,subscribe",
            ],
            ["stop", str(self.instance), "--force"],
            ["pause", str(self.instance)],
            ["snapshot"],
            ["events", str(self.dispatcher), "3"],
            ["get_operation", str(self.operation)],
            ["cancel_operation", str(self.operation)],
        )
        with (
            patch.object(dispatcher, "RuntimeClient", return_value=client),
            patch("builtins.print"),
        ):
            for arguments in commands:
                self.assertEqual(dispatcher.main(arguments), 0)
        self.assertTrue(client.call.call_args_list[0].args[1]["trusted"])
        self.assertEqual(
            client.call.call_args_list[0].args[1]["grants"], {"shared": ["read", "subscribe"]}
        )
        self.assertTrue(client.call.call_args_list[1].args[1]["force"])
        with patch.object(dispatcher, "serve") as serve:
            self.assertEqual(dispatcher.main(["_serve", "--idle", "1"]), 0)
            serve.assert_called_once_with("runtime", idle=1, independent=True)
        with patch.object(dispatcher, "RuntimeClient") as unused, patch("builtins.print"):
            self.assertEqual(dispatcher.main([*commands[0], "--grant", "shared=write"]), 1)
            unused.assert_not_called()
        with (
            patch.object(
                dispatcher, "RuntimeClient", side_effect=RunError(ErrorCode.UNSUPPORTED, "no")
            ),
            patch("builtins.print"),
        ):
            self.assertEqual(dispatcher.main(["snapshot"]), 1)

    @unittest.skipUnless(dispatcher.sys.platform == "win32", "requires Windows adapter wiring")
    def test_clients_distinguish_protocol_errors_loss_and_rejected_operations(self):
        for answer in (
            None,
            ipc.HelloResult(ipc.VERSION + 1),
            ipc.HelloResult(ipc.VERSION, ipc.OperationError(ErrorCode.VERSION_MISMATCH, "old")),
        ):
            wire = Wire(*(() if answer is None else (answer,)))
            wire.close = Mock()
            with (
                patch.object(dispatcher._run_pipe, "address"),
                patch.object(dispatcher._run_pipe, "connect", return_value=wire),
            ):
                with self.assertRaises((ipc.ProtocolError, RunError)):
                    dispatcher.RuntimeClient()
            wire.close.assert_called_once()
        wire = Wire(ipc.HelloResult(ipc.VERSION))
        wire.close = Mock()
        with (
            patch.object(dispatcher._run_pipe, "address"),
            patch.object(dispatcher._run_pipe, "connect", return_value=wire),
        ):
            client = dispatcher.RuntimeClient()
        with self.assertRaisesRegex(RunError, "outcome is unknown"):
            client.call("snapshot")
        self.assertEqual(len(wire.replies()), 2)

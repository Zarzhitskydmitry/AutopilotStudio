import io
import subprocess
import sys
import unittest
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from autopilot_studio import contracts as api
from autopilot_studio import ipc


class FragmentedStream(io.BytesIO):
    def read(self, size=-1):
        return super().read(min(size, 3))


class IpcTests(unittest.TestCase):
    def test_reads_shared_hello_fixture(self):
        fixture = Path(__file__).with_name("fixtures") / "ipc_hello_v1.hex"
        frame = bytes.fromhex(fixture.read_text(encoding="ascii"))
        stream = io.BytesIO(frame)
        self.assertEqual(ipc.read(stream), ipc.Hello(1))
        self.assertIsNone(ipc.read(stream))

    def test_operation_lookup_on_fresh_session_is_a_read_request(self):
        launch = ipc.Request(uuid4(), "launch", {})
        accepted = ipc.Accepted(launch.request_id, api.OperationId(uuid4()))
        restored = ipc.read(io.BytesIO(ipc.encode(accepted)))
        self.assertIsInstance(restored, ipc.Accepted)
        lookup = ipc.operation_status_request(uuid4(), restored.operation_id)
        stream = io.BytesIO(ipc.encode(ipc.Hello(ipc.VERSION)) + ipc.encode(lookup))
        connection = ipc.ServerSession()
        self.assertEqual(connection.receive(ipc.read(stream)), ipc.HelloResult(ipc.VERSION))
        self.assertEqual(connection.receive(ipc.read(stream)), lookup)
        self.assertEqual(lookup.arguments, {"operation_id": str(accepted.operation_id)})
        self.assertNotEqual(lookup.request_id, launch.request_id)
        self.assertEqual(lookup.name, "get_operation")
        self.assertIsNone(ipc.read(stream))

    def test_exact_payload_limit(self):
        empty = ipc.Request(uuid4(), "diagnostic", {"text": ""})
        available = ipc.MAX_PAYLOAD + 4 - len(ipc.encode(empty))
        request = ipc.Request(empty.request_id, empty.name, {"text": "x" * available})
        self.assertEqual(len(ipc.encode(request)), ipc.MAX_PAYLOAD + 4)
        self.assertEqual(ipc.read(io.BytesIO(ipc.encode(request))), request)
        with self.assertRaises(ipc.ProtocolError):
            ipc.encode(ipc.Request(empty.request_id, empty.name, {"text": "x" * (available + 1)}))

    def test_fragmented_utf8_and_consecutive_frames(self):
        first = ipc.Request(uuid4(), "diagnostic", {"text": "Готов"})
        second = ipc.Hello(1)
        stream = FragmentedStream(ipc.encode(first) + ipc.encode(second))
        self.assertEqual(ipc.read(stream), first)
        self.assertEqual(ipc.read(stream), second)
        self.assertIsNone(ipc.read(stream))

    def test_invalid_frames(self):
        for data in (
            b"\0",
            b"\0\0\0\0",
            b"\0\0\0\1\xff",
            b"\0\0\0\2{",
            b"\0\0\0\1{",
            b"\0\x10\0\1",
        ):
            with self.subTest(data=data), self.assertRaises(ipc.ProtocolError):
                ipc.read(io.BytesIO(data))

    def test_oversized_length_is_rejected_before_body_read(self):
        stream = io.BytesIO((ipc.MAX_PAYLOAD + 1).to_bytes(4, "big") + b"body")
        with self.assertRaises(ipc.ProtocolError):
            ipc.read(stream)
        self.assertEqual(stream.tell(), 4)

    def test_handshake_and_operation_lookup(self):
        session = ipc.ServerSession()
        request = ipc.operation_status_request(uuid4(), api.OperationId(uuid4()))
        with self.assertRaises(ipc.ProtocolError):
            session.receive(request)
        rejected = ipc.ServerSession()
        mismatch = rejected.receive(ipc.Hello(2))
        self.assertEqual(mismatch.error.code, api.ErrorCode.VERSION_MISMATCH)
        with self.assertRaises(ipc.ProtocolError):
            rejected.receive(request)
        self.assertIsNone(session.receive(ipc.Hello(1)).error)
        self.assertEqual(session.receive(request), request)
        self.assertEqual(request.name, "get_operation")
        outcome = ipc.Accepted(request.request_id, api.OperationId(uuid4()))
        self.assertEqual(ipc.read(io.BytesIO(ipc.encode(outcome))), outcome)

    def test_outcomes_and_event_use_distinct_ids(self):
        operation = api.OperationId(uuid4())
        lookup = ipc.operation_status_request(uuid4(), operation)
        dispatcher = uuid4()
        for value in (
            ipc.Accepted(uuid4(), operation),
            lookup,
            ipc.cancel_operation_request(uuid4(), operation),
            ipc.Event(dispatcher, 3, "operation_finished", {"state": "stopped"}, operation),
            ipc.Event(dispatcher, 4, "instance_changed", {}),
            ipc.Success(lookup.request_id, {"state": "stopped"}),
            ipc.Failure(
                uuid4(), api.OperationError(api.ErrorCode.FRAME_MEMORY_LIMIT, "Лимит кадров")
            ),
            ipc.HelloResult(1),
            ipc.HelloResult(1, api.OperationError(api.ErrorCode.VERSION_MISMATCH, "Несовместимо")),
        ):
            with self.subTest(value=value):
                self.assertEqual(ipc.read(io.BytesIO(ipc.encode(value))), value)

    def test_ambiguous_or_non_json_fields(self):
        for body in (
            b'{"kind":"hello","payload":{"version":1,"version":2}}',
            b'{"kind":"hello","payload":{"version":NaN}}',
            b'{"kind":"hello","payload":{"version":1e999}}',
            b'{"kind":"unknown","payload":{}}',
            b'{"kind":"request","payload":{"request_id":"bad","name":"get_operation","arguments":{}}}',
            (
                '{"kind":"response","payload":{"request_id":"'
                + str(uuid4())
                + '","result":{},"error":{}}}'
            ).encode("utf-8"),
        ):
            with self.subTest(body=body), self.assertRaises(ipc.ProtocolError):
                ipc.read(io.BytesIO(len(body).to_bytes(4, "big") + body))

    def test_invalid_required_field_is_rejected(self):
        body = b'{"kind":"hello","payload":{"version":true}}'
        with self.assertRaises(ipc.ProtocolError):
            ipc.read(io.BytesIO(len(body).to_bytes(4, "big") + body))


class PublicContractTests(unittest.TestCase):
    def test_snapshot_detects_a_gap_or_dispatcher_restart(self):
        dispatcher = uuid4()
        instance = api.InstanceStatus(
            api.InstanceId(uuid4()), api.ProjectId(uuid4()), api.InstanceState.RUNNING
        )
        snapshot = api.InstanceSnapshot(dispatcher, 4, (instance,))
        self.assertTrue(snapshot.is_followed_by(api.InstanceEvent(dispatcher, 5, instance)))
        for event in (
            api.InstanceEvent(dispatcher, 4, instance),
            api.InstanceEvent(dispatcher, 6, instance),
            api.InstanceEvent(uuid4(), 5, instance),
        ):
            self.assertFalse(snapshot.is_followed_by(event))

    def test_contracts_and_local_adapter_work_without_platform_or_ai_imports(self):
        script = """
import sys
from importlib.abc import MetaPathFinder

class DenyOptionalImports(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'ctypes', 'win32api', 'win32pipe', 'PySide6',
                                     'openai', 'ollama', 'autopilot_studio_native'}:
            raise AssertionError(fullname)

sys.meta_path.insert(0, DenyOptionalImports())
from decimal import Decimal
from autopilot_studio import contracts, ipc

class LocalOcr:
    def capabilities(self):
        return contracts.ProviderCapabilities(1, frozenset({'ocr'}))

    def execute(self, text):
        return contracts.OcrResult(text, 'test-local', (), Decimal(text))

adapter: contracts.Adapter[str, contracts.OcrResult] = LocalOcr()
assert adapter.capabilities().operations == frozenset({'ocr'})
assert adapter.execute('0').number == Decimal(0)
assert ipc.VERSION == 1
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", script], capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_coordinate_origins_and_bounds(self):
        screen = api.CoordinateSpace(api.CoordinateOrigin.SCREEN)
        client = api.CoordinateSpace(api.CoordinateOrigin.CLIENT, uuid4())
        self.assertNotEqual(api.Point(0, 0, screen), api.Point(0, 0, client))
        area = api.Rect(-100, 0, 100, 20, screen)
        self.assertTrue(area.contains(api.Point(-1, 19, screen)))
        self.assertFalse(area.contains(api.Point(0, 19, screen)))
        self.assertFalse(area.contains(api.Point(-1, 20, screen)))
        self.assertFalse(area.contains(api.Point(-1, 19, client)))
        with self.assertRaises(ValueError):
            api.CoordinateSpace(api.CoordinateOrigin.FRAME)
        with self.assertRaises(ValueError):
            api.CoordinateSpace(api.CoordinateOrigin.SCREEN, uuid4())
        with self.assertRaises(ValueError):
            api.Rect(0, 0, -1, 1, screen)

    def test_recognition_outcomes(self):
        self.assertNotEqual(api.NoMatch(), api.LowConfidence())
        result = api.OcrResult("0", "example", (), Decimal(0))
        self.assertEqual(result.number, Decimal(0))
        self.assertIsNone(api.OcrResult("", "example", ()).number)
        self.assertNotEqual(api.ErrorCode.UNSUPPORTED, api.ErrorCode.FRAME_MEMORY_LIMIT)

    def test_frame_copy_and_dimensions(self):
        screen = api.CoordinateSpace(api.CoordinateOrigin.SCREEN)
        ref = api.FrameRef(
            api.FrameId(uuid4()), datetime.now(UTC), "desktop", api.Rect(0, 0, 2, 1, screen)
        )
        descriptor = api.FrameDescriptor(ref.frame_id, 2, 1, 8, 8)
        with self.assertRaises(ValueError):
            api.FrameDescriptor(ref.frame_id, 2, 1, 7, 7)
        with self.assertRaises(ValueError):
            api.Frame(ref, descriptor, b"short")
        with self.assertRaises(ValueError):
            api.Frame(ref, api.FrameDescriptor(api.FrameId(uuid4()), 2, 1, 8, 8), bytes(8))
        self.assertEqual(api.Frame(ref, descriptor, bytes(8)).pixels, bytes(8))

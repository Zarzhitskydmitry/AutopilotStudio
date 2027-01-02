import json
import os
import shutil
import socket
import unittest
from contextlib import nullcontext
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch
from uuid import uuid4

from autopilot_studio import _plugin_worker, ipc
from autopilot_studio.cli import main
from autopilot_studio.contracts import ErrorCode, RunError
from autopilot_studio.plugin_sdk import ExtensionKind, read_manifest
from autopilot_studio.plugins import PluginRegistry

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "plugins"


class _PluginFixtures(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.registry = PluginRegistry()

    def fixture(self, *, id="fixture.python", source="pass\n", runtime="python", **changes):
        root = self.root / str(len(list(self.root.iterdir())))
        root.mkdir()
        path = root / "plugin.json"
        metadata = {
            "id": id,
            "version": "0.1.0",
            "api": "1.0.0",
            "runtime": runtime,
            "entry": "extension.py" if runtime == "python" else "extension.dll",
            "operations": [
                {
                    "id": "describe",
                    "kind": "vision",
                    "title": "Fixture",
                    "help": "Fixture description",
                }
            ],
            "panels": [
                {
                    "id": "panel",
                    "title": "Fixture panel",
                    "help": "Safe plain text",
                    "operations": ["describe"],
                }
            ],
            **changes,
        }
        path.write_text(json.dumps(metadata), encoding="utf-8")
        if runtime == "python":
            (root / "extension.py").write_text(source, encoding="utf-8")
        return path

    def register(self, path):
        manifest, digest = self.registry.register(path)
        self.registry.enable(manifest.id, digest)
        return manifest.id


class PluginTests(_PluginFixtures):
    def test_worker_returns_only_correlated_results_or_generic_errors(self):
        request = ipc.Request(uuid4(), "describe", {"item": 1})
        with (
            patch.object(_plugin_worker.os, "dup", return_value=7),
            patch.object(_plugin_worker.os, "fdopen", side_effect=lambda *a, **k: nullcontext()),
            patch.object(_plugin_worker.os, "dup2"),
            patch.object(ipc, "read", return_value=request) as read,
            patch.object(ipc, "write") as write,
            patch.object(_plugin_worker.runpy, "run_path") as load,
        ):
            load.return_value = {
                "PLUGIN_API_VERSION": "1.0.0",
                "invoke": lambda op, payload: payload,
            }
            self.assertEqual(_plugin_worker.main(self.root, False), 0)
            self.assertEqual(
                write.call_args.args[1], ipc.Success(request.request_id, request.arguments)
            )
            load.return_value["PLUGIN_API_VERSION"] = "2.0.0"
            _plugin_worker.main(self.root, False)
            self.assertEqual(write.call_args.args[1].error.code, ErrorCode.UNSUPPORTED)
            load.side_effect = RuntimeError("private fixture")
            _plugin_worker.main(self.root, False)
            self.assertEqual(write.call_args.args[1].error.message, "Plugin invocation failed")
            read.return_value = None
            self.assertEqual(_plugin_worker.main(self.root, False), 2)

    def test_native_response_buffer_requires_valid_size(self):
        def result(name, name_size, data, data_size, output, capacity):
            self.assertEqual(name[:name_size], b"describe")
            self.assertEqual(data[:data_size], b"{}")
            output.value = b'{"ready":true}'
            return len(output.value)

        with patch("ctypes.CDLL") as loader:
            loader.return_value.autopilot_plugin_abi.return_value = 1
            call = loader.return_value.autopilot_plugin_call
            call.side_effect = result
            self.assertEqual(
                _plugin_worker._rust(self.root / "extension.dll", "describe", {}), {"ready": True}
            )
            call.side_effect = None
            call.return_value = 999999
            with self.assertRaises(ValueError):
                _plugin_worker._rust(self.root / "extension.dll", "describe", {})

    def test_metadata_compatibility_and_help_without_importing(self):
        path = self.fixture(source="raise RuntimeError('must never import for metadata')")
        manifest = read_manifest(path)
        docs = dict(manifest.documentation())
        self.assertIn("Fixture description", docs["fixture.python.describe"])
        self.assertIn("fixture.python.describe", docs["fixture.python · Fixture panel"])
        with patch("sys.stdout", new_callable=StringIO) as output:
            self.assertEqual(main(["plugin", "help", str(path)]), 0)
            self.assertEqual(
                json.loads(output.getvalue())["fixture.python · Fixture panel"],
                "Safe plain text\n\nfixture.python.describe",
            )
        for change in (
            {"api": "2.0.0"},
            {"runtime": "rust", "abi": 2},
            {"permissions": ["network"]},
        ):
            with self.subTest(change=change), self.assertRaises(RunError):
                self.registry.register(self.fixture(**change))
        for entry in ("../extension.py", "CON.py", "extension.py:stream", "name\\other.py"):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                read_manifest(self.fixture(entry=entry))

    def test_snapshot_approval_and_type_scoped_adapter(self):
        path = self.fixture(source="value = 1\n")
        manifest, digest = self.registry.register(path)
        (path.parent / "extension.py").write_text("value = 2\n", encoding="utf-8")
        with self.assertRaises(RunError) as disabled:
            self.registry.invoke(manifest.id, "describe", {})
        self.assertIs(disabled.exception.code, ErrorCode.ACCESS_DENIED)
        with self.assertRaises(RunError):
            self.registry.enable(manifest.id, "different")
        self.registry.enable(manifest.id, digest)
        with self.assertRaises(RunError):
            self.registry.adapter(manifest.id, ExtensionKind.INPUT, "describe")
        adapter = self.registry.adapter(manifest.id, ExtensionKind.VISION, "describe")
        with patch("autopilot_studio.plugins._isolated_call", return_value={"ok": True}) as invoke:
            self.assertEqual(adapter({"value": 4}), {"ok": True})
            self.assertEqual(invoke.call_args.args[0].payload.decode().splitlines(), ["value = 1"])
            self.registry.disable(manifest.id)
            with self.assertRaises(RunError):
                adapter({})
            self.assertEqual(invoke.call_count, 1)

    def test_disable_cancels_running_invocation_and_rejects_late_reply(self):
        identity = self.register(self.fixture())
        entered = Event()
        errors = []

        def late_reply(item, operation, payload, cancel, deadline):
            entered.set()
            self.assertTrue(cancel.wait(3))
            return {"late": True}

        def call():
            try:
                self.registry.invoke(identity, "describe", {})
            except RunError as error:
                errors.append(error.code)

        with patch("autopilot_studio.plugins._isolated_call", side_effect=late_reply):
            worker = Thread(target=call)
            worker.start()
            self.assertTrue(entered.wait(3))
            with self.assertRaises(RunError) as busy:
                self.registry.invoke(identity, "describe", {})
            self.assertIs(busy.exception.code, ErrorCode.QUEUE_FULL)
            self.registry.disable(identity)
            worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [ErrorCode.CANCELLED])

    def test_incompatible_native_binary_and_abi_are_rejected(self):
        path = self.fixture(runtime="rust", abi=1)
        (path.parent / "extension.dll").write_bytes(b"not a PE file")
        with self.assertRaises(RunError) as denied:
            self.registry.register(path)
        self.assertIs(denied.exception.code, ErrorCode.UNSUPPORTED)
        with patch("ctypes.CDLL") as loader, self.assertRaises(RunError) as denied:
            loader.return_value.autopilot_plugin_abi.return_value = 2
            _plugin_worker._rust(path.parent / "extension.dll", "describe", {})
        self.assertIs(denied.exception.code, ErrorCode.UNSUPPORTED)
        loader.return_value.autopilot_plugin_call.assert_not_called()


@unittest.skipUnless(
    os.name == "nt" and os.getenv("PLUG01_LIVE") == "1", "requires verified Windows LPAC"
)
class PluginIsolationTests(_PluginFixtures):
    def test_examples_and_native_probe_run_in_verified_lpac(self):
        python = self.register(EXAMPLES / "python" / "plugin.json")
        self.assertEqual(
            self.registry.invoke(python, "describe", {"x": 1}), {"runtime": "python", "fields": 1}
        )
        rust = self.fixture(id="fixture.rust", runtime="rust", abi=1)
        shutil.copyfile(os.environ["PLUG01_DLL"], rust.parent / "extension.dll")
        native = self.register(rust)
        self.assertEqual(
            self.registry.invoke(native, "describe", {}), {"runtime": "rust", "input_bytes": 2}
        )

        fixture = self.root / "outside.txt"
        fixture.write_text("synthetic fixture", encoding="utf-8")
        self.assertEqual(fixture.read_text(encoding="utf-8"), "synthetic fixture")
        probe = self.fixture(
            id="fixture.rust_probe",
            runtime="rust",
            abi=1,
            panels=[],
            operations=[
                {
                    "id": "probe",
                    "kind": "function",
                    "title": "Probe",
                    "help": "Checks a controlled outside fixture",
                },
            ],
        )
        shutil.copyfile(os.environ["PLUG01_PROBE_DLL"], probe.parent / "extension.dll")
        native_probe = self.register(probe)
        result = self.registry.invoke(
            native_probe, "probe", {"file_hex": str(fixture).encode().hex()}
        )
        self.assertEqual(result, {"file_denied": True, "child_denied": True})

    def test_python_plugin_denies_outside_file_network_and_child_process(self):
        fixture = self.root / "outside.txt"
        fixture.write_text("synthetic fixture", encoding="utf-8")
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(0.1)
        plugin = self.register(
            self.fixture(
                source="""
import sys
from pathlib import Path
PLUGIN_API_VERSION = '1.0.0'

def denied(action):
    try:
        action()
    except (OSError, ImportError):
        return True
    return False

def connect(port):
    import socket
    with socket.create_connection(('127.0.0.1', port), timeout=.2):
        pass

def start_child():
    import subprocess
    subprocess.run([sys.executable, '--version'], timeout=2, capture_output=True)

def invoke(operation, payload):
    print('fixture stdout cannot enter IPC')
    return {
        'file': denied(lambda: Path(payload['file']).read_bytes()),
        'network': denied(lambda: connect(payload['port'])),
        'child': denied(start_child),
    }
"""
            )
        )
        reply = self.registry.invoke(
            plugin, "describe", {"file": str(fixture), "port": listener.getsockname()[1]}
        )
        self.assertEqual(reply, {"file": True, "network": True, "child": True})
        with self.assertRaises(TimeoutError):
            listener.accept()

    def test_crash_timeout_and_incompatible_python_leave_other_plugin_available(self):
        scripts = {
            "fixture.crash": (
                "import os\nPLUGIN_API_VERSION='1.0.0'\ndef invoke(op,payload): os._exit(5)\n",
                ErrorCode.TARGET_UNAVAILABLE,
            ),
            "fixture.timeout": (
                "from time import sleep\nPLUGIN_API_VERSION='1.0.0'\ndef invoke(op,payload): sleep(60)\n",
                ErrorCode.EXECUTION_TIMEOUT,
            ),
            "fixture.old": (
                "PLUGIN_API_VERSION='2.0.0'\ndef invoke(op,payload): return {}\n",
                ErrorCode.UNSUPPORTED,
            ),
        }
        python = self.register(EXAMPLES / "python" / "plugin.json")
        for identity, (source, code) in scripts.items():
            with self.subTest(identity=identity):
                self.register(self.fixture(id=identity, source=source))
                with self.assertRaises(RunError) as failed:
                    self.registry.invoke(identity, "describe", {}, timeout=3)
                self.assertIs(failed.exception.code, code)
                self.assertEqual(
                    self.registry.invoke(python, "describe", {}), {"runtime": "python", "fields": 0}
                )

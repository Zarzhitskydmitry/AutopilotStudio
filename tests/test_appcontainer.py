import json
import os
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from _restricted_runtime import stage_worker

from autopilot_studio.contracts import ErrorCode, RunError


class RestrictedRuntimeTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "requires the Windows Python layout")
    def test_stage_has_only_selected_script_and_no_site_packages(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        source = root / "script.py"
        source.write_text("pass", encoding="utf-8")
        (root / "private.txt").write_text("private fixture", encoding="utf-8")
        stage = root / "stage"
        stage.mkdir()
        layout = stage_worker(stage, source)
        self.assertEqual(layout.script.read_text(encoding="utf-8"), "pass")
        self.assertTrue(layout.python.is_file())
        self.assertTrue((stage / "app" / "autopilot_studio" / "_script_worker.py").is_file())
        self.assertFalse(any(stage.rglob("private.txt")))
        self.assertFalse(any(stage.rglob("site-packages")))

    def test_unknown_platform_fails_closed(self):
        from unittest.mock import patch

        from _restricted_runtime import check_platform

        with patch("_restricted_runtime.sys.platform", "linux"):
            with self.assertRaises(RunError) as error:
                check_platform()
            self.assertEqual(error.exception.code, ErrorCode.UNSUPPORTED)

    @unittest.skipUnless(
        sys.platform == "win32" and os.getenv("SEC02_PYTHON_LIVE") == "1",
        "requires the CPython compatibility probe SEC02_PYTHON_LIVE=1",
    )
    def test_restricted_cpython_completes_startup(self):
        from _appcontainer_win32 import Container

        root = Path(self.enterContext(TemporaryDirectory()))
        source = root / "script.py"
        source.write_text("pass", encoding="utf-8")
        with Container() as container:
            layout = stage_worker(container.root, source)
            process, job = container.launch(
                layout.python,
                [
                    "-I",
                    "-S",
                    "-c",
                    "import sys\n"
                    "sys.stderr = sys.stdout\n"
                    "from pathlib import Path\n"
                    "assert Path('probe-control').read_bytes() == b'control'\n"
                    "try:\n"
                    "    Path('probe-denied').read_bytes()\n"
                    "except PermissionError:\n"
                    "    pass\n"
                    "else:\n"
                    "    raise SystemExit(11)\n"
                    "import ctypes, os\n"
                    "assert ctypes.windll.kernel32.GetCurrentProcessId() == os.getpid()\n"
                    "callback = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int)(lambda value: value + 1)\n"
                    "assert callback(41) == 42\n"
                    "try:\n"
                    "    user32 = ctypes.WinDLL('user32.dll', use_last_error=True)\n"
                    "except OSError as error:\n"
                    "    assert error.winerror in (5, 1114), error\n"
                    "else:\n"
                    "    user32.OpenInputDesktop.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)\n"
                    "    user32.OpenInputDesktop.restype = ctypes.c_void_p\n"
                    "    assert not user32.OpenInputDesktop(0, False, 1)\n"
                    "print(input())\n",
                ],
            )
            try:
                process.stdin.write(b"container-pipe\n")
                process.stdin.flush()
                status = process.wait(timeout=10)
                output = process.stdout.read().strip()
                self.assertEqual(
                    status, 0, f"Restricted CPython exited with 0x{status:08X}: {output!r}"
                )
                self.assertEqual(output, b"container-pipe")
            finally:
                job.cleanup(process, 5)
                job.close()
                process.stdin.close()
                process.stdout.close()
                process.close()

    @unittest.skipUnless(sys.platform == "win32", "requires Windows jobs")
    def test_create_job_before_process_and_reject_closed_handle(self):
        from autopilot_studio._run_job import ProcessJob

        job = ProcessJob(None, single_process=True)
        try:
            self.assertGreater(job.handle, 0)
            self.assertEqual(job.active(), 0)
        finally:
            job.close()
        with self.assertRaises(RuntimeError):
            _ = job.handle

    @unittest.skipUnless(sys.platform == "win32", "requires the Windows dispatcher")
    def test_restricted_user_script_is_not_started_before_platform_acceptance(self):
        from autopilot_studio._permissions import TrustMode
        from autopilot_studio.runtime import RunManager, RunSpec

        root = Path(self.enterContext(TemporaryDirectory()))
        marker = root / "executed.txt"
        script = root / "probe.py"
        script.write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n", encoding="utf-8"
        )
        with RunManager() as manager, self.assertRaises(RunError) as error:
            manager.start(RunSpec(uuid4(), script, trust_mode=TrustMode.RESTRICTED))
        self.assertEqual(error.exception.code, ErrorCode.UNSUPPORTED)
        self.assertFalse(marker.exists())

    @unittest.skipUnless(
        sys.platform == "win32" and os.getenv("SEC02_LIVE") == "1",
        "requires the native AppContainer test SEC02_LIVE=1",
    )
    def test_real_native_container_denies_direct_access_but_uses_broker(self):
        import winreg

        from _appcontainer_win32 import Container

        from autopilot_studio import ipc, runtime
        from autopilot_studio.contracts import OperationError

        compiler = os.environ.get("SEC02_CC")
        self.assertTrue(compiler, "Set SEC02_CC to the installed x64 clang executable")
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        private_file = root / "private.txt"
        private_file.write_text("synthetic private data", encoding="utf-8")
        registry_path = rf"Software\AutoPilotStudio.Sec02.Test.{uuid4().hex}"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, registry_path) as key:
            winreg.SetValueEx(key, "Probe", 0, winreg.REG_SZ, "synthetic registry data")
        self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, registry_path)
        with (
            socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener,
            Container() as container,
            runtime.RunManager() as manager,
        ):
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with socket.create_connection(listener.getsockname(), timeout=1):
                client, _ = listener.accept()
                client.close()
            write, read, denied = uuid4(), uuid4(), uuid4()
            frames = {
                "hello_frame": ipc.Hello(ipc.VERSION),
                "hello_reply": ipc.HelloResult(ipc.VERSION),
                "ready_frame": ipc.Request(uuid4(), "ready", {}),
                "write_frame": ipc.Request(
                    write,
                    "project.write",
                    {
                        "namespace": "fixture",
                        "key": "probe",
                        "revision": None,
                        "value": "received",
                    },
                ),
                "write_reply": ipc.Success(write, {"revision": 1}),
                "read_frame": ipc.Request(
                    read,
                    "project.read",
                    {
                        "namespace": "fixture",
                        "key": "probe",
                    },
                ),
                "read_reply": ipc.Success(read, {"revision": 1, "value": "received"}),
                "denied_frame": ipc.Request(
                    denied,
                    "project.read",
                    {
                        "namespace": "outside",
                        "key": "probe",
                    },
                ),
                "denied_reply": ipc.Failure(
                    denied,
                    OperationError(ErrorCode.ACCESS_DENIED, "Project namespace permission denied"),
                ),
                "finished_frame": ipc.Request(uuid4(), "finished", {"exception": ""}),
            }
            header = [
                f"#define PROBE_PORT {listener.getsockname()[1]}",
                f"#define PROBE_PARENT {os.getpid()}",
                f"static const wchar_t private_file[] = L{json.dumps(str(private_file))};",
                f"static const wchar_t registry_path[] = L{json.dumps(registry_path)};",
                *(
                    f"static unsigned char {name}[] = {{{','.join(map(str, ipc.encode(message)))}}};"
                    for name, message in frames.items()
                ),
            ]
            (root / "probe_config.h").write_text("\n".join(header), encoding="ascii")
            executable = root / "probe.exe"
            fixture = Path(__file__).parent / "fixtures" / "sec02" / "native_probe.c"
            compiled = subprocess.run(
                [
                    compiler,
                    "-O2",
                    "-fno-stack-protector",
                    "-nostdlib",
                    "-Wl,--entry=mainCRTStartup",
                    "-Wl,--subsystem=console",
                    "-I",
                    str(root),
                    str(fixture),
                    "-lkernel32",
                    "-ladvapi32",
                    "-lws2_32",
                    "-o",
                    str(executable),
                ],
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(compiled.returncode, 0, compiled.stderr.decode(errors="replace"))
            from shutil import copyfile

            probe = Path(copyfile(executable, container.root / executable.name))
            for check, message in (
                ("_access_check", "LPAC access check"),
                ("_mitigation", "mitigation was not applied"),
                ("_current_job", "outside its dedicated job"),
            ):
                with (
                    self.subTest(check=check),
                    patch(f"autopilot_studio._appcontainer_win32.{check}", return_value=True),
                    self.assertRaisesRegex(OSError, message),
                ):
                    container.launch(probe, [])
            with (
                patch.object(container, "package", "S-1-15-2-1"),
                self.assertRaisesRegex(OSError, "did not satisfy the AppContainer policy"),
            ):
                container.launch(probe, [])

            waiting, waiting_job = container.launch(probe, [])
            try:
                with self.assertRaises(TimeoutError):
                    waiting.wait(timeout=0)
                waiting.kill()
                self.assertNotEqual(waiting.wait(timeout=5), 0)
            finally:
                waiting_job.cleanup(waiting, 5)
                waiting_job.close()
                waiting.stdin.close()
                waiting.stdout.close()
                waiting.close()

            worker, job = container.launch(probe, [])
            try:
                # Exercise the actual supervisor and worker-channel broker with the native
                # fixture. Product admission for restricted Python remains fail-closed.
                placeholder = root / "placeholder.py"
                placeholder.write_text(
                    "raise AssertionError('must never execute')", encoding="utf-8"
                )
                with (
                    patch.object(runtime.subprocess, "Popen", return_value=worker),
                    patch("autopilot_studio._run_job.ProcessJob", return_value=job),
                ):
                    operation = manager.start(
                        runtime.RunSpec(
                            uuid4(),
                            placeholder,
                            trusted=True,
                            grants=(("fixture", frozenset({"read", "write"})),),
                        )
                    )
                    started = manager.wait_operation(operation, timeout=8)
                status = worker.wait(timeout=8)
                self.assertEqual(status, 0, f"Native isolation probe stage {status}")
                self.assertIsNone(started.error)
                end = time.monotonic() + 8
                while not manager.info(started.instance_id).cleanup_confirmed:
                    self.assertLess(time.monotonic(), end, "Restricted fixture cleanup failed")
                    time.sleep(0.01)
                audit = manager.permission_status(started.instance_id)["audit"]
                self.assertTrue(any(row["event"] == "allowed" for row in audit))
                self.assertTrue(any(row["event"] == "denied" for row in audit))
                listener.setblocking(False)
                with self.assertRaises(BlockingIOError):
                    listener.accept()
            finally:
                manager.close()
                job.close()
                worker.stdin.close()
                worker.stdout.close()
                worker.close()

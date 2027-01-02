import os
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from autopilot_studio._permissions import PermissionBroker, TrustMode, authorize_launch
from autopilot_studio._secrets import SecretAddress, WindowsCredentialStore
from autopilot_studio.contracts import ErrorCode, InstanceId, ProjectId, RunError


class PermissionTests(unittest.TestCase):
    def test_trust_selection_never_falls_back_to_full_user_rights(self):
        self.assertEqual(authorize_launch(None, True), TrustMode.TRUSTED)
        self.assertEqual(authorize_launch(TrustMode.USER, True), TrustMode.USER)
        for mode, confirmed in (
            (None, False),
            (TrustMode.USER, False),
            (TrustMode.RESTRICTED, True),
            ("unknown", True),
        ):
            with self.subTest(mode=mode), self.assertRaises((RunError, ValueError)):
                authorize_launch(mode, confirmed)

    def test_lease_denies_other_resources_and_revoked_and_expired_operations(self):
        clock = [10.0]
        broker = PermissionBroker(clock=lambda: clock[0])
        project = ProjectId(uuid4())
        first = broker.issue(InstanceId(uuid4()), project, TrustMode.USER, deadline=15)
        second = broker.issue(InstanceId(uuid4()), project, TrustMode.USER)
        first.check("project", allowed=True)
        with self.assertRaises(RunError) as denied:
            first.check("project", allowed=False)
        self.assertEqual(denied.exception.code, ErrorCode.ACCESS_DENIED)
        first.check("desktop")
        clock[0] = 15
        with self.assertRaises(RunError):
            first.check("desktop")
        self.assertEqual(first.status()["state"], "expired")
        self.assertTrue(second.revoke())
        self.assertFalse(second.revoke())
        with self.assertRaises(RunError):
            second.check("project")
        self.assertEqual(
            [row["event"] for row in first.status()["audit"]],
            ["issued", "denied", "expired", "denied"],
        )

    def test_secret_values_never_cross_broker_return_or_failure(self):
        address = SecretAddress(ProjectId(uuid4()), "fixture", "example")
        secret = b"synthetic-" + uuid4().hex.encode()

        class FixtureStore:
            def read(self, key):
                self.assert_address(key)
                return bytearray(secret)

            def assert_address(self, key):
                if key != address:
                    raise AssertionError("Wrong secret address")

        broker = PermissionBroker(store=FixtureStore())
        lease = broker.issue(
            InstanceId(uuid4()), address.project, TrustMode.USER, secrets=(address,)
        )
        received = []

        def consumer(data):
            received.append(bytes(data))
            return data

        self.assertIsNone(broker.use_secret(lease, address, consumer))
        self.assertEqual(received, [secret])
        with self.assertRaises(RunError) as wrong_project:
            broker.use_secret(
                lease, SecretAddress(ProjectId(uuid4()), "fixture", "example"), consumer
            )
        self.assertEqual(wrong_project.exception.code, ErrorCode.ACCESS_DENIED)

        def broken(data):
            raise RuntimeError(bytes(data))

        with self.assertRaises(RunError) as failure:
            broker.use_secret(lease, address, broken)
        self.assertNotIn(secret.decode(), str(failure.exception))
        self.assertNotIn(secret.decode(), repr(lease.status()))

    def test_operator_cli_takes_values_from_hidden_input_and_prints_no_value(self):
        from autopilot_studio import cli

        project = str(uuid4())
        arguments = ["--project", project, "--provider", "fixture", "--name", "example"]
        value = f"synthetic-{uuid4()}"
        with (
            patch("autopilot_studio._security_cli.getpass", return_value=value),
            patch("autopilot_studio._security_cli.WindowsCredentialStore") as vault,
            redirect_stdout(StringIO()) as output,
        ):
            seen = []
            vault.return_value.write.side_effect = lambda _, data: seen.append(bytes(data))
            self.assertEqual(cli.main(["security", "secret-set", *arguments]), 0)
            self.assertEqual(seen, [value.encode()])
            self.assertEqual(output.getvalue(), "Credential saved\n")
            vault.return_value.delete.return_value = True
            self.assertEqual(cli.main(["security", "secret-remove", *arguments, "--confirm"]), 0)
            vault.return_value.delete.return_value = False
            self.assertEqual(cli.main(["security", "secret-remove", *arguments, "--confirm"]), 0)
            self.assertNotIn(value, output.getvalue())

    def test_bad_launch_profiles_and_credential_addresses_are_rejected(self):
        from getpass import GetPassWarning

        from autopilot_studio import cli
        from autopilot_studio._permissions import grant_lifetime

        for value in (0, -1, 86401, float("inf"), float("nan"), True, "100"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                grant_lifetime(value)
        project = ProjectId(uuid4())
        for provider, name in (
            ("../invalid", "key"),
            ("Fixture", "key"),
            ("fixture", ""),
            ("f", "a" * 65),
        ):
            with self.subTest(provider=provider, name=name), self.assertRaises(ValueError):
                SecretAddress(project, provider, name)
        arguments = [
            "security",
            "secret-set",
            "--project",
            str(project),
            "--provider",
            "demo",
            "--name",
            "example",
        ]
        with (
            patch("autopilot_studio._security_cli.WindowsCredentialStore") as vault,
            patch("autopilot_studio._security_cli.getpass", side_effect=GetPassWarning),
            redirect_stderr(StringIO()) as stderr,
        ):
            self.assertEqual(cli.main(arguments), 1)
            self.assertIn("hidden input", stderr.getvalue())
            vault.return_value.write.assert_not_called()
            self.assertEqual(cli.main([*arguments[:-1], "../invalid"]), 1)
            with patch("autopilot_studio._security_cli.getpass", return_value="\ud800"):
                self.assertEqual(cli.main(arguments), 1)
                self.assertIn("cannot be encoded", stderr.getvalue())

    def test_permission_cli_builds_explicit_scope_and_rejects_bad_requests(self):
        from autopilot_studio import cli, ipc
        from autopilot_studio.dispatcher import _dispatch

        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        project = str(uuid4())
        instance = uuid4()
        start = ["run", "start", str(folder / "example.py"), "--project", project]
        options = ["--user", "--grant-ttl", "30", "--grant", "example=read"]
        if sys.platform == "win32":
            options += [
                "--allow-window",
                "Example",
                "--allow-capture",
                "--capture-region",
                "Example=0,0,20,20",
                "--allow-export",
                str(folder / "cap.bmp"),
            ]
        with (
            patch("autopilot_studio.dispatcher.RuntimeClient") as client,
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            call = client.return_value.__enter__.return_value.call
            call.return_value = {}
            self.assertEqual(cli.main([*start, *options]), 0)
            name, data = call.call_args.args
            self.assertEqual(name, "start")
            self.assertEqual(data["trust_mode"], "user")
            self.assertEqual(data["grant_ttl"], 30)
            if sys.platform == "win32":
                self.assertEqual(data["desktop"]["regions"], {"Example": [0, 0, 20, 20]})
                self.assertEqual(data["desktop"]["exports"], [str(folder / "cap.bmp")])
            self.assertEqual(cli.main(["run", "permissions", str(instance)]), 0)
            call.assert_called_with("permissions", {"instance_id": str(instance)})
            self.assertEqual(cli.main(["run", "revoke-permissions", str(instance)]), 0)
            call.assert_called_with("revoke-permissions", {"instance_id": str(instance)})
            self.assertEqual(cli.main([*start, "--restricted"]), 0)
            self.assertEqual(call.call_args.args[1]["trust_mode"], "restricted")
            self.assertFalse(call.call_args.args[1]["trusted"])
            for arguments in (
                ["--user", "--capture-region", "broken"],
                ["--user", "--grant", "bad"],
            ):
                self.assertEqual(cli.main([*start, *arguments]), 1)
        for invalid in (
            {"grant_ttl": True},
            {"trust_mode": "user", "trusted": True, "confirm_user": True},
            {"desktop": {"regions": []}},
            {"desktop": {"exports": "text"}},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                _dispatch(Mock(), ipc.Request(uuid4(), "start", {**data, **invalid}))

    @unittest.skipUnless(sys.platform == "win32", "requires Windows paths")
    def test_desktop_permission_covers_bound_window_named_region_and_owned_export(self):
        from autopilot_studio._desktop_broker import DesktopBroker, DesktopGrant, DesktopOwner
        from autopilot_studio.contracts import CoordinateOrigin, CoordinateSpace, FrameRef, Rect

        with patch("autopilot_studio._desktop_broker.WindowManager") as factory:
            broker = DesktopBroker()
        self.addCleanup(broker.close)
        owner = InstanceId(uuid4())
        lease = PermissionBroker().issue(owner, ProjectId(uuid4()), TrustMode.USER)
        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        destination = folder / "test.png"
        with self.assertRaises(ValueError):
            DesktopGrant(("window",), capture=True, regions=(("different", (0, 0, 5, 5)),))
        with self.assertRaises(ValueError):
            DesktopGrant(("window",), capture=True, exports=(Path("relative.png"),))
        scope = DesktopOwner(
            DesktopGrant(
                ("window",),
                capture=True,
                regions=(("window", (1, 2, 60, 40)),),
                exports=(destination,),
            ),
            lease=lease,
        )
        with self.assertRaises(ValueError):
            DesktopGrant(("window",), regions=(("window", (0, 0, 5, 5)),), input=True)
        for invalid in ([0, 0, -1, 1], [True, 1, 2, 3], [1, 2, 3], "bad"):
            from autopilot_studio._desktop_broker import parse_capture_area

            with self.assertRaises(ValueError):
                parse_capture_area(invalid)
        windows = factory.return_value
        windows.find_windows.return_value = (Mock(title="window"),)
        windows.select.return_value.window_id = uuid4()
        windows.inspect.return_value.title = "window"
        windows_id = broker._call(owner, scope, "select", {"title": "window", "pid": None})["id"]
        broker._capture = Mock()
        ref = FrameRef(
            uuid4(),
            datetime.now(timezone.utc),
            "wgc",
            Rect(1, 2, 60, 40, CoordinateSpace(CoordinateOrigin.SCREEN)),
        )
        broker._capture.capture.return_value = ref
        broker._capture.describe.return_value.width = 60
        broker._capture.describe.return_value.height = 40
        for area in ([0, 0, 60, 40], [1, 2, 61, 40]):
            with self.assertRaises(RunError):
                broker._call(
                    owner, scope, "capture", {"id": windows_id, "timeout": 1, "area": area}
                )
        broker._capture.capture.assert_not_called()
        fields = {"id": windows_id, "timeout": 1}
        frame_id = broker._call(owner, scope, "capture", fields)["id"]
        area = broker._capture.capture.call_args.kwargs["area"]
        self.assertEqual((area.left, area.top, area.width, area.height), (1, 2, 60, 40))
        with self.assertRaises(RunError):
            broker._call(owner, scope, "export", {"id": str(uuid4()), "path": str(destination)})
        with self.assertRaises(RunError):
            broker._call(
                owner, scope, "export", {"id": frame_id, "path": str(folder / "other.png")}
            )
        broker._call(owner, scope, "export", {"id": frame_id, "path": str(destination)})
        export_check = broker._capture.export.call_args.kwargs
        self.assertTrue(export_check["authorize"](destination))
        export_check["before_publish"]()
        with patch.object(Path, "resolve", return_value=folder / "redirected.png"):
            with self.assertRaises(RunError):
                export_check["before_publish"]()
        windows.inspect.return_value.title = "different"
        with self.assertRaises(RunError):
            broker._call(owner, scope, "capture", fields)
        lease.revoke()
        with self.assertRaises(RunError):
            export_check["before_publish"]()

    @unittest.skipUnless(
        sys.platform == "win32" and os.getenv("SEC01_DESKTOP") == "1",
        "requires Windows Graphics Capture and SEC01_DESKTOP=1",
    )
    def test_windows_granted_frame_exports_only_to_approved_path_before_revocation(self):
        import ctypes
        import tkinter as tk

        from autopilot_studio._desktop_broker import DesktopBroker, DesktopGrant, DesktopOwner

        root = tk.Tk()
        self.addCleanup(root.destroy)
        title = f"AutoPilot SEC-01 fixture {uuid4()}"
        root.title(title)
        root.geometry("220x160+160+120")
        root.attributes("-topmost", True)
        canvas = tk.Canvas(root, bg="white", highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        canvas.create_rectangle(10, 10, 40, 35, fill="red")
        root.update()
        ctypes.WinDLL("dwmapi").DwmFlush()

        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        destination = folder / "approved.bmp"
        owner = InstanceId(uuid4())
        lease = PermissionBroker().issue(owner, ProjectId(uuid4()), TrustMode.USER)
        scope = DesktopOwner(
            DesktopGrant(
                (title,), capture=True, regions=((title, (0, 0, 64, 48)),), exports=(destination,)
            ),
            lease=lease,
        )
        broker = DesktopBroker()
        self.addCleanup(broker.close)
        self.addCleanup(broker.finish, owner, scope, 5.0)

        def call(name, data):
            operation = broker.submit(owner, scope, name, data)
            deadline = time.monotonic() + 8
            while not operation.done():
                root.update()
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            return operation.result()

        window = call("select", {"title": title, "pid": os.getpid()})
        captured = call("capture", {"id": window["id"], "timeout": 5})
        self.assertEqual((captured["width"], captured["height"]), (64, 48))
        external = folder / "unapproved.bmp"
        with self.assertRaises(RunError):
            call("export", {"id": captured["id"], "path": str(external)})
        self.assertFalse(external.exists())
        call("export", {"id": captured["id"], "path": str(destination)})
        self.assertTrue(destination.read_bytes().startswith(b"BM"))
        lease.revoke()
        broker.revoke(owner, scope)
        with self.assertRaises(RunError):
            broker.submit(owner, scope, "capture", {"id": window["id"], "timeout": 1})

    @unittest.skipUnless(
        sys.platform == "win32" and os.getenv("SEC01_LIVE") == "1",
        "requires Windows Credential Manager and SEC01_LIVE=1",
    )
    def test_windows_credential_persists_locally_and_never_enters_project_export(self):
        from autopilot_studio._project_archive import export_archive
        from autopilot_studio.projects import Project
        from autopilot_studio.runtime import RunManager, RunSpec

        folder = Path(self.enterContext(TemporaryDirectory()))
        project = Project.create(folder / "workspace")
        address = SecretAddress(project.manifest.project_id, "fixture", "synthetic")
        payload = b"credential-fixture-" + uuid4().hex.encode()
        vault = WindowsCredentialStore()
        self.addCleanup(vault.delete, address)
        vault.write(address, payload)
        self.assertEqual(WindowsCredentialStore().read(address), payload)
        path = project.path("main.py")
        path.write_text("from autopilot_studio.api import sleep\nsleep(30)\n", encoding="utf-8")
        with RunManager() as manager:
            other = SecretAddress(ProjectId(uuid4()), "fixture", "synthetic")
            with self.assertRaises(ValueError):
                manager.start(
                    RunSpec(project.manifest.project_id, path, trusted=True, credentials=(other,))
                )
            run = manager.wait_operation(
                manager.start(
                    RunSpec(project.manifest.project_id, path, trusted=True, credentials=(address,))
                ),
                timeout=5,
            )
            self.assertIsNone(run.error)
            received = []
            manager._use_credential(
                run.instance_id, address, lambda value: received.append(bytes(value))
            )
            self.assertEqual(received, [payload])
            self.assertNotIn(payload.decode(), repr(manager.journal(run.instance_id)))
            self.assertNotIn(payload.decode(), repr(manager.permission_status(run.instance_id)))
            manager.revoke_permissions(run.instance_id)
            with self.assertRaises(RunError):
                manager._use_credential(
                    run.instance_id, address, lambda value: self.fail("revoked")
                )
            stopped = manager.wait_operation(manager.stop(run.instance_id), timeout=5)
            self.assertIsNone(stopped.error)
        archive = folder / "test.zip"
        export_archive(project, archive)
        from zipfile import ZipFile

        with ZipFile(archive) as exported:
            for name in exported.namelist():
                self.assertNotIn(payload, exported.read(name))
        self.assertTrue(vault.delete(address))
        self.assertFalse(vault.delete(address))
        with self.assertRaises(RunError):
            vault.read(address)
        with self.assertRaises(ValueError):
            vault.write(address, b"")
        with self.assertRaises(ValueError):
            vault.write(address, b"x" * 2561)

    @unittest.skipUnless(sys.platform == "win32", "requires the Win32 binding")
    def test_credential_failures_do_not_return_values_or_native_details(self):
        import ctypes

        from autopilot_studio import _credential_win32 as native

        key = SecretAddress(ProjectId(uuid4()), "fixture", "example")
        vault = WindowsCredentialStore()
        for function, command, status, code in (
            ("_write", lambda: vault.write(key, b"synthetic"), 5, ErrorCode.ACCESS_DENIED),
            ("_delete", lambda: vault.delete(key), 1312, ErrorCode.TARGET_UNAVAILABLE),
        ):
            ctypes.set_last_error(status)
            with (
                patch.object(native, function, return_value=False),
                self.assertRaises(RunError) as error,
            ):
                command()
            self.assertEqual(error.exception.code, code)
            self.assertNotIn(str(status), str(error.exception))
        invalid = native._Credential(CredentialBlobSize=0)

        def return_invalid(_name, _type, _flags, result):
            result._obj.contents = invalid
            return True

        with (
            patch.object(native, "_read", side_effect=return_invalid),
            patch.object(native, "_free") as release,
            self.assertRaises(RunError),
        ):
            vault.read(key)
        release.assert_called_once()

    @unittest.skipUnless(sys.platform == "win32", "requires Windows processes")
    def test_worker_permission_lease_is_bound_to_run_and_revocation_cannot_restart_it(self):
        from autopilot_studio import ipc
        from autopilot_studio.dispatcher import _dispatch
        from autopilot_studio.runtime import RunManager

        folder = Path(self.enterContext(TemporaryDirectory()))
        path = folder / "permission_probe.py"
        path.write_text(
            """from pathlib import Path
from time import sleep
from autopilot_studio.api import ProjectChannel, RunError

scope = ProjectChannel("shared")
assert scope.read("value") is None
try:
    scope.compare_exchange("value", None, "forbidden")
except RunError as error:
    assert error.code == "access_denied"
else:
    raise AssertionError("Read permission expanded to write")
Path(__file__).with_suffix(".ready").touch()
while True:
    try:
        scope.read("value")
    except RunError as error:
        assert error.code == "access_denied"
        break
    sleep(0.02)
""",
            encoding="utf-8",
        )
        project = ProjectId(uuid4())
        with RunManager() as manager:
            defaults = {
                "script": str(path),
                "project_id": str(project),
                "trust_mode": "user",
                "confirm_user": True,
                "grants": {"shared": ["read"]},
            }
            with self.assertRaises(RunError) as restricted:
                _dispatch(
                    manager,
                    ipc.Request(
                        uuid4(),
                        "start",
                        {**defaults, "trust_mode": "restricted", "confirm_user": False},
                    ),
                )
            self.assertEqual(restricted.exception.code, ErrorCode.UNSUPPORTED)
            self.assertFalse(path.with_suffix(".ready").exists())
            reply = _dispatch(manager, ipc.Request(uuid4(), "start", defaults))
            start = manager.wait_operation(reply.operation_id, timeout=5)
            self.assertIsNone(start.error)
            payload = {"instance_id": str(start.instance_id)}
            deadline = time.monotonic() + 6
            while not path.with_suffix(".ready").exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            before = _dispatch(manager, ipc.Request(uuid4(), "permissions", payload)).result
            self.assertEqual(before["mode"], "user")
            self.assertEqual(before["namespaces"], {"shared": ["read"]})
            revoked = _dispatch(manager, ipc.Request(uuid4(), "revoke-permissions", payload)).result
            self.assertEqual(revoked, {"revoked": True})
            while not manager.info(start.instance_id).cleanup_confirmed:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            self.assertEqual(manager.info(start.instance_id).exit_code, 0)
            self.assertEqual(manager.permission_status(start.instance_id)["state"], "revoked")
            with self.assertRaises(RunError):
                manager.restart(start.instance_id)

            path.with_suffix(".ready").unlink()
            reply = _dispatch(manager, ipc.Request(uuid4(), "start", {**defaults, "grant_ttl": 2}))
            temporary = manager.wait_operation(reply.operation_id, timeout=5)
            deadline = time.monotonic() + 6
            while not manager.info(temporary.instance_id).cleanup_confirmed:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            self.assertEqual(manager.info(temporary.instance_id).exit_code, 0)
            self.assertTrue(path.with_suffix(".ready").exists())
            self.assertEqual(manager.permission_status(temporary.instance_id)["state"], "expired")

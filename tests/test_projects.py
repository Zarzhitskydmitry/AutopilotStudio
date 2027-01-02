import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from autopilot_studio import cli, dispatcher, ipc
from autopilot_studio._project_environment import ProjectEnvironment
from autopilot_studio.contracts import ErrorCode, InstanceState, RunError
from autopilot_studio.projects import (
    AutosaveBuffer,
    LaunchProfile,
    Project,
    ProjectError,
    ProjectManifest,
)
from autopilot_studio.runtime import RunManager


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "Demo"

    def test_create_open_and_recover_without_overwriting_saved_source(self):
        project = Project.create(self.root, template="python")
        source = project.read("main.py")
        project.autosave("main.py", "print(42)\n", source.revision)
        reopened = Project.open(self.root)
        self.assertEqual(reopened.manifest.project_id, project.manifest.project_id)
        self.assertEqual(reopened.read("main.py"), source)
        self.assertFalse(reopened.draft("main.py").conflict)
        reopened.save("main.py", "print(43)\n")
        self.assertTrue(reopened.draft("main.py").conflict)
        with self.assertRaises(ProjectError):
            reopened.recover("main.py")
        self.assertEqual(reopened.read("main.py").text, "print(43)\n")

    def test_paths_reject_escapes_devices_and_runtime_material(self):
        project = Project.create(self.root)
        for path in ("../escape.py", "C:/escape.py", "NUL.py", "main.py:stream", ".venv/a", ".env"):
            with self.subTest(path=path), self.assertRaises(ProjectError):
                project.save(path, "secret")

    def test_autosave_debounces_and_draft_recovers_new_or_unchanged_files(self):
        project = Project.create(self.root, template="blank")
        source = project.read("main.py")
        buffer = AutosaveBuffer(project, "main.py", source.revision, delay=0.03)
        buffer.update("print(1)\n")
        buffer.update("print(2)\n")
        with patch.object(project, "autosave", side_effect=OSError):
            with self.assertRaises(ProjectError):
                buffer.flush()
        buffer.flush()
        self.assertEqual(project.recover("main.py").text, "print(2)\n")
        self.assertIsNone(project.draft("main.py"))
        next_file = AutosaveBuffer(project, "new.py", None, delay=0.01)
        next_file.update("print(3)\n")
        deadline = time.monotonic() + 2
        while project.draft("new.py") is None:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertEqual(project.recover("new.py").text, "print(3)\n")
        next_file.update("print(4)\n")
        next_file.discard()
        self.assertIsNone(project.draft("new.py"))

    def test_manifest_validation_paths_and_cli(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["project", "new", str(self.root), "--template", "blank"]), 0)
        project = Project.open(self.root)
        self.assertIn("main.py", project.files())
        self.assertEqual(json.loads(out.getvalue())["id"], str(project.manifest.project_id))
        (self.root / ".env").write_text("private", encoding="utf-8")
        self.assertNotIn(".env", project.files())
        with self.assertRaises(ProjectError):
            Project.create(self.root)
        with self.assertRaises(ProjectError):
            Project.create(self.root.with_name("Other"), template="unknown")
        with self.assertRaises(ProjectError):
            LaunchProfile(variables=(("API_KEY", "opaque"),))
        with self.assertRaises(ProjectError):
            LaunchProfile(variables=(("pythonpath", "."),))
        with self.assertRaises(ProjectError):
            LaunchProfile(variables=(("demo", "a"), ("DEMO", "b")))
        (self.root / "autopilot.json").write_text('{"schema": 1, "schema": 1}', encoding="utf-8")
        with self.assertRaises(ProjectError):
            Project.open(self.root)

    def test_lock_is_pinned_and_environment_mutation_is_exclusive(self):
        project = Project.create(self.root)
        project.write_manifest(replace(project.manifest, dependencies=("demo-local==1.0",)))
        environment = ProjectEnvironment(project)
        with self.assertRaises(ProjectError):
            environment._packages()
        with self.assertRaises(ProjectError):
            environment.lock(())
        with self.assertRaises(ProjectError):
            environment.install(self.root)
        wheel = self.root / "demo_local-1.0-py3-none-any.whl"
        wheel.write_bytes(b"fixture")
        environment.lock((wheel,))
        self.assertEqual(environment._packages()["demo-local"][0], "1.0")
        with self.assertRaises(ProjectError):
            environment.lock((wheel, wheel))
        with environment._mutation():
            with self.assertRaisesRegex(ProjectError, "in progress"):
                environment.create()
            with self.assertRaisesRegex(ProjectError, "in progress"):
                environment.check()
        self.assertFalse(environment._marker().exists())

    def test_project_data_rejects_malformed_profiles_and_file_content(self):
        project = Project.create(self.root)
        default = project.manifest.wire()
        profile = default["profiles"]["default"]
        for raw in (
            {**default, "schema": True},
            {**default, "name": 4},
            {**default, "name": " "},
            {**default, "dependencies": ["package"]},
            {**default, "dependencies": ["!?==1"]},
            {**default, "dependencies": ["abc==*"]},
            {**default, "profiles": {}},
            {**default, "profiles": {"default": {**profile, "entry": "text.txt"}}},
            {**default, "profiles": {"default": {**profile, "variables": 4}}},
            {**default, "profiles": {"default": {**profile, "args": 4}}},
            {**default, "profiles": {"default": {**profile, "args": ["x" * 1025]}}},
            {**default, "unknown": None},
        ):
            with self.subTest(raw=raw), self.assertRaises(ProjectError):
                ProjectManifest.parse(raw)
        for payload in (b"\xff", b" " * (2 * 1024 * 1024 + 1)):
            (self.root / "source.py").write_bytes(payload)
            with self.assertRaises(ProjectError):
                project.read("source.py")
        for name, content in ((".", ""), ("large.py", "x" * (2 * 1024 * 1024 + 1))):
            with self.assertRaises(ProjectError):
                project.save(name, content)
        (self.root / "autopilot.json").write_text("{", encoding="utf-8")
        with self.assertRaises(ProjectError):
            Project.open(self.root)
        with self.assertRaises(ProjectError):
            project.write_manifest(replace(project.manifest, project_id=uuid4()))
        with self.assertRaises(ProjectError):
            project.autosave("main.py", "draft", "bad revision")
        with self.assertRaises(ProjectError):
            AutosaveBuffer(project, "main.py", None, delay=0)

    def test_profiles_fail_closed_and_environment_values_stay_out_of_representations(self):
        project = Project.create(self.root)
        with self.assertRaises(ProjectError):
            project.run_spec("default")
        with self.assertRaises(ProjectError):
            project.run_spec("missing", trusted=True)
        with self.assertRaises(ProjectError):
            ProjectEnvironment(project).check()
        with self.assertRaises(ProjectError):
            LaunchProfile(
                secret_refs=(("DEMO_TOKEN", "FIXTURE_MISSING_TOKEN"),)
            ).process_environment()
        profile = LaunchProfile(environment="system", working_directory="missing")
        project.write_manifest(replace(project.manifest, profiles=(("default", profile),)))
        with self.assertRaises(ProjectError):
            project.run_spec("default", trusted=True)
        profile = replace(
            profile, working_directory=".", secret_refs=(("DEMO_TOKEN", "FIXTURE_TOKEN"),)
        )
        project.write_manifest(replace(project.manifest, profiles=(("default", profile),)))
        with patch.dict(os.environ, {"FIXTURE_TOKEN": "fixture-value"}):
            spec = project.run_spec("default", trusted=True)
        self.assertNotIn("fixture-value", repr(spec))
        project.write_manifest(replace(project.manifest, dependencies=("demo==1",)))
        with self.assertRaises(ProjectError):
            project.run_spec("default", trusted=True)

    def test_cli_routes_profiles_to_dispatcher_and_keeps_secret_values_local(self):
        project = Project.create(self.root)
        source = project.read("main.py")
        project.autosave("main.py", "print(18)\n", source.revision)
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            patch("autopilot_studio.project_cli.RuntimeClient") as runtime,
            patch("autopilot_studio.project_cli.ProjectEnvironment") as environment,
        ):
            client = runtime.return_value.__enter__.return_value
            client.call.return_value = uuid4()
            self.assertEqual(cli.main(["project", "run", str(self.root), "--trust"]), 0)
            client.call.assert_called_once_with(
                "start_project",
                {
                    "root": str(self.root),
                    "profile": "default",
                    "trusted": True,
                    "capture_output": False,
                },
            )
            self.assertEqual(
                cli.main(["project", "run", str(self.root), "--trust", "--run-timeout", "2.5"]), 0
            )
            self.assertEqual(client.call.call_args.args[1]["run_timeout"], 2.5)
            client.call.return_value = {}
            self.assertEqual(cli.main(["project", "run", str(self.root), "--trust"]), 1)
            environment.return_value.create.return_value = self.root / "test-python"
            environment.return_value.install.return_value = self.root / "test-python"
            for args in (["open"], ["files"], ["env"], ["lock"], ["install"], ["recover"]):
                command = [*args, str(self.root)]
                if args == ["install"]:
                    command.extend((str(self.root), "--confirm"))
                if args == ["recover"]:
                    command.append("main.py")
                self.assertEqual(cli.main(["project", *command]), 0)
            self.assertEqual(cli.main(["project", "new", str(self.root)]), 1)
        self.assertEqual(project.read("main.py").text, "print(18)\n")
        with RunManager() as manager, self.assertRaises(RunError) as failure:
            dispatcher._dispatch(
                manager,
                ipc.Request(
                    project.manifest.project_id,
                    "start_project",
                    {"root": str(self.root / "missing"), "profile": "default", "trusted": True},
                ),
            )
        self.assertEqual(failure.exception.code, ErrorCode.TARGET_UNAVAILABLE)

    @unittest.skipUnless(sys.platform == "win32", "requires Windows junctions")
    def test_junction_to_external_folder_is_not_read_or_written(self):
        project = Project.create(self.root)
        outside = self.root.with_name("Outside")
        outside.mkdir()
        (outside / "secret.txt").write_text("outside", encoding="utf-8")
        env = os.environ | {
            "FIXTURE_JUNCTION": str(self.root / "linked"),
            "FIXTURE_TARGET": str(outside),
        }
        command = "New-Item -ItemType Junction -Path $env:FIXTURE_JUNCTION -Target $env:FIXTURE_TARGET | Out-Null"
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", command], env=env, check=True, timeout=10
        )
        try:
            with self.assertRaises(ProjectError):
                project.read("linked/secret.txt")
            with self.assertRaises(ProjectError):
                project.save("linked/new.txt", "blocked")
            self.assertFalse((outside / "new.txt").exists())
            self.assertFalse(any(name.startswith("linked") for name in project.files()))
        finally:
            (self.root / "linked").rmdir()

    @unittest.skipUnless(sys.platform == "win32", "requires Windows process jobs")
    def test_windows_venvs_offline_dependency_and_dispatcher_profile(self):
        project = Project.create(self.root)
        peer = Project.create(self.root.with_name("Peer"))
        env, peer_env = ProjectEnvironment(project), ProjectEnvironment(peer)
        self.assertNotEqual(env.create(), peer_env.create())
        self.assertEqual(env.create(), env.executable)
        wheelhouse = self.root.parent / "wheels"
        wheelhouse.mkdir()
        self.assertEqual(peer_env.install(wheelhouse, confirm=True), peer_env.executable)
        cfg = peer.root / ".venv/pyvenv.cfg"
        original_cfg = cfg.read_text(encoding="utf-8")
        for field, value, message in (
            ("include-system-site-packages", "true", "isolated"),
            ("version", "0.1.0", "minor version"),
            ("home", str(wheelhouse), "Python installation"),
        ):
            cfg.write_text(
                "\n".join(
                    f"{field} = {value}" if line.startswith(f"{field} =") else line
                    for line in original_cfg.splitlines()
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ProjectError, message):
                peer_env.check()
        cfg.write_text(original_cfg, encoding="utf-8")
        peer_env.executable.write_bytes(b"fixture launcher")
        with self.assertRaisesRegex(ProjectError, "does not match"):
            peer_env.check()
        peer_env.executable.write_bytes(env.executable.read_bytes())
        with self.assertRaisesRegex(ProjectError, "local wheel directory"):
            peer_env.install(cfg, confirm=True)
        for name, message in (
            ("missing.whl", "regular local wheel"),
            ("invalid.whl", "wheel filename"),
        ):
            path = wheelhouse / name
            if name == "invalid.whl":
                path.touch()
            with self.assertRaisesRegex(ProjectError, message):
                peer_env.lock((path,))
        lock_path = peer.root / "autopilot.lock.json"
        for contents, message in (
            ('{"schema": 0, "wheels": []}', "Unsupported dependency lock"),
            (
                '{"schema": 1, "wheels": [{"name": "demo", "version": "1", "sha256": "bad"}]}',
                "Invalid locked package",
            ),
        ):
            lock_path.write_text(contents, encoding="utf-8")
            with self.assertRaisesRegex(ProjectError, message):
                peer_env.check()
        lock_path.unlink()
        wheel = wheelhouse / "demo_local-1.0-py3-none-any.whl"
        with ZipFile(wheel, "w") as archive:
            archive.writestr("demo_local.py", "VALUE = 42\n")
            archive.writestr(
                "demo_local-1.0.dist-info/METADATA",
                "Metadata-Version: 2.1\nName: demo-local\nVersion: 1.0\n",
            )
            archive.writestr(
                "demo_local-1.0.dist-info/WHEEL",
                "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            )
            archive.writestr("demo_local-1.0.dist-info/RECORD", "")
        profile = LaunchProfile(
            working_directory="data",
            args=("argument",),
            variables=(("DEMO_MODE", "local"),),
            secret_refs=(("DEMO_TOKEN", "FIXTURE_SECRET"),),
        )
        project.write_manifest(
            replace(
                project.manifest,
                dependencies=("demo-local==1.0",),
                profiles=(("default", profile),),
            )
        )
        env.lock((wheel,))
        with self.assertRaisesRegex(ProjectError, "Missing or incompatible"):
            env.check()
        original = wheel.read_bytes()
        wheel.write_bytes(original + b"changed")
        with self.assertRaises(ProjectError):
            env.install(wheelhouse, confirm=True)
        wheel.write_bytes(original)
        self.assertEqual(env.install(wheelhouse, confirm=True), env.executable)
        receipt = self.root / ".autopilot/installed.json"
        receipt.unlink()
        with self.assertRaisesRegex(ProjectError, "verify the current dependency lock"):
            env.check()
        self.assertEqual(env.install(wheelhouse, confirm=True), env.executable)
        for executable, found in ((env.executable, True), (peer_env.executable, False)):
            result = subprocess.run(
                [
                    executable,
                    "-I",
                    "-c",
                    "import importlib.util; print(importlib.util.find_spec('demo_local') is not None)",
                ],
                capture_output=True,
                check=True,
                timeout=10,
            )
            self.assertEqual(result.stdout.strip(), str(found).encode())
        project.save("data/resource.txt", "fixture")
        project.save(
            "main.py",
            """import os
import sys
from pathlib import Path
import demo_local
assert demo_local.VALUE == 42
assert Path("resource.txt").read_text() == "fixture"
assert sys.argv[1:] == ["argument"]
assert os.getenv("DEMO_MODE") == "local"
assert os.getenv("DEMO_TOKEN") == "private-fixture"
assert Path(sys.prefix).name == ".venv"
assert os.getenv("VIRTUAL_ENV")
Path("verified.txt").write_text("verified")
""",
        )
        with patch.dict(os.environ, {"FIXTURE_SECRET": "private-fixture"}), RunManager() as manager:
            with self.assertRaises(ProjectError):
                project.run_spec("default", trusted=True, capture_output=True)
            reply = dispatcher._dispatch(
                manager,
                ipc.Request(
                    project.manifest.project_id,
                    "start_project",
                    {
                        "root": str(self.root),
                        "profile": "default",
                        "trusted": True,
                    },
                ),
            )
            self.assertIsInstance(reply, ipc.Accepted)
            started = manager.wait_operation(reply.operation_id, timeout=8)
            self.assertIsNone(started.error)
            deadline = time.monotonic() + 8
            while manager.info(started.instance_id).status.state not in (
                InstanceState.STOPPED,
                InstanceState.FAILED,
            ):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            journal = [line.text for line in manager.journal(started.instance_id)]
            self.assertEqual(
                manager.info(started.instance_id).status.state, InstanceState.STOPPED, journal
            )
            self.assertEqual(project.read("data/verified.txt").text, "verified")
            self.assertNotIn("private-fixture", repr(journal))
        self.assertNotIn(
            "private-fixture", (self.root / "autopilot.json").read_text(encoding="utf-8")
        )

import contextlib
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import unittest
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile, ZipInfo

from autopilot_studio._plugin_cli import main
from autopilot_studio._plugin_sources import PluginSource
from autopilot_studio.contracts import ErrorCode, ProjectId, RunError
from autopilot_studio.plugin_manager import PluginManager, PluginScope


def fixture(
    folder: Path,
    identifier: str = "fixture.plugin",
    version: str = "1.0.0",
    *,
    body: str = "return payload",
    **fields: object,
) -> PluginSource:
    folder.mkdir(exist_ok=True)
    manifest = {
        "id": identifier,
        "version": version,
        "api": "1.0.0",
        "runtime": "python",
        "entry": "extension.py",
        "operations": [
            {"id": "describe", "kind": "function", "title": "Describe", "help": "Fixture"}
        ],
        **fields,
    }
    (folder / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (folder / "extension.py").write_text(
        f'PLUGIN_API_VERSION = "1.0.0"\ndef invoke(operation, payload):\n    {body}\n',
        encoding="utf-8",
    )
    return PluginSource("folder", str(folder))


def archive(folder: Path, package: Path) -> PluginSource:
    with ZipFile(package, "w") as stream:
        for file in ("plugin.json", "extension.py"):
            stream.write(folder / file, "package/" + file)
    return PluginSource("archive", str(package))


def commit_git(path: Path) -> PluginSource:
    env = os.environ | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    for args in (
        ("init", "--quiet", "--template="),
        ("add", "--", "plugin.json", "extension.py"),
        (
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--quiet",
            "--no-gpg-sign",
            "-m",
            "Test package",
        ),
    ):
        subprocess.run(["git", *args], cwd=path, env=env, check=True, capture_output=True)
    return PluginSource("git", str(path))


class PluginManagerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = self.root / "plugins.db"
        self.manager = PluginManager(self.store)

    def test_folder_archive_persistence_update_and_remove(self):
        folder = self.root / "plugin"
        package = self.manager.inspect(fixture(folder))
        item = self.manager.install(package)
        self.assertFalse(item.enabled)
        self.assertEqual(self.manager.installed()[item.manifest.id], item)
        with self.assertRaisesRegex(RunError, "disabled"):
            self.manager.invoke(item.manifest.id, "describe", {})
        with self.assertRaisesRegex(RunError, "snapshot"):
            self.manager.set_enabled(item.manifest.id, True, digest="wrong")
        with self.assertRaisesRegex(RunError, "already installed"):
            self.manager.install(package)
        self.manager.set_enabled(item.manifest.id, True, digest=item.digest)
        reopened = PluginManager(self.store)
        old = reopened.installed()[item.manifest.id]
        self.assertTrue(old.enabled)
        with self.assertRaisesRegex(RunError, "newer"):
            reopened.install(package, update=old)
        fixture(folder, version="1.1.0")
        update = reopened.inspect(archive(folder, self.root / "plugin.zip"))
        with self.assertRaisesRegex(RunError, "selected"):
            reopened.install(update, update=item)
        new = reopened.install(update, update=old)
        self.assertEqual(new.manifest.version, "1.1.0")
        self.assertNotEqual(new.digest, old.digest)
        self.assertFalse(new.enabled)
        with self.assertRaisesRegex(RunError, "changed"):
            reopened.remove(old)
        reopened.remove(new)
        self.assertEqual(reopened.installed(), {})
        self.assertTrue((folder / "extension.py").is_file())

    def test_permissions_api_native_and_dependency_validation(self):
        folder = self.root / "plugin"
        for fields, code in (
            ({"permissions": ["network"]}, ErrorCode.ACCESS_DENIED),
            ({"api": "2.0.0"}, ErrorCode.UNSUPPORTED),
            ({"runtime": "rust", "entry": "example.dll", "abi": 2}, ErrorCode.UNSUPPORTED),
        ):
            with self.subTest(fields=fields), self.assertRaises(RunError) as error:
                self.manager.inspect(fixture(folder, **fields))
            self.assertIs(error.exception.code, code)
        dependency = [{"id": "fixture.base", "version": "1.0.0"}]
        package = self.manager.inspect(fixture(folder, dependencies=dependency))
        with self.assertRaisesRegex(RunError, "Install dependency"):
            self.manager.install(package)
        base = self.manager.install(
            self.manager.inspect(fixture(self.root / "base", identifier="fixture.base"))
        )
        plugin = self.manager.install(package)
        with self.assertRaisesRegex(RunError, "Enable dependency"):
            self.manager.set_enabled(plugin.manifest.id, True, digest=plugin.digest)
        self.manager.set_enabled(base.manifest.id, True, digest=base.digest)
        self.manager.set_enabled(plugin.manifest.id, True, digest=plugin.digest)
        base = self.manager.installed()[base.manifest.id]
        with self.assertRaisesRegex(RunError, "dependent"):
            self.manager.remove(base)
        self.manager.set_enabled(base.manifest.id, False)
        with self.assertRaisesRegex(RunError, "Enable dependency"):
            self.manager.invoke(plugin.manifest.id, "describe", {})
        updated = self.manager.inspect(
            fixture(
                self.root / "base",
                identifier="fixture.base",
                version="2.0.0",
                dependencies=[{"id": plugin.manifest.id, "version": "1.0.0"}],
            )
        )
        with self.assertRaisesRegex(RunError, "cycle"):
            self.manager.install(updated, update=self.manager.installed()[base.manifest.id])

    def test_archive_rejects_bad_names_links_missing_entries_and_limits(self):
        folder = self.root / "plugin"
        fixture(folder)
        path = self.root / "bad.zip"
        for names in (["../escape"], ["CON.txt"], ["ABC.txt", "abc.txt"], ["C:/out"], ["a~b"]):
            with self.subTest(names=names):
                with ZipFile(path, "w") as stream:
                    stream.write(folder / "plugin.json", "plugin.json")
                    stream.write(folder / "extension.py", "extension.py")
                    for name in names:
                        stream.writestr(name, b"fixture")
                if names == ["a~b"]:
                    # The Windows ZIP writer normalizes backslashes in filenames.
                    path.write_bytes(path.read_bytes().replace(b"a~b", b"a\\b"))
                with self.assertRaises(RunError):
                    self.manager.inspect(PluginSource("archive", str(path)))
        link = ZipInfo("extension.py")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        with ZipFile(path, "w") as stream:
            stream.write(folder / "plugin.json", "plugin.json")
            stream.writestr(link, b"fixture")
        with self.assertRaisesRegex(RunError, "Unsupported"):
            self.manager.inspect(PluginSource("archive", str(path)))
        with ZipFile(path, "w") as stream:
            stream.write(folder / "plugin.json", "plugin.json")
        with self.assertRaisesRegex(RunError, "Cannot read"):
            self.manager.inspect(PluginSource("archive", str(path)))
        with patch("autopilot_studio._plugin_sources.MAX_FILE", 1):
            with self.assertRaisesRegex(RunError, "size"):
                self.manager.inspect(PluginSource("archive", str(path)))

    def test_git_consent_and_committed_bytes(self):
        with self.assertRaisesRegex(RunError, "consent"):
            self.manager.inspect(PluginSource("git", "https://example.invalid/plugin"))
        with self.assertRaisesRegex(RunError, "credentials"):
            self.manager.inspect(PluginSource("git", "https://user@example.invalid/path"))
        with self.assertRaisesRegex(RunError, "absolute local"):
            self.manager.inspect(PluginSource("git", "ssh://example.invalid/plugin"))
        if shutil.which("git") is None:
            self.skipTest("Git unavailable")
        path = self.root / "git"
        fixture(path)
        source = commit_git(path)
        fixture(path, version="1.1.0")
        self.assertEqual(self.manager.inspect(source).manifest.version, "1.0.0")
        commit_git(path)
        self.assertEqual(self.manager.inspect(source).manifest.version, "1.1.0")

    def test_source_diagnostics_and_limits(self):
        folder = self.root / "plugin"
        fixture(folder)
        path = self.root / "plugin.zip"
        for source, message in (
            (PluginSource("folder", str(folder / "missing")), "Cannot read"),
            (PluginSource("folder", r"\\server\share"), "local filesystem"),
            (PluginSource("archive", str(folder)), "bounded ZIP"),
            (PluginSource("other", str(folder)), "Select a plugin folder"),
        ):
            with self.subTest(source=source), self.assertRaisesRegex(RunError, message):
                self.manager.inspect(source)
        source = archive(folder, path)
        with patch("autopilot_studio._plugin_sources.MAX_ENTRIES", 1):
            with self.assertRaisesRegex(RunError, "Too many"):
                self.manager.inspect(source)
        with ZipFile(path, "w") as stream:
            stream.writestr("package/", b"")
            stream.writestr("package/README.txt", "fixture")
        with self.assertRaisesRegex(RunError, "one plugin.json"):
            self.manager.inspect(source)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with ZipFile(path, "w") as stream:
                stream.writestr("fixture.txt", b"alpha")
                stream.writestr("fixture.txt", b"beta")
        with self.assertRaisesRegex(RunError, "Duplicate"):
            self.manager.inspect(source)
        (folder / "plugin.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(RunError, "Malformed"):
            self.manager.inspect(PluginSource("folder", str(folder)))
        (folder / "plugin.json").write_bytes(b"x" * 65537)
        with self.assertRaisesRegex(RunError, "bounded"):
            self.manager.inspect(PluginSource("folder", str(folder)))

    def test_git_rejects_unavailable_binary_non_repository_and_large_blob(self):
        folder = self.root / "plugin"
        fixture(folder)
        source = PluginSource("git", str(folder))
        with patch("autopilot_studio._plugin_sources.shutil.which", return_value=None):
            with self.assertRaisesRegex(RunError, "Git executable"):
                self.manager.inspect(source)
        if shutil.which("git") is None:
            self.skipTest("Git unavailable")
        with self.assertRaisesRegex(RunError, "Cannot read"):
            self.manager.inspect(source)
        commit_git(folder)
        with patch("autopilot_studio._plugin_sources.artifact_limit", return_value=1):
            with self.assertRaisesRegex(RunError, "exceeds"):
                self.manager.inspect(source)

    def test_cli_inspect_approve_list_disable_remove(self):
        folder = self.root / "plugin"
        fixture(folder)

        def cli(*args):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["--store", str(self.store), *args]), 0)
            return json.loads(output.getvalue())

        source_args = ("--source", "folder", str(folder))
        preview = cli("install", *source_args)
        self.assertEqual(cli("list"), [])
        item = cli("install", *source_args, "--approve", preview["sha256"])
        cli("enable", item["id"], "--approve", item["sha256"])
        self.assertTrue(cli("list")[0]["enabled"])
        cli("disable", item["id"])
        fixture(folder, version="1.1.0")
        update = cli("update", item["id"])
        cli("update", item["id"], "--approve", update["sha256"])
        self.assertEqual(cli("list")[0]["version"], "1.1.0")
        cli("remove", item["id"])
        self.assertEqual(cli("list"), [])

    def test_relative_source_survives_change_of_working_directory(self):
        fixture(self.root / "plugin")
        previous = Path.cwd()
        try:
            os.chdir(self.root)
            package = self.manager.inspect(PluginSource("folder", "plugin"))
            installed = self.manager.install(package)
        finally:
            os.chdir(previous)
        self.assertEqual(self.manager.inspect(installed.source).digest, installed.digest)

    def test_tampered_snapshot_is_rejected_before_execution(self):
        item = self.manager.install(self.manager.inspect(fixture(self.root / "plugin")))
        self.manager.set_enabled(item.manifest.id, True, digest=item.digest)
        with contextlib.closing(sqlite3.connect(self.store)) as db, db:
            db.execute(
                "UPDATE plugins SET payload = ? WHERE id = ?", (b"tampered", item.manifest.id)
            )
        with self.assertRaisesRegex(RunError, "snapshot changed"):
            self.manager.invoke(item.manifest.id, "describe", {})

    def test_changed_state_discards_reply_from_another_manager(self):
        item = self.manager.install(self.manager.inspect(fixture(self.root / "plugin")))
        identifier = item.manifest.id
        self.manager.set_enabled(identifier, True, digest=item.digest)
        entered, release = Event(), Event()

        def worker(*args, **kwargs):
            entered.set()
            release.wait(5)
            return {}

        with patch("autopilot_studio.plugin_manager.PluginRegistry.invoke", side_effect=worker):
            with ThreadPoolExecutor() as pool:
                result = pool.submit(self.manager.invoke, identifier, "describe", {})
                self.assertTrue(entered.wait(5))
                try:
                    with self.assertRaisesRegex(RunError, "already running"):
                        self.manager.invoke(identifier, "describe", {})
                    second = PluginManager(self.store)
                    second.set_enabled(identifier, False)
                    second.set_enabled(identifier, True, digest=item.digest)
                finally:
                    release.set()
                with self.assertRaisesRegex(RunError, "changed"):
                    result.result(5)

    def test_scoped_host_permission_checks_before_data_and_effect(self):
        now = [100.0]
        self.manager = PluginManager(self.store, clock=lambda: now[0])
        folder = self.root / "plugin"
        item = self.manager.install(self.manager.inspect(fixture(folder)))
        identifier = item.manifest.id
        self.manager.set_enabled(identifier, True, digest=item.digest)
        scope = PluginScope(identifier, ProjectId(uuid4()), "describe", "test-frame")
        effects = []
        reads = []

        def read():
            reads.append(True)
            return {"fixture": True}

        with self.assertRaisesRegex(RunError, "Approve"):
            self.manager.grant(scope, seconds=10, confirmed=False, digest=item.digest)
        grant = self.manager.grant(scope, seconds=10, confirmed=True, digest=item.digest)
        for target, denied in (
            (scope, None),
            (replace(scope, resource="other-frame"), grant),
            (replace(scope, project=ProjectId(uuid4())), grant),
            (replace(scope, operation="another"), grant),
        ):
            with self.assertRaises(RunError):
                self.manager.invoke_host(target, denied, read, effects.append)
        self.assertEqual(reads, [])
        self.assertEqual(effects, [])

        def expire_during_call(*args, **kwargs):
            now[0] += 10
            return {}

        with patch("autopilot_studio.plugin_manager.PluginRegistry.invoke", expire_during_call):
            with self.assertRaises(RunError):
                self.manager.invoke_host(scope, grant, read, effects.append)
        self.assertEqual(reads, [True])
        self.assertEqual(effects, [])
        self.assertEqual(grant.lease.status()["state"], "expired")
        fresh = self.manager.grant(scope, seconds=10, confirmed=True, digest=item.digest)
        with patch(
            "autopilot_studio.plugin_manager.PluginRegistry.invoke", return_value={"ok": True}
        ):
            self.assertEqual(
                self.manager.invoke_host(scope, fresh, read, effects.append), {"ok": True}
            )
        self.assertTrue(fresh.revoke())
        with self.assertRaises(RunError):
            self.manager.invoke_host(scope, fresh, read, effects.append)
        current = self.manager.installed()[identifier]
        previous = self.manager.grant(scope, seconds=10, confirmed=True, digest=current.digest)
        next_item = self.manager.install(
            self.manager.inspect(fixture(folder, version="1.1.0")), update=current
        )
        self.manager.set_enabled(identifier, True, digest=next_item.digest)
        with self.assertRaises(RunError):
            self.manager.invoke_host(scope, previous, read, effects.append)
        self.assertEqual(reads, [True, True])
        self.assertEqual(effects, [{"ok": True}])

    @unittest.skipUnless(
        sys.platform == "win32" and os.getenv("PLUG02_LIVE") == "1", "requires LPAC"
    )
    def test_installed_plugin_lifecycle_and_failure_in_real_lpac(self):
        folder = self.root / "plugin"
        payload = {"x": 1}
        item = self.manager.install(self.manager.inspect(fixture(folder)))
        identifier = item.manifest.id
        self.manager.set_enabled(identifier, True, digest=item.digest)
        self.assertEqual(self.manager.invoke(identifier, "describe", payload), payload)
        effects = []
        scope = PluginScope(identifier, ProjectId(uuid4()), "describe", "synthetic-frame")
        grant = self.manager.grant(scope, confirmed=True, seconds=30, digest=item.digest)
        self.assertEqual(
            self.manager.invoke_host(scope, grant, lambda: payload, effects.append), payload
        )
        self.assertEqual(effects, [payload])
        self.assertTrue(grant.revoke())
        with self.assertRaises(RunError):
            self.manager.invoke_host(scope, grant, lambda: payload, effects.append)
        previous = self.manager.installed()[identifier]
        fixture(folder, version="1.1.0", body='return {"updated": True}')
        updated = self.manager.install(
            self.manager.inspect(archive(folder, self.root / "updated.zip")), update=previous
        )
        with self.assertRaisesRegex(RunError, "disabled"):
            self.manager.invoke(identifier, "describe", {})
        self.manager.set_enabled(identifier, True, digest=updated.digest)
        crash = self.manager.install(
            self.manager.inspect(
                fixture(
                    self.root / "failure",
                    identifier="fixture.failure",
                    body="raise RuntimeError('fixture')",
                )
            )
        )
        self.manager.set_enabled(crash.manifest.id, True, digest=crash.digest)
        with self.assertRaises(RunError):
            self.manager.invoke(crash.manifest.id, "describe", {})
        self.assertEqual(self.manager.invoke(identifier, "describe", {}), {"updated": True})
        fixture(folder, version="1.2.0", body='return {"git": True}')
        git = self.manager.inspect(commit_git(folder))
        installed = self.manager.install(git, update=self.manager.installed()[identifier])
        self.manager.set_enabled(identifier, True, digest=installed.digest)
        self.assertEqual(self.manager.invoke(identifier, "describe", {}), {"git": True})
        self.manager.set_enabled(identifier, False)
        self.manager.remove(self.manager.installed()[identifier])
        with self.assertRaisesRegex(RunError, "not installed"):
            self.manager.invoke(identifier, "describe", {})

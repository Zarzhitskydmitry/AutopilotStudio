import contextlib
import hashlib
import io
import json
import shutil
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

from autopilot_studio import cli
from autopilot_studio._project_archive import export_archive, import_archive
from autopilot_studio._project_environment import ProjectEnvironment
from autopilot_studio._project_git import ProjectGit
from autopilot_studio.project_cli import open_ide
from autopilot_studio.projects import Project, ProjectError


class ProjectPortabilityTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = Project.create(self.folder / "Исходный проект")

    def git_fixture(self, repo, *command, expected=0):
        result = subprocess.run(
            [str(repo.git), *command],
            cwd=self.folder,
            env=repo.env,
            check=False,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, expected, result.stderr.decode("utf-8", "replace"))
        return result.stdout.decode("utf-8").strip()

    def test_roundtrip_preserves_project_and_excludes_local_material(self):
        self.project.save("data/Пример.txt", "данные")
        (self.project.root / "empty").mkdir()
        ProjectEnvironment(self.project).lock(())
        for name in (".env", "credentials.json", ".git/config", ".autopilot/draft"):
            path = self.project.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("fixture private material", encoding="utf-8")
        archive = self.folder / "bundle.zip"
        export_archive(self.project, archive)
        with ZipFile(archive) as reader:
            self.assertEqual(
                set(reader.namelist()),
                {
                    ".gitignore",
                    "autopilot.json",
                    "autopilot.lock.json",
                    "main.py",
                    "data/Пример.txt",
                    "archive-index.json",
                },
            )
        imported = import_archive(archive, self.folder / "Imported")
        self.assertEqual(imported.manifest, self.project.manifest)
        self.assertEqual(imported.read("data/Пример.txt").text, "данные")
        self.assertTrue((imported.root / "empty").is_dir())
        self.assertTrue((imported.root / "autopilot.lock.json").is_file())
        with self.assertRaises(ProjectError):
            export_archive(self.project, archive)
        with self.assertRaises(ProjectError):
            export_archive(self.project, self.project.root / "nested.zip")
        with self.assertRaises((ProjectError, FileExistsError)):
            import_archive(archive, imported.root)
        self.assertEqual(imported.read("data/Пример.txt").text, "данные")

    def test_import_rejects_bad_names_links_and_changed_content(self):
        good = self.folder / "bundle.zip"
        export_archive(self.project, good)
        with ZipFile(good) as reader:
            contents = {name: reader.read(name) for name in reader.namelist()}
        bad = self.folder / "bad.zip"
        destination = self.folder / "imported"
        for name in (
            "../escape.txt",
            "C:/escape.txt",
            "data\\escape.txt",
            "MAIN.PY",
            "main.py/child",
            "x/.git/config",
        ):
            with self.subTest(name=name), ZipFile(bad, "w") as writer:
                index = json.loads(contents["archive-index.json"])
                index["files"][name] = hashlib.sha256(b"fixture").hexdigest()
                for existing, content in contents.items():
                    writer.writestr(
                        existing, json.dumps(index) if existing == "archive-index.json" else content
                    )
                writer.writestr(name, "fixture")
            with self.assertRaises(ProjectError):
                import_archive(bad, destination)
            self.assertFalse(destination.exists())
        with ZipFile(bad, "w") as writer:
            for name, content in contents.items():
                writer.writestr(name, b"tampered" if name == "main.py" else content)
        with self.assertRaises(ProjectError):
            import_archive(bad, destination)
        self.assertFalse(destination.exists())
        self.assertFalse((self.folder / "escape.txt").exists())
        for replacement in (b"{}", b"broken json"):
            with ZipFile(bad, "w") as writer:
                for name, content in contents.items():
                    writer.writestr(name, replacement if name == "archive-index.json" else content)
            with self.assertRaises(ProjectError):
                import_archive(bad, destination)
        with ZipFile(bad, "w") as writer:
            for name, content in contents.items():
                entry = ZipInfo(name)
                if name == "main.py":
                    entry.create_system = 3
                    entry.external_attr = (stat.S_IFLNK | 0o777) << 16
                writer.writestr(entry, content)
        with self.assertRaises(ProjectError):
            import_archive(bad, destination)
        with self.assertRaises(ProjectError):
            import_archive(self.folder / "absent.zip", destination)
        with ZipFile(bad, "w") as writer:
            writer.writestr("main.py", "fixture")
        with self.assertRaisesRegex(ProjectError, "exactly one"):
            import_archive(bad, destination)
        self.assertFalse(destination.exists())

    def test_import_never_replaces_destination_created_during_validation(self):
        source = self.folder / "bundle.zip"
        export_archive(self.project, source)
        destination = self.folder / "imported"
        open_project = Project.open

        def claim_destination(path):
            destination.mkdir()
            (destination / "owned.txt").write_text("existing", encoding="utf-8")
            return open_project(path)

        with patch.object(Project, "open", side_effect=claim_destination):
            with self.assertRaisesRegex(ProjectError, "new project directory"):
                import_archive(source, destination)
        self.assertEqual(list(destination.iterdir()), [destination / "owned.txt"])
        (self.project.root / "autopilot.json").unlink()
        with self.assertRaisesRegex(ProjectError, "manifest"):
            export_archive(self.project, self.folder / "empty.zip")

    def test_archive_rejects_likely_credentials_and_file_size_limits(self):
        source = self.project.root / "data.txt"
        archive = self.folder / "bundle.zip"
        source.write_text("ghp_" + "Z" * 36, encoding="utf-8")
        with self.assertRaisesRegex(ProjectError, "credential"):
            export_archive(self.project, archive)
        self.assertFalse(archive.exists())
        source.write_text("x" * 4000, encoding="utf-8")
        with patch("autopilot_studio._project_archive.MAX_FILE", 3000):
            with self.assertRaisesRegex(ProjectError, "size limits"):
                export_archive(self.project, archive)
        export_archive(self.project, archive)
        with patch("autopilot_studio._project_archive.MAX_FILE", 3000):
            with self.assertRaisesRegex(ProjectError, "size"):
                import_archive(archive, self.folder / "bounded")
        with patch("autopilot_studio._project_archive.MAX_TOTAL", 100):
            with self.assertRaisesRegex(ProjectError, "size"):
                import_archive(archive, self.folder / "bounded")
        with patch("autopilot_studio._project_archive.MAX_ENTRIES", 1):
            with self.assertRaisesRegex(ProjectError, "entries"):
                import_archive(archive, self.folder / "bounded")

    def test_ide_is_launched_for_profile_without_dispatcher_secrets(self):
        with patch("autopilot_studio.project_cli.subprocess.Popen") as popen:
            popen.return_value.pid = 42
            self.assertEqual(
                open_ide(self.project, Path(sys.executable), "default", confirm=True), 42
            )
            args, kwargs = popen.call_args
            self.assertEqual(
                args[0][1:], [str(self.project.root), str(self.project.root / "main.py")]
            )
            self.assertEqual(kwargs["cwd"], self.project.root)
        with self.assertRaises(ProjectError):
            open_ide(self.project, Path(sys.executable), "default")
        with self.assertRaises(ProjectError):
            open_ide(self.project, Path(sys.executable), "missing", confirm=True)
        with self.assertRaises(ProjectError):
            open_ide(self.project, Path("editor.exe"), confirm=True)
        self.project.path("main.py").unlink()
        with self.assertRaises(ProjectError):
            open_ide(self.project, Path(sys.executable), confirm=True)

    def test_cli_wires_archive_ide_and_git_commands(self):
        archive = self.folder / "cli.zip"
        target = self.folder / "cli imported"
        with (
            contextlib.redirect_stdout(io.StringIO()),
            patch("autopilot_studio.project_cli.open_ide", return_value=42) as ide,
            patch("autopilot_studio.project_cli.ProjectGit") as git,
        ):
            root = str(self.project.root)
            self.assertEqual(cli.main(["project", "export", root, str(archive)]), 0)
            self.assertEqual(cli.main(["project", "import", str(target), str(archive)]), 0)
            self.assertEqual(
                cli.main(["project", "ide", root, "--executable", sys.executable, "--confirm"]), 0
            )
            self.assertTrue(ide.call_args.kwargs["confirm"])
            for command in (
                ["init"],
                ["status"],
                ["diff"],
                ["history"],
                [
                    "commit",
                    "--message",
                    "Fixture",
                    "--author",
                    "Fixture",
                    "--email",
                    "a@b.test",
                    "main.py",
                ],
                ["preview", "push", str(self.folder), "main"],
                ["sync", "push", str(self.folder), "main", "--confirm", "reviewed"],
            ):
                getattr(git.return_value, command[0]).return_value = None
                self.assertEqual(cli.main(["project", "git", root, *command]), 0)

    @unittest.skipUnless(shutil.which("git"), "requires Git")
    def test_git_status_diff_commit_and_explicit_sync_with_isolated_remote(self):
        repo = ProjectGit(self.project)
        with self.assertRaises(ProjectError):
            repo.status()
        repo.init()
        self.assertEqual(repo.history(), [])
        with self.assertRaises(ProjectError):
            repo.init()
        with self.assertRaises(ProjectError):
            repo.commit("", (), "Fixture", "fixture@example.test")
        bare = self.folder / "bare.git"
        self.git_fixture(repo, "init", "--bare", "--template=", str(bare))
        self.assertIn("main.py", repo.status())
        repo.commit(
            "Initial fixture",
            (".gitignore", "autopilot.json", "main.py"),
            "Fixture",
            "fixture@example.test",
        )
        self.project.save("main.py", "print(2)\n")
        self.assertIn("print(2)", repo.diff())
        first = repo.preview("push", str(bare), "main")
        self.assertIn("Initial fixture", json.dumps(first))
        with self.assertRaises(ProjectError):
            repo.sync("push", str(bare), "main", "unapproved")
        repo.sync("push", str(bare), "main", first["approval"])
        self.assertIn("Initial fixture", json.dumps(repo.history()))
        self.project.save("main.py", "print(3)\n")
        repo.commit("Second fixture", ("main.py",), "Fixture", "fixture@example.test")
        with self.assertRaises(ProjectError):
            repo.sync("push", str(bare), "main", first["approval"])
        second = repo.preview("push", str(bare), "main")
        repo.sync("push", str(bare), "main", second["approval"])
        self.assertNotEqual(first["approval"], second["approval"])
        same = repo.preview("push", str(bare), "main")
        self.assertEqual(same["commits"], [])
        repo.sync("push", str(bare), "main", same["approval"])
        with self.assertRaisesRegex(ProjectError, "sync action and branch"):
            repo.preview("unknown", str(bare), "main")
        with self.assertRaisesRegex(ProjectError, "clean"):
            repo.preview("pull", str(bare), "missing")
        with self.assertRaisesRegex(ProjectError, "outside"):
            repo.preview("push", str(self.project.root), "main")
        peer = self.folder / "peer"
        self.git_fixture(repo, "clone", "--template=", "--branch", "main", str(bare), str(peer))
        copy = Project.open(peer)
        other = ProjectGit(copy)
        copy.save("main.py", "print(4)\n")
        other.commit("Incoming fixture", ("main.py",), "Fixture", "fixture@example.test")
        outgoing = other.preview("push", str(bare), "main")
        other.sync("push", str(bare), "main", outgoing["approval"])
        incoming = repo.preview("pull", str(bare), "main")
        self.assertIn("Incoming fixture", json.dumps(incoming))
        with self.assertRaises(ProjectError):
            repo.sync("pull", str(bare), "main", "unapproved")
        self.assertEqual(self.project.read("main.py").text, "print(3)\n")
        with patch.object(repo, "status", side_effect=["", " M main.py"]):
            with self.assertRaisesRegex(ProjectError, "changed after Git preview"):
                repo.sync("pull", str(bare), "main", incoming["approval"])
        repo.sync("pull", str(bare), "main", incoming["approval"])
        self.assertEqual(self.project.read("main.py").text, "print(4)\n")
        copy.save("local-settings.txt", "incoming")
        other.commit(
            "Incoming settings", ("local-settings.txt",), "Fixture", "fixture@example.test"
        )
        settings = other.preview("push", str(bare), "incoming-data")
        other.sync("push", str(bare), "incoming-data", settings["approval"])
        self.project.save("local-settings.txt", "local")
        exclude = self.project.root / ".git/info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("local-settings.txt\n", encoding="utf-8")
        settings = repo.preview("pull", str(bare), "incoming-data")
        with self.assertRaises(ProjectError):
            repo.sync("pull", str(bare), "incoming-data", settings["approval"])
        self.assertEqual(self.project.read("local-settings.txt").text, "local")
        copy.save("main.py", "ghp_" + "Z" * 36)
        git = ("-C", str(peer))
        self.git_fixture(repo, *git, "add", "main.py")
        self.git_fixture(
            repo,
            *git,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            "commit",
            "-m",
            "Untrusted fixture",
        )
        remote_id = self.git_fixture(repo, *git, "rev-parse", "HEAD")
        self.git_fixture(repo, *git, "push", str(bare), "HEAD:refs/heads/quarantine")
        with self.assertRaisesRegex(ProjectError, "credential"):
            repo.preview("pull", str(bare), "quarantine")
        self.git_fixture(
            repo, "-C", str(self.project.root), "cat-file", "-e", remote_id, expected=1
        )
        self.assertEqual(self.project.read("main.py").text, "print(4)\n")

    @unittest.skipUnless(shutil.which("git"), "requires Git")
    def test_git_guards_credentials_config_and_selected_commit_files(self):
        repo = ProjectGit(self.project)
        repo.init()
        self.project.save("staged.txt", "other change")
        self.project.save("delete.txt", "delete fixture")
        self.git_fixture(repo, "-C", str(self.project.root), "add", "staged.txt")
        initial = repo.commit(
            "Initial",
            ("autopilot.json", "main.py", "delete.txt"),
            "Fixture",
            "fixture@example.test",
        )
        self.assertIn("A  staged.txt", repo.status())
        self.assertNotIn(
            "staged.txt", repo._git("show", "--format=", "--name-only", initial).decode()
        )
        self.project.path("delete.txt").unlink()
        repo.commit("Remove fixture", ("delete.txt",), "Fixture", "fixture@example.test")
        self.project.path("data").mkdir()
        with self.assertRaisesRegex(ProjectError, "regular project file"):
            repo.commit("Reject", ("data",), "Fixture", "fixture@example.test")
        self.project.save("main.py", "ghp_" + "Z" * 36)
        with self.assertRaisesRegex(ProjectError, "credential"):
            repo.diff()
        with self.assertRaisesRegex(ProjectError, "credential"):
            repo.commit("Reject", ("main.py",), "Fixture", "fixture@example.test")
        with self.assertRaises(ProjectError):
            repo.commit("Reject", (".env",), "Fixture", "fixture@example.test")
        with self.assertRaises(ProjectError):
            repo.preview("push", "https://person:secret@example.test/project", "main")
        with self.assertRaises(ProjectError):
            repo.preview("push", "ext::command", "main")
        for url in ("https://example.test/fixture.git", "https://host.test/repo"):
            self.assertEqual(repo._target(url), url)
        alternate = self.project.root / ".git/objects/info/alternates"
        alternate.write_text("external fixture", encoding="utf-8")
        with self.assertRaisesRegex(ProjectError, "object storage"):
            repo.status()
        alternate.unlink()
        with (self.project.root / ".git/config").open("a", encoding="utf-8") as file:
            file.write("\n[include]\n path = forbidden\n")
        with self.assertRaisesRegex(ProjectError, "configuration"):
            repo.status()

    def test_git_missing_executable_and_timeout_fail_without_raw_output(self):
        with patch("autopilot_studio._project_git.shutil.which", return_value=None):
            with self.assertRaisesRegex(ProjectError, "executable"):
                ProjectGit(self.project)
        with patch("autopilot_studio._project_git.shutil.which", return_value=sys.executable):
            repo = ProjectGit(self.project)
        with patch("autopilot_studio._project_git.subprocess.run", side_effect=OSError):
            with self.assertRaisesRegex(ProjectError, "could not complete"):
                repo.init()
        with patch(
            "autopilot_studio._project_git.shutil.which",
            return_value=str(self.project.path("main.py")),
        ):
            with self.assertRaisesRegex(ProjectError, "outside the project"):
                ProjectGit(self.project)
        with patch.object(repo, "_git", return_value=b"120000 blob object\tlink\0"):
            with self.assertRaisesRegex(ProjectError, "regular project files"):
                repo._verify_trees(["revision"], ())
        with patch.object(repo, "_git", side_effect=[b"100644 blob object\tfile\0", b"99999999"]):
            with self.assertRaisesRegex(ProjectError, "size limit"):
                repo._verify_trees(["revision"], ())


if __name__ == "__main__":
    unittest.main()

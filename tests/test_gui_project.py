import os
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from uuid import uuid4

try:
    from PySide6.QtCore import QSettings, Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QMessageBox
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    raise unittest.SkipTest("GUI checks require the optional gui dependencies") from error

from autopilot_studio._gui_runtime import _command, _object, _Poll, _poll, _rows
from autopilot_studio.contracts import ErrorCode, RunError
from autopilot_studio.dispatcher import RuntimeClient
from autopilot_studio.gui import Workspace
from autopilot_studio.projects import LaunchProfile, Project


class ProjectWorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.window = Workspace(
            QSettings(str(self.root / "layout.ini"), QSettings.Format.IniFormat),
            namespace=f"gui-test-{uuid4().hex[:12]}",
        )
        self.window.show()
        self.addCleanup(self.close_test_window)
        self.app.processEvents()

    def close_test_window(self):
        with patch(
            "autopilot_studio.gui.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Discard,
        ):
            self.window.close()
        self.window.runtime.pool.waitForDone(6000)

    def stop_test_runs(self, namespace):
        try:
            with RuntimeClient(namespace=namespace, emergency=True, autostart=False) as client:
                operation = client.call("emergency-stop")
        except FileNotFoundError:
            return
        with RuntimeClient(namespace=namespace, autostart=False) as client:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if client.call("get_operation", {"operation_id": str(operation)}).get("done"):
                    return
                time.sleep(0.05)
        self.fail("Test dispatcher did not confirm shutdown")

    def wait(self, condition, milliseconds=5000):
        deadline = time.monotonic() + milliseconds / 1000
        while time.monotonic() < deadline:
            if condition():
                return
            QTest.qWait(20)
        self.assertTrue(condition(), self.window.runtime.notice.text())

    @unittest.skipUnless(os.name == "nt", "requires Windows atomic replacement")
    def test_save_retries_a_transient_windows_sharing_violation(self):
        project = Project.create(self.root / "Demo")
        self.window.load_project(project.root)
        editor = self.window.documents.currentWidget()
        editor.setPlainText("print('saved')\n")
        original_replace = Path.replace
        failures = []

        def sometimes_locked(source, destination):
            if Path(destination) == project.path("main.py") and not failures:
                failures.append(True)
                raise PermissionError(13, "fixture busy file", str(destination), 32)
            return original_replace(source, destination)

        with patch.object(Path, "replace", sometimes_locked):
            self.window.save_current()
        self.assertEqual(failures, [True])
        self.assertEqual(project.read("main.py").text, "print('saved')\n")
        editor.setPlainText("print('protected')\n")
        with patch.object(
            Path, "replace", side_effect=PermissionError(13, "fixture busy file", "fixture", 32)
        ) as locked:
            self.window.save_current()
        self.assertEqual(locked.call_count, 3)
        self.assertEqual(project.read("main.py").text, "print('saved')\n")

    @unittest.skipUnless(
        os.name == "nt" and os.getenv("RUN01_LIVE") == "1", "requires live Windows runtime"
    )
    def test_debug_and_profile_use_independent_windows_instances(self):
        window, path = self.window, self.root / "diagnostic.py"
        marker = "fixture-" + uuid4().hex
        path.write_text(
            "def calculate():\n"
            f"    API_TOKEN = {marker!r}\n"
            "    count = 4\n"
            "    return count + 1\n"
            "result = calculate()\n"
            "print(result)\n"
            f"raise RuntimeError({marker!r})\n",
            encoding="utf-8",
        )
        window.open_file(path)
        window.set_mode("advanced")
        runtime = window.runtime
        self.addCleanup(self.stop_test_runs, runtime.namespace)
        editor = window.documents.currentWidget()
        cursor = editor.textCursor()
        cursor.setPosition(editor.document().findBlockByNumber(4).position())
        editor.setTextCursor(cursor)
        window.breakpoint_action.trigger()
        self.assertEqual(editor.breakpoint_lines(), [5])
        views = window.diagnostic_views

        def line(number, instance=None):
            return (instance is None or runtime.selected_id() == instance) and (
                views.snapshot.get("waiting")
                and views.stack.topLevelItemCount()
                and views.stack.topLevelItem(0).text(1) == str(number)
            )

        with patch(
            "autopilot_studio.gui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes
        ):
            views.actions["debug_start"].click()
            self.wait(lambda: line(5), 12000)
            debug_id = runtime.selected_id()
            views.actions["profile_start"].click()
            self.wait(lambda: views.timings.topLevelItemCount() > 0, 12000)
        profile_id = runtime.selected_id()
        self.assertNotEqual(profile_id, debug_id)
        self.assertEqual(runtime.states[debug_id], "paused")
        self.assertTrue(
            any(
                views.timings.topLevelItem(i).text(0) == "calculate"
                for i in range(views.timings.topLevelItemCount())
            )
        )
        self.assertNotIn(marker, runtime.journal.toPlainText())
        runtime.select_instance(debug_id)
        self.wait(lambda: line(5, debug_id))
        views.actions["into"].click()
        self.wait(lambda: line(2, debug_id))
        self.assertEqual(views.stack.topLevelItemCount(), 2)
        views.actions["over"].click()
        self.wait(lambda: line(3, debug_id))
        self.assertIn("•••", str(views.snapshot))
        self.assertNotIn(marker, str(views.snapshot))
        views.actions["out"].click()
        self.wait(lambda: line(6, debug_id))
        views.actions["continue"].click()
        self.wait(lambda: runtime.states.get(debug_id) == "failed")
        self.wait(lambda: views.snapshot.get("frames") and not views.snapshot.get("waiting"))
        self.assertNotIn(marker, runtime.journal.toPlainText())
        self.assertNotIn(marker, str(views.snapshot))

    def test_create_edit_complete_diagnose_find_and_save(self):
        window = self.window
        with patch(
            "autopilot_studio.gui.QFileDialog.getSaveFileName",
            return_value=(str(self.root / "Demo"), ""),
        ):
            window.project_actions["new_project"].trigger()
        self.assertEqual(window.project_tree.topLevelItem(0).text(0), "main.py")
        editor = window.documents.currentWidget()
        self.assertIsNotNone(editor)
        editor.setPlainText("message = 'hello'\npri")
        editor.moveCursor(editor.textCursor().MoveOperation.End)
        QTest.keyClick(editor, Qt.Key.Key_Space, Qt.KeyboardModifier.ControlModifier)
        self.assertIn("print", editor.completion_model.stringList())
        QTest.keyClick(editor.popup, Qt.Key.Key_Return)
        self.assertTrue(editor.toPlainText().endswith("\nprint"))
        editor.setPlainText("print(\n")
        self.wait(lambda: editor.syntax_error is not None)
        self.assertTrue(editor.extraSelections())
        editor.setPlainText("print('hello')\n")
        self.wait(lambda: editor.syntax_error is None)
        window.find_field.setText("hello")
        window.find_next()
        self.assertEqual(editor.textCursor().selectedText(), "hello")
        window.project_actions["save_file"].trigger()
        self.assertEqual(
            (self.root / "Demo/main.py").read_text(encoding="utf-8"), "print('hello')\n"
        )
        self.assertFalse(editor.document().isModified())

    def test_project_tree_new_file_and_cancel_close(self):
        window = self.window
        path = self.root / "Demo"
        window.load_project(path, create=True)
        with patch(
            "autopilot_studio.gui.QInputDialog.getText", return_value=("tools/task.py", True)
        ):
            window.project_actions["new_file"].trigger()
            window.project_actions["new_file"].trigger()
        folder = window.project_tree.findItems("tools", Qt.MatchFlag.MatchExactly)[0]
        child = folder.child(0)
        self.assertEqual(child.text(0), "task.py")
        window.project_tree.itemActivated.emit(child, 0)
        self.assertEqual(window.documents.count(), 2)
        editor = window.documents.currentWidget()
        editor.setPlainText("print('new')\n")
        self.assertIn("*", window.documents.tabText(window.documents.currentIndex()))
        with patch(
            "autopilot_studio.gui.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Cancel,
        ):
            window.close_action.trigger()
            self.assertFalse(window.close())
        self.assertIs(window.documents.currentWidget(), editor)
        with patch(
            "autopilot_studio.gui.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Save,
        ):
            window.close_action.trigger()
        self.assertEqual(window.documents.count(), 1)
        self.assertEqual((path / "tools/task.py").read_text(encoding="utf-8"), "print('new')\n")

    def test_autosave_recovery_and_disk_conflict_preserve_both_versions(self):
        window = self.window
        project = Project.create(self.root / "Demo")
        saved = project.read("main.py")
        draft = "print('draft')\n"
        project.autosave("main.py", draft, saved.revision)
        with patch(
            "autopilot_studio.gui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes
        ):
            window.load_project(project.root)
        editor = window.documents.currentWidget()
        self.assertEqual(editor.toPlainText(), draft)
        self.assertEqual(project.read("main.py"), saved)
        written = Event()
        save_draft = Project.autosave

        def watch_draft(instance, name, text, revision):
            save_draft(instance, name, text, revision)
            if text == "print('new buffer')\n":
                written.set()

        with patch.object(Project, "autosave", watch_draft):
            editor.setPlainText("print('new buffer')\n")
            self.wait(written.is_set)
        self.assertEqual(project.draft("main.py").text, "print('new buffer')\n")
        project.save("main.py", "print('external')\n")
        window.save_current()
        self.assertEqual(project.read("main.py").text, "print('external')\n")
        self.assertTrue(project.draft("main.py").conflict)
        self.assertIn("диске", window.statusBar().currentMessage())
        with patch(
            "autopilot_studio.gui.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Discard,
        ):
            window._close_document(window.documents.currentIndex())
        project.autosave("main.py", draft, saved.revision)
        window.open_file(project.path("main.py"), project, "main.py")
        editor = window.documents.currentWidget()
        self.assertEqual(editor.toPlainText(), "print('external')\n")
        editor.setPlainText("print('keeps older draft')\n")
        window.save_current()
        self.assertEqual(project.draft("main.py").text, draft)

    def test_launch_respects_syntax_confirmation_and_secret_profile(self):
        project = Project.create(self.root / "Demo")
        profile = LaunchProfile(
            environment="system", secret_refs=(("DEMO_TOKEN", "FIXTURE_SECRET"),)
        )
        project.write_manifest(replace(project.manifest, profiles=(("default", profile),)))
        self.window.load_project(project.root)
        editor = self.window.documents.currentWidget()
        with (
            patch.object(self.window.runtime, "submit") as submit,
            patch(
                "autopilot_studio.gui.QMessageBox.question",
                return_value=QMessageBox.StandardButton.No,
            ) as confirm,
        ):
            editor.setPlainText("return\n")
            self.window.launch()
            self.assertIsNotNone(editor.syntax_error)
            confirm.assert_not_called()
            editor.setPlainText("print(1)\n")
            self.window.launch()
            submit.assert_not_called()
            confirm.return_value = QMessageBox.StandardButton.Yes
            self.window.launch()
            args = submit.call_args.args[1]
            self.assertFalse(args["capture_output"])
            self.assertEqual(args["profile"], "default")
        self.assertEqual(project.read("main.py").text, "print(1)\n")

    def test_standalone_file_preserves_bom_and_crlf(self):
        path = self.root / "пример.py"
        path.write_bytes("\ufeffprint(1)\r\n".encode())
        with patch(
            "autopilot_studio.gui.QFileDialog.getOpenFileName", return_value=(str(path), "")
        ):
            self.window.project_actions["open_script"].trigger()
        editor = self.window.documents.currentWidget()
        self.assertEqual(editor.toPlainText(), "print(1)\n")
        self.assertFalse(self.window.runtime.profiles.isEnabled())
        editor.setPlainText("print(2)\n")
        self.window.save_current()
        self.assertEqual(path.read_bytes(), "\ufeffprint(2)\r\n".encode())

    def test_runtime_connection_error_and_recovery_keep_operation_scope(self):
        run = self.window.runtime
        run._receive("poll", "", _Poll("old-dispatcher", [], {}, "", {}, []))
        run._receive("poll", "", OSError())
        self.assertIn("потеряна", run.notice.text())
        self.window.set_language("en")
        self.assertIn("lost", run.notice.text())
        self.window.set_language("ru")
        run._receive("poll", "", _Poll("old-dispatcher", [], {}, "", {}, []))
        self.assertIn("восстановлена", run.notice.text())
        run.pending["missing"] = ("start", "local.py")
        run._receive(
            "poll",
            "",
            _Poll(
                "new-dispatcher",
                [{"instance_id": "unusable", "state": ["unexpected"]}],
                {"missing": {"done": True, "error": {"message": "Test outcome unavailable"}}},
                "",
                {},
                [],
            ),
        )
        self.assertEqual(run.notice.text(), "Test outcome unavailable")
        self.assertEqual(run.table.topLevelItemCount(), 0)
        self.assertFalse(run.pending)
        run._receive("restart", "", RunError(ErrorCode.INVALID_REQUEST, "Test failure"))
        self.assertEqual(run.notice.text(), "Test failure")
        run._receive("restart", "", PermissionError())
        self.assertEqual(run.notice.text(), self.window._text("runtime_error"))

    def test_invalid_runtime_replies_and_expired_operations(self):
        with self.assertRaises(RunError):
            _object(uuid4())
        with self.assertRaises(RunError):
            _rows("invalid")
        with patch("autopilot_studio._gui_runtime.RuntimeClient") as factory:
            client = factory.return_value.__enter__.return_value
            client.call.side_effect = [
                {"dispatcher_id": "test", "instances": []},
                RunError(ErrorCode.TARGET_UNAVAILABLE, "Operation expired"),
            ]
            self.assertTrue(_poll("test", "", ("operation",)).operations["operation"]["done"])
            client.call.side_effect = [
                {"dispatcher_id": "test", "instances": []},
                RunError(ErrorCode.ACCESS_DENIED, "Access denied"),
            ]
            with self.assertRaises(RunError):
                _poll("test", "", ("operation",))
        with self.assertRaises(OSError):
            _command(
                "test", "start", {}, lambda: Path("fixture-not-created.py").resolve(strict=True)
            )

    @unittest.skipUnless(
        os.name == "nt" and os.getenv("RUN01_LIVE") == "1", "requires live Windows runtime"
    )
    def test_real_runtime_launch_pause_resume_stop_and_independent_journals(self):
        window = self.window
        window.load_project(self.root / "Demo", create=True)
        editor = window.documents.currentWidget()
        editor.setPlainText(
            "from autopilot_studio.api import sleep\n"
            "from pathlib import Path\n"
            "print(Path('label.txt').read_text(), flush=True)\n"
            "for _ in range(1200):\n    sleep(0.05)\n"
        )
        label = self.root / "Demo/label.txt"
        label.write_text("first-instance", encoding="utf-8")
        runtime = window.runtime
        self.addCleanup(self.stop_test_runs, runtime.namespace)
        ticks = []
        timer = QTimer(window)
        timer.setInterval(30)
        timer.timeout.connect(lambda: ticks.append(1))
        timer.start()
        with patch(
            "autopilot_studio.gui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes
        ):
            runtime.buttons["launch"].click()
            self.wait(lambda: "first-instance" in runtime.journal.toPlainText(), milliseconds=45000)
            first = runtime.selected_id()
            label.write_text("second-instance", encoding="utf-8")
            runtime.buttons["launch"].click()
            self.wait(
                lambda: "second-instance" in runtime.journal.toPlainText(), milliseconds=12000
            )
        second = runtime.selected_id()
        self.assertNotEqual(first, second)
        self.assertGreater(len(ticks), 5)
        timer.stop()
        self.assertNotIn("first-instance", runtime.journal.toPlainText())
        self.assertTrue(runtime.buttons["pause"].isEnabled())
        runtime.buttons["pause"].click()
        self.wait(lambda: runtime.states.get(second) == "paused")
        self.wait(runtime.buttons["resume"].isEnabled)
        runtime.buttons["resume"].click()
        self.wait(lambda: runtime.states.get(second) == "running")
        self.wait(runtime.buttons["stop"].isEnabled)
        runtime.buttons["stop"].click()
        self.wait(lambda: runtime.states.get(second) == "stopped")
        runtime.select_instance(first)
        self.wait(lambda: "first-instance" in runtime.journal.toPlainText())
        self.assertNotIn("second-instance", runtime.journal.toPlainText())
        self.wait(runtime.buttons["force_stop"].isEnabled)
        runtime.buttons["force_stop"].click()
        self.wait(lambda: runtime.states.get(first) == "stopped")
        runtime.select_instance(second)
        self.wait(runtime.buttons["restart"].isEnabled)
        runtime.buttons["restart"].click()
        self.wait(lambda: runtime.selected_id() not in (first, second, ""))
        replacement = runtime.selected_id()
        self.wait(lambda: "second-instance" in runtime.journal.toPlainText())
        runtime.buttons["emergency"].click()
        self.wait(lambda: runtime.states.get(replacement) == "stopped")
        self.wait(runtime.buttons["allow_launch"].isEnabled)
        with patch(
            "autopilot_studio.gui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes
        ):
            runtime.buttons["allow_launch"].click()
            self.wait(lambda: runtime.notice.text() == window._text("command_done"))
            separate = self.root / "standalone.py"
            separate.write_text("print('standalone-fixture')\n", encoding="utf-8")
            window.open_file(separate)
            self.wait(runtime.buttons["launch"].isEnabled)
            runtime.buttons["launch"].click()
            self.wait(
                lambda: "standalone-fixture" in runtime.journal.toPlainText(), milliseconds=12000
            )


if __name__ == "__main__":
    unittest.main()

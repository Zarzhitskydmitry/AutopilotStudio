import os
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

try:
    from PySide6.QtCore import QPointF, QSettings, Qt
    from PySide6.QtGui import QImage
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    raise unittest.SkipTest("GUI checks require PySide6") from error

from autopilot_studio._gui_capture import FramePreview
from autopilot_studio._gui_tool_commands import Command, python_source
from autopilot_studio.api import CaptureMethod
from autopilot_studio.examples import basics
from autopilot_studio.gui import Workspace


class ToolsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault(
            "QT_QPA_PLATFORM", "windows" if os.getenv("GUI04_LIVE") == "1" else "offscreen"
        )
        cls.app = QApplication.instance() or QApplication([])

    def test_drag_maps_scaled_preview_to_physical_pixels(self):
        view = FramePreview()
        view.resize(500, 300)
        view.set_frame(QImage(1000, 400, QImage.Format.Format_RGB32))
        self.assertEqual(view.rectangle(QPointF(300, 180), QPointF(100, 100)), (200, 100, 400, 160))
        self.assertIsNone(view.rectangle(QPointF(10, 10), QPointF(20, 20)))

    def test_builder_quotes_strings_and_generates_all_operations(self):
        title = 'Window "test"\nprint(0)'
        for operation in ("capture", "template", "color", "ocr"):
            command = Command(operation, template="C:/a 'b'/test.bmp", languages=("eng", "rus"))
            source = python_source(title, 42, CaptureMethod.AUTO, (1, 2, 30, 40), command)
            self.assertIn(repr(title), source)
            compile(source, "<GUI command>", "exec")

    def test_help_indexes_types_and_runs_builtin_example(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "layout.ini"
        window = Workspace(QSettings(str(path), QSettings.Format.IniFormat))
        self.addCleanup(window.close)
        window.open_page("help")
        window.help_panel.search.setText("OcrOptions")
        self.assertGreater(window.help_panel.entries.count(), 0)
        self.assertIn("OcrOptions", window.help_panel.details.toPlainText())
        self.assertEqual(basics(), {"percentage": "25.00", "rounded": 7})
        window.help_panel.search.setText("invalid-nonexistent-function")
        window.set_language("en")
        self.assertEqual(window.help_panel.entries.count(), 0)
        self.assertEqual(window.help_panel.details.toPlainText(), "No matching entries")

    def test_plugin_reference_displays_panel_metadata_without_loading_code(self):
        from autopilot_studio._gui_help import HelpPanel

        panel = HelpPanel(lambda: True)
        self.addCleanup(panel.close)
        example = (
            Path(__file__).resolve().parents[1] / "examples" / "plugins" / "rust" / "plugin.json"
        )
        self.assertTrue(panel.load_plugin_help(example))
        self.assertEqual(panel.entries.count(), 2)
        panel.entries.setCurrentRow(1)
        self.assertIn("example.rust.describe", panel.details.toPlainText())
        self.assertFalse(panel.load_plugin_help(example.with_name("missing.json")))
        self.assertIn("unavailable", panel.plugin_status.text())

    def test_insert_appends_to_python_and_keeps_a_data_file_intact(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / "layout.ini"
        window = Workspace(QSettings(str(path), QSettings.Format.IniFormat))
        self.addCleanup(window.close)
        window._can_close = lambda editors: True
        data = root / "data.json"
        data.write_text('{"value": 2}', encoding="utf-8")
        window.open_file(data)
        window.tools.code.setPlainText("print(2)\n")
        window.tools._insert()
        self.assertEqual(window.documents.currentWidget().toPlainText(), '{"value": 2}')
        self.assertIn("Python", window.tools.status.text())
        script = root / "script.py"
        script.write_text("answer = 2\n", encoding="utf-8")
        window.open_file(script)
        window.open_page("tools")
        window.tools._insert()
        self.assertEqual(window.tabs.currentWidget().objectName(), "editor")
        self.assertEqual(
            window.documents.currentWidget().toPlainText().split(),
            [
                "answer",
                "=",
                "2",
                "print(2)",
            ],
        )

        editor = window.documents.currentWidget()
        window.close()
        window._edited(editor)

    @unittest.skipUnless(
        sys.platform == "win32" and os.getenv("GUI04_LIVE") == "1", "requires Windows desktop"
    )
    def test_windows_capture_search_ocr_and_generated_command(self):
        import ctypes
        import tkinter as tk

        title = f"AutoPilot GUI-04 fixture {os.getpid()}"
        target = tk.Tk()
        self.addCleanup(target.destroy)
        target.title(title)
        target.geometry("500x220+160+120")
        target.attributes("-topmost", True)
        canvas = tk.Canvas(target, bg="white", highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        canvas.create_rectangle(10, 10, 50, 50, fill="red", outline="")
        canvas.create_text(
            20,
            85,
            text="HELLO 12345 WORLD",
            fill="black",
            font=("Segoe UI", 26, "bold"),
            anchor="nw",
        )
        target.update()
        ctypes.WinDLL("dwmapi").DwmFlush()

        folder = Path(self.enterContext(TemporaryDirectory()))
        path = folder / "layout.ini"
        window = Workspace(QSettings(str(path), QSettings.Format.IniFormat))
        self.addCleanup(window.close)
        window.open_page("tools")
        window.show()
        tools = window.tools

        def finish():
            for _ in range(600):
                target.update()
                if not tools.busy:
                    return
                QTest.qWait(20)
            self.fail("Desktop tool did not finish")

        tools.refresh.click()
        finish()
        index = tools.windows.findText(title, Qt.MatchFlag.MatchStartsWith)
        self.assertGreaterEqual(index, 0)
        tools.windows.setCurrentIndex(index)
        self.assertIn(title, window.dock_labels["target"].text())
        tools.methods.setCurrentText(CaptureMethod.WGC)
        tools.capture_button.click()
        finish()
        self.assertIsNotNone(tools.current, tools.result.toPlainText())
        self.assertGreaterEqual(tools.current.bounds.width, 500)

        tools.region[2].setValue(80)
        tools.region[3].setValue(80)
        self.assertEqual(tools.preview.selection, (0, 0, 80, 80))
        tools.test.click()
        finish()
        self.assertIn("80 × 80 px", tools.result.toPlainText())
        tools.operations.setCurrentIndex(2)
        tools.color.setText("#ABCDEF")
        tools.test.click()
        finish()
        self.assertIn("Ничего не найдено", tools.result.toPlainText())
        tools.color.setText("#FF0000")
        tools.test.click()
        finish()
        self.assertEqual(tools.preview.boxes, ((10, 10, 1, 1),))
        tools.build.click()
        source = tools.code.toPlainText()
        namespace = {"__name__": "__main__"}
        with redirect_stdout(StringIO()):
            exec(compile(source, "<GUI command>", "exec"), namespace)
        self.assertEqual((namespace["result"].x, namespace["result"].y), (10, 10))

        template_path = folder / "red.bmp"
        image = QImage(20, 20, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.red)
        self.assertTrue(image.save(str(template_path)))
        tools.operations.setCurrentIndex(1)
        tools.template.setText(str(template_path))
        tools.test.click()
        finish()
        self.assertTrue(tools.preview.boxes, tools.result.toPlainText())

        tools.whole.click()
        tools.operations.setCurrentIndex(3)
        tools.engine.setCurrentIndex(1)
        tools.test.click()
        finish()
        self.assertIn("12345", tools.result.toPlainText())
        self.assertTrue(tools.preview.boxes)
        target.geometry("540x220+160+120")
        target.update()
        ctypes.WinDLL("dwmapi").DwmFlush()
        tools.test.click()
        finish()
        self.assertIsNone(tools.current)
        self.assertIn("Источник недоступен", tools.status.text())

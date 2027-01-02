import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

try:
    from PySide6.QtCore import QSettings
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QApplication, QLabel, QMessageBox
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    raise unittest.SkipTest("GUI checks require the optional gui dependencies") from error

from autopilot_studio._gui_runtime import _Poll
from autopilot_studio._gui_tool_commands import list_windows, screenshot_destination
from autopilot_studio.gui import Workspace


class GuiErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.window = Workspace(
            QSettings(str(self.root / "layout.ini"), QSettings.Format.IniFormat),
            namespace=f"err02-{uuid4().hex[:12]}",
        )
        self.addCleanup(self.window.close)
        self.window.show()
        self.panel = self.window.errors
        self.instance = str(uuid4())
        self.states = [{"instance_id": self.instance, "state": "failed"}]
        self.info = {
            "error": {"code": "unsupported", "message": "Script raised CaptureError"},
            "script": str(self.root / "synthetic.py"),
            "cleanup_confirmed": True,
            "diagnostics": {
                "failure": {
                    "exception": "CaptureError",
                    "source": "ocr",
                    "frames": [
                        {
                            "function": "fixture",
                            "line": 12,
                            "variables": [{"name": "token", "value": "•••"}],
                        }
                    ],
                }
            },
        }

    def update_panel(self):
        self.window.runtime._apply_poll(
            _Poll("fixture", self.states, {}, self.instance, self.info, [])
        )

    def test_failed_run_notifies_once_and_renders_diagnostics_and_cleanup(self):
        notices = []
        self.panel.notice.connect(notices.append)
        self.update_panel()
        self.update_panel()
        self.assertEqual(len(notices), 1)
        self.assertIn("OCR", self.panel.summary.text())
        self.assertIn("подтверждена", self.panel.summary.text())
        self.assertEqual(self.panel.stack.topLevelItem(0).child(0).text(1), "•••")
        self.assertFalse(self.panel.screenshot.isEnabled())
        self.window.runtime.buttons["errors"].click()
        self.assertTrue(self.window.docks["errors"].isVisible())
        self.info = {"error": self.info["error"], "cleanup_confirmed": False}
        self.update_panel()
        self.assertIn("не подтверждена", self.panel.summary.text())
        self.assertEqual(self.panel.stack.topLevelItemCount(), 0)
        self.window.set_language("en")
        self.assertIn("could not be confirmed", self.panel.summary.text())

    @unittest.skipUnless(os.name == "nt", "requires Windows drive types")
    def test_destination_rejects_network_and_overwrite(self):
        with self.assertRaises(ValueError):
            screenshot_destination(Path(r"\\example.invalid\share\picture.png"))
        target = self.root / "existing.png"
        target.write_bytes(b"fixture")
        with self.assertRaises(FileExistsError):
            screenshot_destination(target)
        self.assertEqual(target.read_bytes(), b"fixture")

    @unittest.skipUnless(
        os.name == "nt" and os.getenv("ERR02_LIVE") == "1", "requires native Windows desktop"
    )
    def test_consent_real_local_png_and_lost_target(self):
        fixture = QLabel("Synthetic ERR-02 screenshot")
        fixture.setWindowTitle(f"ERR-02 synthetic {uuid4().hex[:8]}")
        fixture.setStyleSheet("background-color: #37608e; color: white")
        fixture.resize(300, 160)
        self.addCleanup(fixture.close)
        fixture.show()
        self.app.processEvents()
        candidate = next(item for item in list_windows() if item.title == fixture.windowTitle())
        self.window.tools._apply_windows((candidate,))
        self.window.tools.windows.setCurrentIndex(0)
        self.update_panel()
        self.assertTrue(self.panel.screenshot.isEnabled())
        output = self.root / "error.png"
        results = []
        self.panel.screenshot_finished.connect(results.append)
        with (
            patch(
                "autopilot_studio._gui_errors.QFileDialog.getSaveFileName",
                return_value=(str(output), ""),
            ) as choose,
            patch(
                "autopilot_studio.gui.QMessageBox.question",
                return_value=QMessageBox.StandardButton.No,
            ) as ask,
        ):
            self.panel.screenshot.click()
            self.assertFalse(output.exists())
            self.assertEqual(results, [])
            self.assertEqual(ask.call_args.args[-1], QMessageBox.StandardButton.No)
            self.assertIn(candidate.title, ask.call_args.args[2])
            ask.return_value = QMessageBox.StandardButton.Yes
            self.panel.screenshot.click()
            self.wait_screenshot(results, 1)
            self.assertTrue(results[-1])
            image = QImage(str(output))
            self.assertFalse(image.isNull())
            self.assertGreaterEqual(image.width(), 200)
            self.assertFalse(list(self.root.glob(".frame-*.tmp")))
            fixture.close()
            self.app.processEvents()
            lost = self.root / "lost.png"
            choose.return_value = (str(lost), "")
            self.panel.screenshot.click()
            self.wait_screenshot(results, 2)
            self.assertFalse(results[-1])
            self.assertFalse(lost.exists())

    def wait_screenshot(self, results, total):
        deadline = time.monotonic() + 10
        while len(results) < total and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertEqual(len(results), total)

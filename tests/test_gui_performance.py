import os
import time
import unittest
from threading import Event, Thread
from unittest.mock import patch
from uuid import uuid4

try:
    from PySide6.QtWidgets import QApplication
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    raise unittest.SkipTest("GUI checks require the optional gui dependencies") from error

from autopilot_studio._gui_performance import PerformancePanel
from autopilot_studio.dispatcher import serve


class PerformancePanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def test_selects_adaptive_cpu_only_and_displays_unavailable_values(self):
        panel = PerformancePanel("fixture", lambda: "en", lambda: "selected")
        self.addCleanup(panel.shutdown)
        panel.hardware = {"cores": 4, "available": 1024, "adapters": [], "gpu": None}
        panel.preset.setCurrentIndex(panel.preset.findData("adaptive"))
        self.assertEqual(panel.fields["fps"].value(), 12)
        self.assertFalse(panel.gpu.isChecked())
        panel._render()
        self.assertIn("GPU · Unavailable", panel.metrics.toPlainText())
        self.assertIn("No hardware GPU detected", panel.metrics.toPlainText())

    def test_worker_can_finish_after_native_panel_has_been_deleted(self):
        from shiboken6 import delete

        panel = PerformancePanel("fixture", lambda: "en", lambda: "")
        with patch("autopilot_studio._gui_performance.RuntimeClient") as factory:
            client = factory.return_value.__enter__.return_value
            client.call.side_effect = lambda *args, **kwargs: delete(panel)
            panel._work("performance", {})
        self.app.processEvents()

    @unittest.skipUnless(
        os.name == "nt" and os.getenv("PERF01_LIVE") == "1", "requires Windows dispatcher IPC"
    )
    def test_native_panel_applies_profile_and_manual_limits(self):
        namespace, stop = f"perf01-{uuid4().hex[:12]}", Event()
        thread = Thread(target=serve, args=(namespace,), kwargs={"shutdown": stop}, daemon=True)
        thread.start()

        def finish():
            stop.set()
            thread.join(12)
            self.assertFalse(thread.is_alive())

        self.addCleanup(finish)
        panel = PerformancePanel(namespace, lambda: "en", lambda: "")
        self.addCleanup(panel.shutdown)
        panel.show()
        self.addCleanup(panel.close)

        def wait(predicate, kick=lambda: None):
            deadline = time.monotonic() + 10
            while not predicate() and time.monotonic() < deadline:
                kick()
                self.app.processEvents()
                time.sleep(0.025)
            self.assertTrue(predicate(), panel.notice.text())

        wait(lambda: bool(panel.hardware), panel.refresh)
        self.assertGreater(panel.hardware["cores"], 0)
        wait(lambda: not panel.pending)
        panel.preset.setCurrentIndex(panel.preset.findData("eco"))
        panel.fields["fps"].setValue(17)
        panel.apply.click()
        wait(lambda: panel.effective.get("fps") == 17)
        self.assertEqual(panel.effective["runs"], 3)
        self.assertFalse(panel.effective["gpu"])

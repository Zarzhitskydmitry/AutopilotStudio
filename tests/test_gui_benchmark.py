import os
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

try:
    from PySide6.QtWidgets import QApplication, QLabel
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    raise unittest.SkipTest("GUI checks require the optional gui dependencies") from error

from autopilot_studio._gui_performance import PerformancePanel
from autopilot_studio._gui_tool_commands import list_windows
from autopilot_studio._gui_tools import ToolsPanel
from autopilot_studio.capture import CaptureMethod
from autopilot_studio.performance import MIB


class GuiBenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def make_panel(self, task=lambda: None):
        panel = PerformancePanel("fixture", lambda: "en", lambda: "", task)
        panel.hardware = {"cores": 4, "available": 2048 * MIB, "adapters": []}
        self.addCleanup(panel.shutdown)
        self.addCleanup(panel.close)
        return panel, panel.benchmark

    def wait(self, ready):
        deadline = time.monotonic() + 16
        while not ready() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertTrue(ready())

    def test_recommendation_fills_draft_without_applying_and_can_be_overridden(self):
        panel, bench = self.make_panel()
        bench.start.click()
        self.assertIn("Select a window", bench.report.text())
        bench.scenario.setCurrentIndex(bench.scenario.findData("fixture"))
        bench.goal.setValue(10)
        bench.start.click()
        self.wait(lambda: bench.result is not None)
        self.assertIn("p95", bench.report.text())
        self.assertIn("7/7", bench.report.text())
        self.assertIn("Suitable", bench.report.text())
        self.assertEqual(panel.fields["fps"].value(), 30)
        with patch.object(panel, "_submit") as submit:
            bench.copy.click()
            self.assertEqual(panel.fields["fps"].value(), 10)
            self.assertEqual(panel.fields["runs"].value(), 1)
            self.assertEqual(submit.call_count, 0)
            panel.fields["fps"].setValue(12)
            panel.apply.click()
            self.assertEqual(submit.call_args.args[1]["fps"], 12)
        bench.goal.setValue(14)
        self.assertIsNone(bench.result)
        self.assertFalse(bench.copy.isEnabled())

    @unittest.skipUnless(
        os.name == "nt" and os.getenv("PERF02_WINDOW") == "1", "requires an interactive desktop"
    )
    def test_real_selected_window_is_measured_through_tools(self):
        fixture = QLabel("Synthetic PERF-02 window")
        fixture.setWindowTitle(f"PERF-02 synthetic {uuid4().hex[:8]}")
        fixture.resize(320, 180)
        self.addCleanup(fixture.close)
        fixture.show()
        self.app.processEvents()
        candidate = next(item for item in list_windows() if item.title == fixture.windowTitle())
        tools = ToolsPanel(lambda: True, lambda _: False)
        self.addCleanup(tools.shutdown)
        tools._apply_windows((candidate,))
        tools.windows.setCurrentIndex(0)
        tools.methods.setCurrentIndex(tuple(CaptureMethod).index(CaptureMethod.WGC))
        _, bench = self.make_panel(tools.benchmark_task)
        bench.goal.setValue(1)
        bench.start.click()
        self.wait(lambda: bench.result is not None)
        self.assertIn(candidate.title, bench.report.text())
        self.assertEqual(len(bench.result[3].durations_ms), 7, bench.report.text())
        self.assertEqual(bench.result[3].methods, ("wgc",))
        print(f"PERF-02 real window p95={bench.result[3].p95_ms:.2f} ms")

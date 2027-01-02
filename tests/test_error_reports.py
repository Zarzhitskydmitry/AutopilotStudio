import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from autopilot_studio._diagnostics import failure_fields
from autopilot_studio.contracts import ErrorCode, InstanceState, ProjectId
from autopilot_studio.runtime import RunManager, RunSpec


class ErrorReportTests(unittest.TestCase):
    def test_worker_report_accepts_only_bounded_scalar_previews(self):
        value = failure_fields(
            {
                "exception": "RuntimeError",
                "source": "other",
                "code": "unknown",
                "frames": [
                    {
                        "function": "<markup>",
                        "line": 12,
                        "variables": [
                            {"name": "text", "value": "private-text"},
                            {"name": "token", "value": "123456"},
                            {"name": "count", "value": "17"},
                        ],
                    }
                ],
            }
        )
        self.assertEqual(value["source"], "script")
        self.assertIsNone(value["code"])
        self.assertEqual(
            value["frames"][0]["variables"],
            [
                {"name": "text", "value": "•••"},
                {"name": "token", "value": "•••"},
                {"name": "count", "value": "17"},
            ],
        )
        self.assertEqual(value["frames"][0]["function"], "•••")


@unittest.skipUnless(os.name == "nt", "requires Windows Job Objects")
class ErrorReportWorkerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.manager = self.enterContext(RunManager())

    def launch(self, source, **kwargs):
        script = self.root / f"{uuid4()}.py"
        script.write_text(source, encoding="utf-8")
        spec = RunSpec(ProjectId(uuid4()), script, trusted=True, capture_output=True, **kwargs)
        launched = self.manager.wait_operation(self.manager.start(spec), timeout=10)
        self.assertIsNone(launched.error)
        return launched.instance_id

    def wait_failed(self, instance):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            info = self.manager.info(instance)
            if info.status.state is InstanceState.FAILED:
                self.assertTrue(info.cleanup_confirmed)
                return info
            time.sleep(0.01)
        self.fail("Worker did not report failure")

    def test_exception_report_masks_values_and_journal_and_keeps_other_run_alive(self):
        other = self.launch("from autopilot_studio.api import sleep\nsleep(30)\n")
        with patch.dict(os.environ, {"FIXTURE_TOKEN": "synthetic-redaction-value"}):
            instance = self.launch("""
import os
def fail():
    alias = os.environ['FIXTURE_TOKEN']
    password = 314159
    count = 17
    print('value=' + alias, flush=True)
    print('x' * 1018 + alias, flush=True)
    print('safe output', flush=True)
    raise RuntimeError(alias)
fail()
""")
            info = self.wait_failed(instance)
        report = info.diagnostic_data["failure"]
        self.assertEqual(report["source"], "script")
        self.assertEqual(report["exception"], "RuntimeError")
        inner = report["frames"][0]
        self.assertEqual(inner["function"], "fail")
        self.assertEqual(
            {row["name"]: row["value"] for row in inner["variables"]},
            {"alias": "•••", "password": "•••", "count": "17"},
        )
        output = [row.text for row in self.manager.journal(instance)]
        self.assertNotIn("synthetic-redaction-value", repr((report, output)))
        self.assertIn("value=•••", output)
        self.assertIn("safe output", output)
        self.assertFalse(any(row.startswith("xxxx") for row in output))
        self.assertIs(self.manager.info(other).status.state, InstanceState.RUNNING)

    def test_window_loss_ocr_failure_and_watchdog_have_distinct_reports(self):
        cases = (
            (
                "from autopilot_studio.windows import WindowManager\n"
                "from autopilot_studio.contracts import Window, Rect, CoordinateOrigin, CoordinateSpace\n"
                "from uuid import uuid4\nfrom datetime import datetime, timezone\n"
                "with WindowManager() as w:\n"
                "    bounds = Rect(0, 0, 1, 1, CoordinateSpace(CoordinateOrigin.SCREEN))\n"
                "    w.inspect(Window(uuid4(), 1, 1, datetime.now(timezone.utc), bounds, 96))\n",
                "window",
                ErrorCode.TARGET_UNAVAILABLE,
            ),
            (
                "from pathlib import Path\nfrom autopilot_studio.ocr import TesseractOcr, OcrOptions\n"
                "TesseractOcr(Path('missing.exe')).recognize(None, OcrOptions(), None)\n",
                "ocr",
                ErrorCode.UNSUPPORTED,
            ),
        )
        for source, category, code in cases:
            with self.subTest(category=category):
                failed = self.wait_failed(self.launch(source))
                self.assertEqual(failed.error.code, code)
                self.assertEqual(failed.diagnostic_data["failure"]["source"], category)
        timeout = self.wait_failed(
            self.launch("from time import sleep\nsleep(30)\n", run_timeout=2)
        )
        self.assertEqual(timeout.error.code, ErrorCode.EXECUTION_TIMEOUT)
        self.assertIsNone(timeout.diagnostic_data)

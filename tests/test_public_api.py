import inspect
import io
import json
import os
import subprocess
import sys
import time
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from autopilot_studio import api, cli


class PublicApiTests(unittest.TestCase):
    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(list(args))
        return code, json.loads(stdout.getvalue()) if stdout.getvalue() else None, stderr.getvalue()

    def test_api_version_and_searchable_offline_metadata(self):
        self.assertRegex(api.API_VERSION, r"^\d+\.\d+\.\d+$")
        code, result, error = self.invoke("help", "ocr")
        self.assertEqual((code, error), (0, ""))
        row = next(item for item in result if item["name"] == "ocr.recognize")
        self.assertEqual(row["signature"], str(inspect.signature(api.OcrService.recognize)))
        self.assertTrue(row["errors"])
        self.assertTrue(row["example"])
        self.assertEqual(self.invoke("help", "no-such-function")[1], [])

    def test_builtin_example_uses_python_without_desktop_or_ai(self):
        code, result, error = self.invoke("example", "basics")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(result["percentage"], "25.00")
        self.assertEqual(result["rounded"], 7)

    def test_runtime_arguments_preserved(self):
        with patch.object(cli, "runtime_main", return_value=7) as run:
            self.assertEqual(cli.main(["run", "start", "a.py", "--trust", "--arg=-5"]), 7)
            run.assert_called_once_with(["start", "a.py", "--trust", "--arg=-5"])

    def test_examples_and_invalid_targets_report_structured_errors(self):
        for args in (
            ("example", "window"),
            ("capture", "--desktop", "--client-only"),
            ("capture", "--monitor", "0", "--pid", "5"),
            ("ocr", "--desktop", "--engine", "windows", "--tessdata", "data"),
        ):
            with self.subTest(args=args):
                code, result, error = self.invoke(*args)
                self.assertEqual((code, result), (1, None))
                self.assertEqual(json.loads(error)["error"], "invalid_request")
        with patch.object(cli, "runtime_main") as runtime, self.assertRaises(SystemExit) as missing:
            self.invoke("input", "--title", "Test", "--key", "A")
        self.assertEqual(missing.exception.code, 2)
        runtime.assert_not_called()
        with self.assertRaises(SystemExit) as version:
            with redirect_stdout(io.StringIO()) as output:
                cli.main(["--version"])
        self.assertEqual(version.exception.code, 0)
        self.assertIn(api.API_VERSION, output.getvalue())

    def test_frame_commands_preserve_outcomes_and_request_parameters(self):
        frame_id = uuid4()
        ref = api.FrameRef(
            frame_id,
            datetime.now(timezone.utc),
            "test",
            api.Rect(-8, 1, 24, 16, api.CoordinateSpace(api.CoordinateOrigin.SCREEN)),
        )
        with (
            patch.object(api, "Studio") as studio_class,
            TemporaryDirectory() as directory,
        ):
            studio = studio_class.return_value.__enter__.return_value
            studio.capture.return_value = ref
            studio.frames.monitors.return_value = (ref.bounds,)
            studio.frames.attempts.return_value = ()
            path = Path(directory) / "image.bmp"
            path.write_bytes(b"BM")
            code, result, _ = self.invoke(
                "capture", "--monitor", "0", "--area", "-8", "1", "24", "16", "--output", str(path)
            )
            self.assertEqual(code, 0)
            self.assertEqual(result["frame"]["frame_id"], str(frame_id))
            self.assertEqual(result["frame"]["bounds"]["left"], -8)
            self.assertEqual(studio.capture.call_args.kwargs["area"], ref.bounds)
            authorize = studio.frames.export.call_args.kwargs["authorize"]
            self.assertTrue(authorize(path.resolve()))
            self.assertFalse(authorize(path.with_suffix(".png")))
            self.assertEqual(self.invoke("capture", "--monitor", "-1")[0], 1)
            studio.vision.find_one.return_value = api.LowConfidence(0.7)
            code, result, _ = self.invoke("vision", "--title", "Test", "--template", str(path))
            self.assertEqual((code, result), (0, {"status": "low_confidence", "score": 0.7}))
            self.assertEqual(studio.vision.find_one.call_args.args[2].bmp, b"BM")
            studio.pixels.find_color.return_value = api.NoMatch()
            code, result, _ = self.invoke("vision", "--desktop", "--color", "1", "2", "3")
            self.assertEqual((code, result), (0, {"status": "no_match"}))
            studio.ocr.recognize.return_value = api.OcrResult("fixture", "windows", ())
            code, result, _ = self.invoke("ocr", "--title", "Test", "--engine", "windows")
            self.assertEqual((code, result["text"]), (0, "fixture"))
            studio.ocr.recognize_number.return_value = api.parse_number("25%", "en-US")
            code, result, _ = self.invoke("ocr", "--desktop", "--locale", "en-US", "--line")
            self.assertEqual((code, result["value"]), (0, "0.25"))
            self.assertEqual(
                studio.ocr.recognize_number.call_args.kwargs["options"].mode, api.OcrMode.LINE
            )
            self.assertEqual(
                self.invoke("input", "--title", "Test", "--key", "F6", "--confirm-input")[0], 0
            )
            self.assertTrue(studio.send_input.call_args.kwargs["confirm"])
            studio.capture.side_effect = api.CaptureError(
                api.ErrorCode.TARGET_UNAVAILABLE, "Window closed"
            )
            code, result, error = self.invoke("capture", "--desktop")
            self.assertEqual(
                (code, result, json.loads(error)["error"]), (1, None, "target_unavailable")
            )
            studio.capture.side_effect = OSError("fixture")
            self.assertEqual(
                json.loads(self.invoke("capture", "--desktop")[2])["error"], "io_error"
            )


class StudioTests(unittest.TestCase):
    def test_session_shares_ownership_and_closes_resources_in_reverse_order(self):
        with ExitStack() as stack:
            factories = {}
            for name in (
                "WindowManager",
                "CaptureService",
                "TemplateMatcher",
                "PixelVision",
                "FrameWatcher",
                "OcrService",
                "InputController",
                "InputQueue",
            ):
                factories[name] = stack.enter_context(patch.object(api, name))
            platform = stack.enter_context(patch("autopilot_studio._run_pipe", create=True))
            stack.enter_context(patch.object(api.sys, "platform", "win32"))
            owner_exit = Mock()
            lease = platform.Listener.return_value
            lease.close = owner_exit.lease
            queue = factories["InputQueue"].return_value
            queue.close = owner_exit.input
            windows = factories["WindowManager"].return_value.__enter__.return_value
            frame_service = factories["CaptureService"].return_value.__enter__.return_value
            factories["CaptureService"].return_value.__exit__.side_effect = owner_exit.frames
            factories["WindowManager"].return_value.__exit__.side_effect = owner_exit.windows
            target = windows.select.return_value
            candidate = SimpleNamespace(title="Fixture")
            windows.find_windows.return_value = (candidate, SimpleNamespace(title="Fixture 2"))
            with api.Studio(capture_method=api.CaptureMethod.WGC) as studio:
                self.assertIs(studio.select_window("Fixture", pid=42), target)
                windows.select.assert_called_once_with(candidate)
                self.assertIs(studio.capture(window=target), frame_service.capture.return_value)
                self.assertEqual(frame_service.capture.call_args.args, (studio.owner,))
                factories["FrameWatcher"].assert_called_once_with(frame_service, studio.vision)
                factories["OcrService"].assert_called_once_with(frame_service, None)
                action = api.KeyPress("F6")
                for kwargs, expected in (
                    ({}, api.ErrorCode.ACCESS_DENIED),
                    (
                        {"confirm": True, "mode": api.InputMode.BACKGROUND},
                        api.ErrorCode.UNSUPPORTED,
                    ),
                    ({"confirm": True, "frame": Mock()}, api.ErrorCode.STALE_FRAME),
                ):
                    with self.assertRaises(api.WindowError) as rejected:
                        studio.send_input(target, action, **kwargs)
                    self.assertEqual(rejected.exception.code, expected)
                with patch.object(api._script_worker, "is_managed", return_value=True):
                    with self.assertRaisesRegex(api.WindowError, "dispatcher broker"):
                        studio.send_input(target, action, confirm=True)
                platform.Listener.assert_not_called()
                platform.Listener.side_effect = OSError
                with self.assertRaisesRegex(api.WindowError, "Exclusive input"):
                    studio.send_input(target, action, confirm=True)
                platform.Listener.side_effect = None
                for _ in range(2):
                    studio.send_input(target, action, confirm=True, timeout=1)
                factories["InputQueue"].assert_called_once()
                command = queue.submit.call_args.args[0]
                self.assertEqual(
                    (command.owner, command.window, command.action), (studio.owner, target, action)
                )
                self.assertEqual(queue.submit.call_args.kwargs, {"timeout": 1})
                self.assertEqual(queue.submit.return_value.result.call_count, 2)
                for title, matches in (
                    ("", ()),
                    ("Missing", ()),
                    ("Fixture", (candidate, candidate)),
                ):
                    windows.find_windows.return_value = matches
                    with self.assertRaises(api.WindowError):
                        studio.select_window(title)
            studio.close()
            with self.assertRaisesRegex(api.WindowError, "closed"):
                studio.send_input(target, action, confirm=True)
            self.assertEqual(
                [call[0] for call in owner_exit.mock_calls], ["input", "lease", "frames", "windows"]
            )

    def test_failed_initialization_closes_window_manager(self):
        with (
            patch.object(api, "WindowManager") as windows,
            patch.object(api, "CaptureService", side_effect=ValueError("bad method")),
            self.assertRaisesRegex(ValueError, "bad method"),
        ):
            api.Studio()
        windows.return_value.__exit__.assert_called_once()


@unittest.skipUnless(
    sys.platform == "win32" and os.getenv("API01_LIVE") == "1",
    "requires an interactive Windows desktop, local Tesseract and API01_LIVE=1",
)
class WindowsPublicApiTests(unittest.TestCase):
    def test_public_api_and_cli_on_own_window(self):
        import ctypes
        import faulthandler
        import tkinter as tk

        faulthandler.dump_traceback_later(90, exit=True)
        self.addCleanup(faulthandler.cancel_dump_traceback_later)
        executable = os.getenv("OCR01_TESSERACT")
        tessdata = os.getenv("OCR01_TESSDATA")
        root = tk.Tk()
        try:
            title = f"AutoPilot API-01 fixture {uuid4()}"
            root.title(title)
            root.geometry("480x180+125+100")
            root.attributes("-topmost", True)
            canvas = tk.Canvas(root, bg="white", highlightthickness=0, height=150)
            canvas.pack(fill="both", expand=True)
            canvas.create_text(
                24, 20, text="4257", fill="black", font=("Segoe UI", 40), anchor="nw"
            )
            canvas.create_rectangle(360, 28, 404, 64, fill="#ff0000", outline="")
            entry = tk.Entry(root)
            entry.pack(fill="x")
            cli_keys = []
            entry.bind("<KeyPress-F6>", lambda event: cli_keys.append(event.keysym))
            root.update()
            entry.focus_force()
            root.update()
            ctypes.WinDLL("dwmapi").DwmFlush()
            args = ("--title", title, "--pid", str(os.getpid()))
            capture_args = (*args, "--client-only", "--method", "wgc")
            adapter = api.TesseractOcr(
                Path(executable) if executable else None, Path(tessdata) if tessdata else None
            )
            with api.Studio(capture_method=api.CaptureMethod.WGC, ocr_adapter=adapter) as studio:
                target = studio.select_window(title, pid=os.getpid())
                reference = studio.capture(window=target, client_only=True)
                self.assertIsInstance(
                    studio.pixels.find_color(studio.owner, reference, (255, 0, 0)), api.Point
                )
                area = api.Rect(
                    10,
                    4,
                    230,
                    94,
                    api.CoordinateSpace(api.CoordinateOrigin.FRAME, reference.frame_id),
                )
                reading = studio.ocr.recognize_number(
                    studio.owner,
                    reference,
                    "en-US",
                    options=api.OcrOptions(area=area, mode=api.OcrMode.LINE),
                )
                self.assertEqual(reading.number.value, 4257)
                user = ctypes.WinDLL("user32")
                user.SetForegroundWindow.argtypes = [ctypes.c_void_p]
                user.GetForegroundWindow.restype = ctypes.c_void_p
                user.SetForegroundWindow(target.handle)
                deadline = time.monotonic() + 55
                while user.GetForegroundWindow() != target.handle and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.02)
                self.assertEqual(user.GetForegroundWindow(), target.handle)
                entry.focus_force()
                root.update()
                studio.send_input(target, api.TextInput("A"), confirm=True)
                root.update()
                self.assertEqual(entry.get(), "A")
                with api.Studio() as second:
                    same = second.select_window(title, pid=os.getpid())
                    with self.assertRaisesRegex(api.WindowError, "Exclusive input"):
                        second.send_input(same, api.TextInput("X"), confirm=True)
                entry.delete(0, "end")
                root.update()
            invoke = PublicApiTests.invoke
            with TemporaryDirectory() as directory:
                image = Path(directory) / "fixture.png"
                code, result, error = invoke(self, "capture", *capture_args, "--output", str(image))
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(result["frame"]["source"], "wgc:window")
                self.assertTrue(image.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
                code, result, error = invoke(
                    self, "vision", *capture_args, "--color", "255", "0", "0"
                )
                self.assertEqual((code, error), (0, ""))
                self.assertGreater(result["x"], 0)
                ocr_args = []
                if executable:
                    ocr_args += ["--executable", executable]
                if tessdata:
                    ocr_args += ["--tessdata", tessdata]
                code, result, error = invoke(
                    self,
                    "ocr",
                    *capture_args,
                    *ocr_args,
                    "--line",
                    "--locale",
                    "en-US",
                    "--area",
                    str(reference.bounds.left + 10),
                    str(reference.bounds.top + 4),
                    "230",
                    "94",
                )
                self.assertEqual((code, error, result["number"]["value"]), (0, "", 4257))
                code, result, error = invoke(self, "example", "window", *args)
                self.assertEqual((code, error), (0, ""))
                self.assertGreater(result["width"], 0)
                code, result, error = invoke(self, "windows", *args)
                self.assertEqual((code, error, result[0]["title"]), (0, "", title))
                code, result, error = invoke(self, "input", *args, "--key", "F6", "--confirm-input")
                self.assertEqual((code, error, result["status"]), (0, "", "ok"))
                root.update()
                self.assertEqual(cli_keys, ["F6"])
            # Module entry point uses the same parser without a GUI of its own.
            response = subprocess.run(
                [sys.executable, "-B", "-m", "autopilot_studio", "example", "basics"],
                capture_output=True,
                check=True,
                timeout=10,
            )
            self.assertEqual(json.loads(response.stdout)["percentage"], "25.00")
        finally:
            root.destroy()

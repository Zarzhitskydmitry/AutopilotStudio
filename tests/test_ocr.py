import os
import struct
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch
from uuid import uuid4

from autopilot_studio import ocr
from autopilot_studio.capture import CaptureError, CaptureMethod, CaptureService
from autopilot_studio.contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    InstanceId,
    Rect,
)
from autopilot_studio.ocr import OcrMode, OcrOptions, OcrService, TesseractOcr, WindowsOcr
from autopilot_studio.pixels import _Operation
from autopilot_studio.windows import WindowManager

HEADER = b"level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
SCREEN = CoordinateSpace(CoordinateOrigin.SCREEN)


class OcrAdapterTests(unittest.TestCase):
    def setUp(self):
        self.owner = InstanceId(uuid4())
        self.backend = Mock()
        self.backend.name = "ocr-fixture"
        self.backend.desktop.return_value = Rect(-30, 40, 40, 30, SCREEN)
        self.backend.grab.return_value = b"\x80\x40\x20\xff" * 1200
        self.captures = self.enterContext(CaptureService(Mock(), self.backend))
        self.ref = self.captures.capture(self.owner)
        self.space = CoordinateSpace(CoordinateOrigin.FRAME, self.ref.frame_id)
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.executable = directory / "tesseract.exe"
        self.executable.touch()
        self.data = directory / "tessdata"
        self.data.mkdir()
        self.engine = TesseractOcr(self.executable, self.data)
        self.service = OcrService(self.captures, self.engine)

    def test_tesseract_modes_languages_confidence_line_boxes_and_crop(self):
        tsv = (
            HEADER
            + (
                "4\t1\t1\t1\t1\t0\t1\t2\t14\t4\t-1\t\n"
                "5\t1\t1\t1\t1\t1\t1\t2\t5\t4\t95.20\tHELLO\n"
                "5\t1\t1\t1\t1\t2\t8\t3\t7\t3\t84.80\tМИР\n"
                "5\t1\t1\t1\t2\t1\t2\t10\t4\t5\t-1\t0\n"
            ).encode()
        )
        with patch(
            "autopilot_studio.ocr._run",
            side_effect=[(0, b"List of available languages (2):\neng\nrus\n"), (0, tsv)],
        ) as run:
            result = self.service.recognize(
                self.owner,
                self.ref,
                OcrOptions(
                    languages=("eng", "rus"),
                    area=Rect(4, 5, 28, 20, self.space),
                ),
            )
        self.assertEqual(
            (result.engine, result.text, result.number), ("tesseract", "HELLO МИР\n0", None)
        )
        self.assertEqual(result.spans[0].area, Rect(5, 7, 5, 4, self.space))
        self.assertAlmostEqual(result.spans[0].confidence, 0.952)
        self.assertIsNone(result.spans[-1].confidence)
        self.assertEqual(result.lines[0].area, Rect(5, 7, 14, 4, self.space))
        self.assertAlmostEqual(result.lines[0].confidence, 0.9)
        argv, bitmap, _ = run.call_args.args
        self.assertEqual(argv[1:7], ("stdin", "stdout", "-l", "eng+rus", "--psm", "6"))
        self.assertEqual(argv[-2:], ("-c", "tessedit_create_tsv=1"))
        self.assertEqual(struct.unpack_from("<ii", bitmap, 18), (28, -20))
        self.assertEqual(bitmap[54:57], b"\x80\x40\x20")

    def test_digits_and_language_errors_and_empty_output(self):
        with patch(
            "autopilot_studio.ocr._run",
            side_effect=[(0, b"List of available languages (1):\neng\n"), (0, HEADER)],
        ) as run:
            result = self.service.recognize(
                self.owner, self.ref, OcrOptions(mode=OcrMode.LINE, digits_only=True)
            )
        self.assertEqual((result.text, result.spans, result.lines), ("", (), ()))
        self.assertIn("tessedit_char_whitelist=0123456789", run.call_args.args[0])
        self.assertIn("7", run.call_args.args[0])
        with patch(
            "autopilot_studio.ocr._run",
            return_value=(0, b"List of available languages (1):\neng\n"),
        ) as run:
            with self.assertRaises(CaptureError) as missing:
                self.service.recognize(self.owner, self.ref, OcrOptions(languages=("rus",)))
        self.assertEqual(missing.exception.code, ErrorCode.UNSUPPORTED)
        run.assert_called_once()

    def test_missing_engine_or_cancel_or_foreign_frame_never_launches(self):
        service = OcrService(self.captures, TesseractOcr(self.executable.with_name("missing.exe")))
        cancelled = Event()
        cancelled.set()
        with patch("autopilot_studio.ocr._run") as run:
            for operation, owner, options, code in (
                (service, self.owner, OcrOptions(), ErrorCode.UNSUPPORTED),
                (self.service, self.owner, OcrOptions(cancel=cancelled), ErrorCode.CANCELLED),
                (self.service, InstanceId(uuid4()), OcrOptions(), ErrorCode.ACCESS_DENIED),
                (
                    self.service,
                    self.owner,
                    OcrOptions(languages=("../x",)),
                    ErrorCode.INVALID_REQUEST,
                ),
            ):
                with self.subTest(code=code), self.assertRaises(CaptureError) as failure:
                    operation.recognize(owner, self.ref, options)
                self.assertEqual(failure.exception.code, code)
            run.assert_not_called()

    def test_malformed_tsv_rejected_and_windows_adapter_uses_same_result_contract(self):
        tsv = HEADER + b"5\t1\t1\t1\t1\t1\t1\t2\t5\t4\t-1\tHELLO\n"
        if sys.platform == "win32":
            with patch("autopilot_studio.ocr._run", return_value=(0, tsv)) as run:
                result = OcrService(self.captures, WindowsOcr()).recognize(self.owner, self.ref)
            self.assertEqual(
                (result.text, result.engine, result.lines[0].confidence),
                ("HELLO", "windows-ocr", None),
            )
            self.assertEqual(run.call_args.kwargs["env"]["AUTOPILOT_OCR_LANGUAGE"], "en-US")
        for data in (
            b"not tsv",
            b"\xff",
            HEADER + b"5\tinvalid\n",
            HEADER + b"5\t1\t1\t1\t1\t1\t99\t2\t5\t4\t87\tA\n",
            HEADER + b"5\t1\t1\t1\t1\t1\t1\t2\t5\t4\tnan\tA\n",
        ):
            with patch(
                "autopilot_studio.ocr._run",
                side_effect=[(0, b"List of available languages (1):\neng\n"), (0, data)],
            ):
                with self.assertRaises(CaptureError) as invalid:
                    self.service.recognize(self.owner, self.ref)
            self.assertEqual(invalid.exception.code, ErrorCode.TARGET_UNAVAILABLE)

    def test_tesseract_discovery_errors_and_limits(self):
        executable = self.executable.with_name(
            "tesseract" if sys.platform != "win32" else "tesseract.exe"
        )
        executable.touch()
        with patch.object(ocr.os, "get_exec_path", return_value=[".", str(executable.parent)]):
            self.assertEqual(ocr._tesseract_path(None), str(executable))
        if sys.platform == "win32":
            installed = executable.parent / "Tesseract-OCR" / "tesseract.exe"
            installed.parent.mkdir()
            installed.touch()
            with (
                patch.object(ocr.os, "get_exec_path", return_value=[]),
                patch.dict(os.environ, ProgramFiles=str(executable.parent)),
            ):
                self.assertEqual(ocr._tesseract_path(None), str(installed))
        with self.assertRaises(CaptureError) as invalid:
            self.service.recognize(
                self.owner, self.ref, OcrOptions(digits_only=True, whitelist="1")
            )
        self.assertEqual(invalid.exception.code, ErrorCode.INVALID_REQUEST)
        with self.assertRaises(CaptureError) as missing_data:
            OcrService(
                self.captures, TesseractOcr(self.executable, self.data / "missing")
            ).recognize(self.owner, self.ref)
        self.assertEqual(missing_data.exception.code, ErrorCode.UNSUPPORTED)
        for replies in ([(1, b"")], [(0, b"List of available languages (1):\neng\n"), (1, b"")]):
            with (
                patch.object(ocr, "_run", side_effect=replies),
                self.assertRaises(CaptureError) as failed,
            ):
                self.service.recognize(self.owner, self.ref)
            self.assertEqual(failed.exception.code, ErrorCode.TARGET_UNAVAILABLE)
        with patch.object(ocr, "_MAX_PIXELS", 8), self.assertRaises(CaptureError) as oversized:
            self.service.recognize(self.owner, self.ref)
        self.assertEqual(oversized.exception.code, ErrorCode.FRAME_MEMORY_LIMIT)
        with (
            patch.object(ocr, "_MAX_OUTPUT", 8),
            self.assertRaises(CaptureError) as oversize_output,
        ):
            ocr._decode(b"x" * 9)
        self.assertEqual(oversize_output.exception.code, ErrorCode.FRAME_MEMORY_LIMIT)

    def test_windows_capabilities_report_limits_instead_of_changing_the_request(self):
        service = OcrService(self.captures, WindowsOcr())
        with patch.object(ocr.sys, "platform", "win32"):
            for options in (
                OcrOptions(digits_only=True),
                OcrOptions(languages=("eng", "rus")),
                OcrOptions(languages=("deu",)),
            ):
                with (
                    patch.object(ocr, "_run") as run,
                    self.assertRaises(CaptureError) as unsupported,
                ):
                    service.recognize(self.owner, self.ref, options)
                self.assertEqual(unsupported.exception.code, ErrorCode.UNSUPPORTED)
                run.assert_not_called()
            for exit_status, code in (
                (20, ErrorCode.UNSUPPORTED),
                (21, ErrorCode.INVALID_REQUEST),
                (1, ErrorCode.TARGET_UNAVAILABLE),
            ):
                with (
                    patch.object(ocr, "_run", return_value=(exit_status, b"")),
                    self.assertRaises(CaptureError) as failed,
                ):
                    service.recognize(self.owner, self.ref)
                self.assertEqual(failed.exception.code, code)
            tsv = (
                HEADER
                + b"\n5\t1\t1\t1\t1\t1\t1\t2\t5\t4\t-1\tA\n5\t1\t1\t1\t2\t1\t1\t12\t5\t4\t-1\tB\n"
            )
            with (
                patch.object(ocr, "_run", return_value=(0, tsv)),
                self.assertRaises(CaptureError) as multiline,
            ):
                service.recognize(self.owner, self.ref, OcrOptions(mode=OcrMode.LINE))
            self.assertEqual(multiline.exception.code, ErrorCode.INVALID_REQUEST)
        with (
            patch.object(ocr.sys, "platform", "linux"),
            self.assertRaises(CaptureError) as platform,
        ):
            service.recognize(self.owner, self.ref)
        self.assertEqual(platform.exception.code, ErrorCode.UNSUPPORTED)


class OcrProcessTests(unittest.TestCase):
    def test_binary_stdin_and_stdout(self):
        args = (
            sys.executable,
            "-I",
            "-B",
            "-c",
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())",
        )
        self.assertEqual(ocr._run(args, b"\x00\xff", _Operation(2, None)), (0, b"\x00\xff"))

    def test_terminates_process_on_cancellation_and_deadline(self):
        for code in (ErrorCode.CANCELLED, ErrorCode.EXECUTION_TIMEOUT):
            event = Event()
            operation = _Operation(1, event)
            process = Mock()
            process.__enter__ = Mock(return_value=process)
            process.__exit__ = Mock(return_value=False)
            process.poll.return_value = None

            def wait(*args, **kwargs):
                if not kwargs:
                    return b"", None
                if code == ErrorCode.CANCELLED:
                    event.set()
                else:
                    operation.deadline = 0
                raise subprocess.TimeoutExpired("fixture", 0.05)

            process.communicate.side_effect = wait
            with (
                self.subTest(code=code),
                patch.object(ocr.subprocess, "Popen", return_value=process),
                self.assertRaises(CaptureError) as stopped,
            ):
                ocr._run(("fixture",), b"data", operation)
            self.assertEqual(stopped.exception.code, code)
            process.kill.assert_called_once()
            self.assertEqual(process.communicate.call_count, 2)

    def test_start_failure_and_pipe_failure(self):
        for error, code in (
            (FileNotFoundError(), ErrorCode.UNSUPPORTED),
            (PermissionError(), ErrorCode.ACCESS_DENIED),
            (OSError(), ErrorCode.TARGET_UNAVAILABLE),
        ):
            with (
                patch.object(ocr.subprocess, "Popen", side_effect=error),
                self.assertRaises(CaptureError) as failed,
            ):
                ocr._run(("fixture",), b"", _Operation(1, None))
            self.assertEqual(failed.exception.code, code)
        process = Mock()
        process.__enter__ = Mock(return_value=process)
        process.__exit__ = Mock(return_value=False)
        process.poll.return_value = 1
        process.communicate.side_effect = OSError()
        with (
            patch.object(ocr.subprocess, "Popen", return_value=process),
            self.assertRaises(CaptureError) as pipe,
        ):
            ocr._run(("fixture",), b"", _Operation(1, None))
        self.assertEqual(pipe.exception.code, ErrorCode.TARGET_UNAVAILABLE)


@unittest.skipUnless(
    sys.platform == "win32" and os.getenv("OCR01_LIVE") == "1",
    "requires an interactive desktop, local engines and explicit OCR01_LIVE=1",
)
class WindowsOcrTests(unittest.TestCase):
    def test_recognize_english_russian_and_zero_from_real_window(self):
        import ctypes as c
        import tkinter as tk

        root = tk.Tk()
        self.addCleanup(root.destroy)
        title = f"AutoPilot OCR-01 fixture {uuid4()}"
        root.title(title)
        root.geometry("560x260+160+120")
        root.attributes("-topmost", True)
        canvas = tk.Canvas(root, bg="white", highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        for y, line in (
            (15, "HELLO WORLD"),
            (68, "SECOND LINE"),
            (137, "Привет, русский текст"),
        ):
            canvas.create_text(
                24, y, text=line, fill="black", font=("Segoe UI", 26, "bold"), anchor="nw"
            )
        for x, digits in ((24, "0"), (160, "1209")):
            canvas.create_text(
                x, 199, text=digits, fill="black", font=("Segoe UI", 26, "bold"), anchor="nw"
            )
        root.update()
        c.WinDLL("dwmapi").DwmFlush()

        tesseract = os.getenv("OCR01_TESSERACT")
        tessdata = os.getenv("OCR01_TESSDATA")
        owner = InstanceId(uuid4())
        with (
            WindowManager() as windows,
            CaptureService(windows, method=CaptureMethod.WGC, ttl=30) as captures,
        ):
            window = windows.select(windows.find_windows(title=title, pid=os.getpid())[0])
            ref = captures.capture(owner, window=window, client_only=True, timeout=3)
            space = CoordinateSpace(CoordinateOrigin.FRAME, ref.frame_id)
            service = OcrService(
                captures,
                TesseractOcr(
                    Path(tesseract) if tesseract else None, Path(tessdata) if tessdata else None
                ),
            )
            inputs = (
                (OcrOptions(area=Rect(0, 0, 540, 125, space)), "HELLO WORLD\nSECOND LINE"),
                (
                    OcrOptions(("rus",), OcrMode.LINE, Rect(0, 123, 540, 66, space)),
                    "Привет, русский текст",
                ),
                (
                    OcrOptions(
                        mode=OcrMode.LINE, area=Rect(0, 190, 115, 68, space), digits_only=True
                    ),
                    "0",
                ),
                (
                    OcrOptions(
                        mode=OcrMode.LINE, area=Rect(127, 190, 300, 68, space), digits_only=True
                    ),
                    "1209",
                ),
            )
            for options, expected in inputs:
                with self.subTest(expected=expected):
                    result = service.recognize(owner, ref, options)
                    self.assertEqual(result.text, expected)
                    self.assertTrue(all(word.confidence > 0.5 for word in result.spans))
                    self.assertTrue(
                        all(
                            word.area.space == space and word.area.top >= options.area.top
                            for word in result.spans
                        )
                    )
            mixed = service.recognize(
                owner, ref, OcrOptions(languages=("eng", "rus"), area=Rect(0, 0, 540, 189, space))
            )
            self.assertEqual(mixed.text, "HELLO WORLD\nSECOND LINE\nПривет, русский текст")
            with self.assertRaises(CaptureError) as unavailable:
                service.recognize(owner, ref, OcrOptions(languages=("zzz",)))
            self.assertEqual(unavailable.exception.code, ErrorCode.UNSUPPORTED)
            win_service = OcrService(captures, WindowsOcr())
            for options, expected in inputs[:2]:
                result = win_service.recognize(owner, ref, options)
                self.assertEqual(result.text.casefold(), expected.casefold())
                self.assertTrue(all(word.confidence is None for word in result.spans))
            print(
                "OCR-01 WGC: English block, Russian line, digits including zero, Windows OCR RU/EN"
            )

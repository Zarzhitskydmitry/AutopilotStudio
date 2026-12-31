import ctypes
import os
import sys
import unittest
from dataclasses import replace
from decimal import Decimal, localcontext
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from autopilot_studio.capture import CaptureError, CaptureMethod, CaptureService
from autopilot_studio.contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    InstanceId,
    LowConfidence,
    NoMatch,
    OcrResult,
    OcrSpan,
    Rect,
)
from autopilot_studio.ocr import LocalOcr, OcrMode, OcrOptions, OcrService, TesseractOcr, WindowsOcr
from autopilot_studio.ocr_numbers import NumberKind, extract_number, find_phrase, parse_number
from autopilot_studio.pixels import FilterOptions
from autopilot_studio.windows import WindowManager


class LocalizedNumberTests(unittest.TestCase):
    def test_exact_localized_values_and_currency(self):
        examples = (
            ("ru-RU", "0", NumberKind.INTEGER, 0, None),
            ("ru-RU", "−1\u202f234,50 ₽", NumberKind.CURRENCY, Decimal("-1234.50"), "RUB"),
            ("ru-RU", "1\u00a0234,50 руб.", NumberKind.CURRENCY, Decimal("1234.50"), "RUB"),
            ("ru-RU", "0,05 %", NumberKind.PERCENT, Decimal("0.0005"), None),
            ("ru-RU", "1,234", NumberKind.DECIMAL, Decimal("1.234"), None),
            ("en-US", "1,234", NumberKind.INTEGER, 1234, None),
            ("en-US", "($1,234.50)", NumberKind.CURRENCY, Decimal("-1234.50"), "USD"),
            ("en-US", "−12.5%", NumberKind.PERCENT, Decimal("-0.125"), None),
            ("en-GB", "£-12.40", NumberKind.CURRENCY, Decimal("-12.40"), "GBP"),
            ("en-GB", "+.5 EUR", NumberKind.CURRENCY, Decimal(".5"), "EUR"),
        )
        for locale, text, kind, expected, currency in examples:
            with self.subTest(locale=locale, text=text):
                result = parse_number(text, locale)
                self.assertEqual(
                    (result.kind, result.value, result.currency), (kind, expected, currency)
                )
                self.assertIs(type(result.value), type(expected))
        with localcontext() as context:
            context.prec = 2
            self.assertEqual(
                parse_number("123456789.12345%", "en-US").value, Decimal("1234567.8912345")
            )

    def test_refuses_ambiguous_or_malformed_input_and_wrong_units(self):
        for locale, text in (
            ("en-US", "12,34"),
            ("ru-RU", "1.234,56"),
            ("en-US", "1 234.5"),
            ("ru-RU", "12 34,50"),
            ("en-US", "1,234.56.7"),
            ("en-US", "1e3"),
            ("en-US", "NaN"),
            ("en-US", "1O.OO"),
            ("en-US", "42 and 43"),
            ("en-US", "USD 12 EUR"),
            ("en-US", "$25%"),
            ("en-GB", "$1.00"),
            ("ru-RU", "(-12,10 ₽)"),
            ("en-US", "++12"),
            ("en-US", "1\n234"),
            ("en-US", "١٢"),
            ("en-US", "9" * 257),
        ):
            with self.subTest(text=text), self.assertRaises(CaptureError) as failure:
                parse_number(text, locale)
            self.assertEqual(failure.exception.code, ErrorCode.INVALID_REQUEST)
        with self.assertRaises(CaptureError) as locale:
            parse_number("1,234", "auto")
        self.assertEqual(locale.exception.code, ErrorCode.UNSUPPORTED)
        with self.assertRaises(CaptureError):
            parse_number("12.5", "en-US", expected=NumberKind.PERCENT)

    def test_ocr_evidence_label_phrase_and_minimum_word_confidence(self):
        space = CoordinateSpace(CoordinateOrigin.FRAME, uuid4())
        line = OcrSpan("Итого к оплате: 1 234,50 ₽", Rect(2, 4, 82, 10, space), 0.96)
        words = tuple(
            OcrSpan(word, Rect(2 + index * 14, 4, 12, 10, space), score)
            for index, (word, score) in enumerate(
                zip(
                    ("Итого", "к", "оплате:", "1", "234,50", "₽"),
                    (0.99, 0.98, 0.97, 0.98, 0.92, 0.99),
                    strict=True,
                )
            )
        )
        result = OcrResult(line.text, "fixture", words, lines=(line,))
        read = extract_number(result, "ru-RU", label="ИТОГО К ОПЛАТЕ", expected=NumberKind.CURRENCY)
        self.assertEqual(
            (read.number.value, read.text, read.confidence),
            (Decimal("1234.50"), "1 234,50 ₽", 0.92),
        )
        self.assertEqual(read.area, Rect(44, 4, 40, 10, space))
        self.assertEqual(find_phrase(result, "к оплате")[0].area, Rect(16, 4, 26, 10, space))
        self.assertEqual(find_phrase(result, "оплат"), ())
        self.assertIsInstance(extract_number(result, "ru-RU", label="Итого"), NoMatch)
        low = replace(result, spans=(*words[:-2], replace(words[-2], confidence=0.50), words[-1]))
        self.assertEqual(extract_number(low, "ru-RU", label="Итого к оплате"), LowConfidence(0.50))
        unknown = replace(result, spans=tuple(replace(w, confidence=None) for w in words))
        self.assertEqual(extract_number(unknown, "ru-RU", label="Итого к оплате"), LowConfidence())
        read = extract_number(unknown, "ru-RU", label="Итого к оплате", min_confidence=None)
        self.assertEqual(read.number.currency, "RUB")
        with self.assertRaises(CaptureError):
            extract_number(replace(result, lines=(line, line)), "ru-RU", label="Итого к оплате")

    def test_absence_legacy_words_invalid_confidence_and_unexpected_unit(self):
        self.assertIsInstance(extract_number(OcrResult("", "fixture", ()), "ru-RU"), NoMatch)
        space = CoordinateSpace(CoordinateOrigin.FRAME, uuid4())
        area = Rect(0, 0, 10, 10, space)
        word = OcrSpan("0", area, 0.9)
        old = OcrResult("0", "fixture", (word,))
        self.assertEqual(extract_number(old, "ru-RU").number.value, 0)
        self.assertEqual(find_phrase(old, "0"), (word,))
        self.assertEqual(find_phrase(replace(old, text="0\n0"), "0"), ())
        invalid = replace(old, spans=(replace(word, confidence=float("nan")),))
        self.assertEqual(extract_number(invalid, "ru-RU"), LowConfidence())
        for kwargs in ({"min_confidence": 2}, {"label": ""}, {"expected": NumberKind.PERCENT}):
            with self.subTest(kwargs=kwargs), self.assertRaises(CaptureError) as error:
                extract_number(old, "ru-RU", **kwargs)
            self.assertEqual(error.exception.code, ErrorCode.INVALID_REQUEST)
        with self.assertRaises(CaptureError):
            find_phrase(old, "!")
        self.assertEqual(parse_number("− 12,5%", "ru-RU").value, Decimal("-0.125"))


class IntegratedOcrNumberTests(unittest.TestCase):
    def test_preprocessing_maps_boxes_and_model_is_explicit(self):
        owner = InstanceId(uuid4())
        backend = Mock()
        backend.name = "ocr-fixture"
        backend.desktop.return_value = Rect(0, 0, 8, 8, CoordinateSpace(CoordinateOrigin.SCREEN))
        backend.grab.return_value = bytes((0, 0, 255, 255)) * 64
        header = b"level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        tsv = header + b"5\t1\t1\t1\t1\t1\t1\t3\t5\t5\t94\t0\n"
        with CaptureService(Mock(), backend) as captures:
            ref = captures.capture(owner)
            space = CoordinateSpace(CoordinateOrigin.FRAME, ref.frame_id)
            settings = OcrOptions(
                languages=("my_font",),
                area=Rect(2, 2, 4, 4, space),
                preprocessing=FilterOptions(scale=2, grayscale=True),
            )
            service = OcrService(captures, TesseractOcr())
            with (
                patch("autopilot_studio.ocr._tesseract_path", return_value="fixture.exe"),
                patch(
                    "autopilot_studio.ocr._run",
                    side_effect=[(0, b"List of languages:\nmy_font\n"), (0, tsv)],
                ) as run,
            ):
                value = service.recognize_number(owner, ref, "en-US", options=settings)
            self.assertEqual((value.number.value, value.area), (0, Rect(2, 3, 3, 3, space)))
            self.assertIn("my_font", run.call_args.args[0])
            self.assertEqual(run.call_args.args[1][54:57], b"MMM")
            self.assertEqual(captures.pixels(owner, ref), backend.grab.return_value)
            mismatched = replace(
                settings, preprocessing=FilterOptions(area=Rect(1, 1, 4, 4, space))
            )
            with self.assertRaises(CaptureError) as failure:
                service.recognize(owner, ref, mismatched)
            self.assertEqual(failure.exception.code, ErrorCode.INVALID_REQUEST)

    def test_explicit_local_fallback_only_for_unsupported_capabilities(self):
        owner = InstanceId(uuid4())
        backend = Mock()
        backend.name = "fixture"
        backend.desktop.return_value = Rect(0, 0, 1, 1, CoordinateSpace(CoordinateOrigin.SCREEN))
        backend.grab.return_value = bytes(4)
        earlier, later = WindowsOcr(), TesseractOcr()
        expected = OcrResult("0", "tesseract", ())
        with CaptureService(Mock(), backend) as captures:
            ref = captures.capture(owner)
            service = OcrService(captures, LocalOcr((earlier, later)))
            with (
                patch.object(
                    earlier,
                    "recognize",
                    side_effect=CaptureError(ErrorCode.UNSUPPORTED, "no model"),
                ),
                patch.object(later, "recognize", return_value=expected) as allowed,
            ):
                self.assertIs(service.recognize(owner, ref), expected)
                allowed.assert_called_once()
            with (
                patch.object(
                    earlier,
                    "recognize",
                    side_effect=CaptureError(ErrorCode.ACCESS_DENIED, "denied"),
                ),
                patch.object(later, "recognize") as forbidden,
                self.assertRaises(CaptureError) as failure,
            ):
                service.recognize(owner, ref)
            self.assertEqual(failure.exception.code, ErrorCode.ACCESS_DENIED)
            forbidden.assert_not_called()
        for candidates in ((), (Mock(),)):
            with self.subTest(candidates=candidates), self.assertRaises(ValueError):
                LocalOcr(candidates)


@unittest.skipUnless(
    sys.platform == "win32" and os.getenv("OCR02_LIVE") == "1",
    "requires an interactive desktop, local Tesseract and explicit OCR02_LIVE=1",
)
class WindowsLocalizedNumberTests(unittest.TestCase):
    def test_numeric_golden_images_through_wgc_tesseract_and_decimal(self):
        import tkinter as tk

        root = tk.Tk()
        self.addCleanup(root.destroy)
        title = f"AutoPilot OCR-02 fixture {uuid4()}"
        root.title(title)
        root.geometry("660x320+160+120")
        root.attributes("-topmost", True)
        canvas = tk.Canvas(root, bg="white", highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        fixtures = (
            ("0", "eng", "en-US", 0, NumberKind.INTEGER, None),
            ("-12,50%", "rus", "ru-RU", Decimal("-0.125"), NumberKind.PERCENT, None),
            ("1 234,50 руб.", "rus", "ru-RU", Decimal("1234.50"), NumberKind.CURRENCY, "RUB"),
            ("USD 2,000.25", "eng", "en-US", Decimal("2000.25"), NumberKind.CURRENCY, "USD"),
        )
        for index, (text, *_) in enumerate(fixtures):
            canvas.create_text(
                24,
                index * 78 + 12,
                text=text,
                fill="black",
                font=("Segoe UI", 26, "bold"),
                anchor="nw",
            )
        root.update()
        ctypes.WinDLL("dwmapi").DwmFlush()
        executable, data = os.getenv("OCR01_TESSERACT"), os.getenv("OCR01_TESSDATA")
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
                    Path(executable) if executable else None, Path(data) if data else None
                ),
            )
            numbers = []
            for index, (text, language, locale, value, kind, currency) in enumerate(fixtures):
                area = Rect(0, index * 78, 650, 77, space)
                options = OcrOptions(
                    (language,),
                    OcrMode.LINE,
                    area,
                    preprocessing=FilterOptions(scale=1.5, grayscale=True, contrast=1.2),
                )
                with self.subTest(text=text):
                    read = service.recognize_number(
                        owner, ref, locale, options=options, expected=kind
                    )
                    self.assertEqual((read.number.value, read.number.currency), (value, currency))
                    self.assertEqual(read.area.space, space)
                    self.assertTrue(read.area.top >= area.top)
                    numbers.append(read.number.value)
            self.assertEqual(numbers[2] + Decimal("200.50"), Decimal("1435.00"))
            self.assertEqual(numbers[1] * Decimal("200"), Decimal("-25"))
            print("OCR-02 WGC: zero, negative percent, RUB and USD values")

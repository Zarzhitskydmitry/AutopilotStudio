import os
import struct
import sys
import time
import unittest
from contextlib import nullcontext
from dataclasses import replace
from threading import Event
from unittest.mock import Mock, patch
from uuid import uuid4

from autopilot_studio import vision
from autopilot_studio._bmp import BitmapError, decode_bmp
from autopilot_studio.capture import CaptureService
from autopilot_studio.contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    Frame,
    FrameDescriptor,
    InstanceId,
    LowConfidence,
    NoMatch,
    OperationError,
    Rect,
)
from autopilot_studio.vision import SearchOptions, Template, TemplateMatcher
from autopilot_studio.windows import WindowManager

SCREEN = CoordinateSpace(CoordinateOrigin.SCREEN)
BLACK, RED, GREEN, BLUE = ((0, 0, 0), (0, 0, 255), (0, 255, 0), (255, 0, 0))


def bmp(rows, *, top_down=False, alpha=False):
    width, height = len(rows[0]), len(rows)
    bits, dib_size, compression = (32, 108, 3) if alpha else (24, 40, 0)
    padding = b"\0" * (-(width * bits // 8) % 4)
    pixels = b"".join(
        b"".join(bytes(pixel) for pixel in row) + padding
        for row in (rows if top_down else rows[::-1])
    )
    dib = struct.pack(
        "<IiiHHIIiiII",
        dib_size,
        width,
        -height if top_down else height,
        1,
        bits,
        compression,
        len(pixels),
        0,
        0,
        0,
        0,
    )
    if alpha:
        dib += struct.pack("<IIII", 0xFF0000, 0xFF00, 0xFF, 0xFF000000) + bytes(52)
    start = 14 + dib_size
    return struct.pack("<2sIII", b"BM", start + len(pixels), 0, start) + dib + pixels


def bmp_raw(width, height, depth, pixels, *, extra=b"", colors=0, compression=0):
    dib = struct.pack(
        "<IiiHHIIiiII",
        40,
        width,
        height,
        1,
        depth,
        compression,
        len(pixels),
        0,
        0,
        colors,
        0,
    )
    start = 54 + len(extra)
    return struct.pack("<2sIII", b"BM", start + len(pixels), 0, start) + dib + extra + pixels


class BitmapTests(unittest.TestCase):
    def test_indexed_rgb_and_explicit_channels(self):
        palette = bytes((*RED, 0, *BLUE, 0))
        red_blue = bytes((*RED, 255, *BLUE, 255))
        cases = (
            bmp_raw(2, 1, 1, b"\x40\0\0\0", extra=palette),
            bmp_raw(2, 1, 4, b"\x01\0\0\0", extra=palette, colors=2),
            bmp_raw(2, 1, 8, b"\0\x01\0\0", extra=palette, colors=2),
            bmp_raw(2, 1, 16, struct.pack("<HH", 0x7C00, 0x1F)),
            bmp_raw(
                2,
                1,
                16,
                struct.pack("<HH", 0xF800, 0x1F),
                extra=struct.pack("<III", 0xF800, 0x7E0, 0x1F),
                compression=3,
            ),
            bmp_raw(2, -1, 32, bytes((*RED, 0, *BLUE, 127))),
        )
        for data in cases:
            with self.subTest(depth=data[28]):
                self.assertEqual(decode_bmp(data, Mock()), (2, 1, red_blue))

    def test_rejects_bad_geometry_palette_and_bitfields(self):
        palette = bytes((*RED, 0, *BLUE, 0))
        samples = (
            (bmp_raw(0, 1, 24, bytes(4)), ErrorCode.INVALID_REQUEST),
            (bmp_raw(2_000_000, 1, 24, bytes(4)), ErrorCode.INVALID_REQUEST),
            (bmp_raw(1, 1, 8, b"\x02\0\0\0", extra=palette, colors=2), ErrorCode.INVALID_REQUEST),
            (bmp_raw(1, 1, 8, bytes(4)), ErrorCode.INVALID_REQUEST),
            (bmp_raw(1, 1, 4, bytes(4), extra=palette, colors=17), ErrorCode.INVALID_REQUEST),
            (bmp_raw(1, 1, 2, bytes(4)), ErrorCode.UNSUPPORTED),
            (bmp_raw(1, 1, 8, bytes(4), compression=1), ErrorCode.UNSUPPORTED),
            (bmp_raw(1, 1, 16, bytes(4), compression=3), ErrorCode.INVALID_REQUEST),
            (
                bmp_raw(1, 1, 16, bytes(4), compression=3, extra=struct.pack("<III", 3, 1, 16)),
                ErrorCode.INVALID_REQUEST,
            ),
            (
                bmp_raw(1, 1, 16, bytes(4), compression=3, extra=struct.pack("<III", 5, 8, 16)),
                ErrorCode.INVALID_REQUEST,
            ),
            (
                bmp_raw(
                    1,
                    1,
                    32,
                    bytes(4),
                    compression=6,
                    extra=struct.pack("<IIII", 0xFF0000, 0xFF00, 0xFF, 0),
                ),
                ErrorCode.INVALID_REQUEST,
            ),
        )
        for data, code in samples:
            with self.subTest(depth=data[28], code=code), self.assertRaises(BitmapError) as error:
                decode_bmp(data, Mock())
            self.assertEqual(error.exception.code, code)


class TemplateSearchTests(unittest.TestCase):
    def setUp(self):
        self.owner = InstanceId(uuid4())
        self.backend = Mock()
        self.backend.name = "fixture"
        self.capture = self.enterContext(CaptureService(Mock(), self.backend, max_fps=1000))
        self.matcher = TemplateMatcher(self.capture)

    def frame(self, rows):
        self.backend.desktop.return_value = Rect(-30, 40, len(rows[0]), len(rows), SCREEN)
        self.backend.grab.return_value = b"".join(
            bytes((*pixel, 0)) for row in rows for pixel in row
        )
        return self.capture.capture(self.owner)

    def test_best_all_any_region_and_frame_ownership(self):
        ref = self.frame([[BLACK, RED, GREEN, BLACK, RED, GREEN], [BLACK] * 6])
        target = Template(bmp([[RED, GREEN]], top_down=True))
        space = CoordinateSpace(CoordinateOrigin.FRAME, ref.frame_id)
        first = self.matcher.find_one(self.owner, ref, target)
        self.assertEqual((first.area, first.score), (Rect(1, 0, 2, 1, space), 1.0))
        matches = self.matcher.find_all(self.owner, ref, target)
        self.assertEqual([match.area.left for match in matches], [1, 4])
        second = self.matcher.find_one(
            self.owner, ref, target, SearchOptions(area=Rect(3, 0, 3, 1, space))
        )
        self.assertEqual(second.area.left, 4)
        any_match = self.matcher.find_any(self.owner, ref, (Template(bmp([[BLUE]])), target))
        self.assertEqual((any_match.area, any_match.template_index), (first.area, 1))
        self.assertEqual(
            self.matcher.find_one(InstanceId(uuid4()), ref, target).code, ErrorCode.ACCESS_DENIED
        )
        self.capture.release(self.owner, ref)
        self.assertEqual(self.matcher.find_one(self.owner, ref, target).code, ErrorCode.STALE_FRAME)
        self.assertEqual(self.capture.cached_bytes, 0)

    def test_score_distinguishes_noise_and_no_room(self):
        ref = self.frame([[(0, 0, 240)]])
        target = Template(bmp([[RED]]))
        match = self.matcher.find_one(self.owner, ref, target, SearchOptions(threshold=0.98))
        self.assertAlmostEqual(match.score, 1 - 15 / 765)
        low = self.matcher.find_one(self.owner, ref, target, SearchOptions(threshold=0.99))
        self.assertIsInstance(low, LowConfidence)
        self.assertAlmostEqual(low.score, match.score)
        exact = self.matcher.find_one(self.owner, ref, target)
        self.assertIsInstance(exact, NoMatch)
        self.assertIsInstance(
            self.matcher.find_one(self.owner, ref, Template(bmp([[RED, RED]]))), NoMatch
        )

    def test_template_alpha_and_mask_multiply_and_ignore_inactive_pixels(self):
        ref = self.frame([[RED, BLACK, BLACK]])
        data = bmp([[(*RED, 255), (*GREEN, 0), (*BLUE, 255)]], alpha=True)
        target = Template(data, mask=bytes((255, 255, 0)))
        match = self.matcher.find_one(self.owner, ref, target)
        self.assertEqual((match.area.left, match.score), (0, 1.0))
        invalid = self.matcher.find_one(self.owner, ref, Template(data, mask=bytes(3)))
        self.assertEqual(invalid.code, ErrorCode.INVALID_REQUEST)
        weighted = self.matcher.find_one(
            self.owner, ref, Template(data, mask=bytes((2, 0, 1))), SearchOptions(threshold=0)
        )
        self.assertAlmostEqual(weighted.score, 1 - 255 / (3 * 765))

    def test_fractional_dpi_scale_and_rotation(self):
        ref = self.frame([[RED, RED, GREEN], [RED, RED, GREEN], [BLUE, BLUE, BLACK]])
        pattern = bmp([[RED, GREEN], [BLUE, BLACK]])
        scaled = self.matcher.find_one(self.owner, ref, Template(pattern, scale=1.5))
        self.assertEqual((scaled.area.width, scaled.area.height), (3, 3))
        ref = self.frame([[BLUE, RED], [BLACK, GREEN]])
        turned = self.matcher.find_one(self.owner, ref, Template(pattern, rotation=90))
        self.assertEqual((turned.area.width, turned.area.height, turned.score), (2, 2, 1.0))
        ref = self.frame([[RED, BLACK, BLACK], [BLACK, GREEN, BLACK], [BLACK, BLACK, BLUE]])
        diagonal = self.matcher.find_one(
            self.owner, ref, Template(bmp([[RED, GREEN, BLUE]]), rotation=45)
        )
        self.assertEqual((diagonal.area.width, diagonal.area.height, diagonal.score), (3, 3, 1.0))

    def test_cache_bounds_and_failure_paths(self):
        ref = self.frame([[RED, BLUE]])
        first, second = Template(bmp([[RED]])), Template(bmp([[BLUE]]))
        limited = TemplateMatcher(self.capture, cache_entries=1, cache_bytes=400)
        with patch(
            "autopilot_studio.vision._prepare",
            wraps=vision._prepare,
        ) as prepare:
            for item in (first, first, second, first):
                limited.find_one(self.owner, ref, item)
            self.assertEqual(prepare.call_count, 3)
            limited.clear_cache()
            limited.find_one(self.owner, ref, first)
            self.assertEqual(prepare.call_count, 4)
        uncached = TemplateMatcher(self.capture, cache_bytes=1)
        with patch.object(vision, "_prepare", wraps=vision._prepare) as prepare:
            uncached.find_one(self.owner, ref, first)
            uncached.find_one(self.owner, ref, first)
            self.assertEqual(prepare.call_count, 2)
        stopped = Event()
        stopped.set()
        self.assertEqual(
            limited.find_one(self.owner, ref, first, SearchOptions(cancel=stopped)).code,
            ErrorCode.CANCELLED,
        )
        for malformed in (b"BM", bmp([[RED]])[:-1]):
            result = limited.find_one(self.owner, ref, Template(malformed))
            self.assertEqual(result.code, ErrorCode.INVALID_REQUEST)
        over_limit = TemplateMatcher(self.capture, max_matches=1)
        many = self.frame([[RED, RED]])
        self.assertEqual(over_limit.find_all(self.owner, many, first).code, ErrorCode.QUEUE_FULL)

    def test_validation_deadline_and_release_while_matching(self):
        ref = self.frame([[RED]])
        target = Template(bmp([[RED]]))
        for options in (
            SearchOptions(threshold=float("nan")),
            SearchOptions(timeout=0),
            SearchOptions(area=Rect(-30, 40, 1, 1, SCREEN)),
        ):
            self.assertEqual(
                self.matcher.find_one(self.owner, ref, target, options).code,
                ErrorCode.INVALID_REQUEST,
            )
        self.assertEqual(self.matcher.find_any(self.owner, ref, ()).code, ErrorCode.INVALID_REQUEST)
        for template in (
            replace(target, scale=0),
            replace(target, scale=1e6),
            replace(target, rotation=float("inf")),
            replace(target, mask=b"xx"),
        ):
            self.assertEqual(
                self.matcher.find_one(self.owner, ref, template).code, ErrorCode.INVALID_REQUEST
            )
        with self.assertRaises(ValueError):
            TemplateMatcher(self.capture, cache_entries=0)
        with patch.object(vision, "monotonic", side_effect=[10, 10, 11]):
            result = self.matcher.find_one(self.owner, ref, target, SearchOptions(timeout=0.25))
            self.assertEqual(result.code, ErrorCode.EXECUTION_TIMEOUT)

        def revoke(*args):
            self.capture.release(self.owner, ref)
            self.assertGreater(self.capture.cached_bytes, 0)
            yield 0, 0, 1.0

        with patch.object(vision, "_scan", side_effect=revoke):
            result = self.matcher.find_one(self.owner, ref, target)
            self.assertEqual(result.code, ErrorCode.STALE_FRAME)
        self.assertEqual(self.capture.cached_bytes, 0)

    def test_exact_anchor_ignores_padding_and_unaligned_matches(self):
        ref = self.frame([[BLACK, RED], [RED, BLACK]])
        padded = bytes((*BLACK, 0, *RED, 0)) + b"\x00\x00\xff\0"
        padded += bytes((*RED, 0, *BLACK, 0)) + bytes(4)
        frame = Frame(ref, FrameDescriptor(ref.frame_id, 2, 2, 12, 24), padded)
        captures = Mock()
        captures.borrow.return_value = nullcontext(frame)
        matcher = TemplateMatcher(captures)
        matches = matcher.find_all(self.owner, ref, Template(bmp([[RED]])))
        self.assertEqual([(match.area.left, match.area.top) for match in matches], [(1, 0), (0, 1)])


@unittest.skipUnless(
    sys.platform == "win32" and os.getenv("VIS01_LIVE") == "1",
    "requires an interactive desktop and explicit VIS01_LIVE=1",
)
class WindowsVisionTests(unittest.TestCase):
    def test_find_rotated_scaled_template_in_live_window(self):
        import ctypes as c
        import tkinter as tk

        from autopilot_studio.capture import CaptureMethod

        root = tk.Tk()
        self.addCleanup(root.destroy)
        title = f"AutoPilot VIS-01 fixture {uuid4()}"
        root.title(title)
        root.geometry("200x120+170+140")
        root.attributes("-topmost", True)
        canvas = tk.Canvas(root, bg="#101010", highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        pattern = bmp([[RED, GREEN], [BLUE, BLACK]])
        size = 8
        for left, top in ((22, 18), (110, 67)):
            for x, y, color in (
                (0, 0, "#0000ff"),
                (1, 0, "#ff0000"),
                (0, 1, "#000000"),
                (1, 1, "#00ff00"),
            ):
                canvas.create_rectangle(
                    left + x * size,
                    top + y * size,
                    left + (x + 1) * size,
                    top + (y + 1) * size,
                    width=0,
                    fill=color,
                )
        root.update()
        dwm = c.WinDLL("dwmapi")
        dwm.DwmFlush()
        owner = InstanceId(uuid4())
        with (
            WindowManager() as windows,
            CaptureService(windows, method=CaptureMethod.WGC) as capture,
        ):
            window = windows.select(windows.find_windows(title=title, pid=os.getpid())[0])
            matcher = TemplateMatcher(capture)
            template = Template(pattern, rotation=90, scale=size)
            end = time.monotonic() + 3
            while (remaining := end - time.monotonic()) > 0:
                ref = capture.capture(owner, window=window, client_only=True, timeout=remaining)
                matches = matcher.find_all(owner, ref, template)
                if isinstance(matches, tuple) and len(matches) == 2:
                    break
                self.assertNotIsInstance(matches, OperationError)
                capture.release(owner, ref)
                root.update()
                dwm.DwmFlush()
            else:
                self.fail("WGC did not deliver the two rendered fixture templates")
            self.assertEqual(
                [(m.area.left, m.area.top, m.score) for m in matches],
                [(22, 18, 1.0), (110, 67, 1.0)],
            )
            print(f"VIS-01 WGC two 16x16 matches at DPI={window.dpi}")

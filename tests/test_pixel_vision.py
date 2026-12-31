import os
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from unittest.mock import Mock, patch
from uuid import uuid4

from test_vision import bmp

from autopilot_studio import watch
from autopilot_studio.capture import CaptureError, CaptureMethod, CaptureService
from autopilot_studio.contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    InstanceId,
    NoMatch,
    Point,
    Rect,
)
from autopilot_studio.pixels import (
    CompareOptions,
    FilterOptions,
    PixelSample,
    PixelSearch,
    PixelVision,
)
from autopilot_studio.vision import SearchOptions, Template
from autopilot_studio.watch import CaptureTarget, FrameWatcher, WaitOptions
from autopilot_studio.windows import WindowManager

SCREEN = CoordinateSpace(CoordinateOrigin.SCREEN)
RED, GREEN, BLUE, BLACK = (255, 0, 0), (0, 255, 0), (0, 0, 255), (0, 0, 0)


def bgra(*colors):
    return b"".join(bytes((blue, green, red, 255)) for red, green, blue in colors)


class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.owner = InstanceId(uuid4())
        self.backend = Mock()
        self.backend.name = "fixture"
        self.backend.desktop.return_value = Rect(-30, 40, 3, 2, SCREEN)
        self.capture = self.enterContext(CaptureService(Mock(), self.backend, max_fps=20))
        self.vision = PixelVision(self.capture)
        self.watcher = FrameWatcher(self.capture)

    def frame(self, *colors):
        self.backend.grab.return_value = bgra(*colors)
        return self.capture.capture(self.owner)

    def test_pixel_color_pattern_mask_and_local_coordinates(self):
        ref = self.frame(BLACK, RED, BLUE, BLACK, (250, 1, 0), GREEN)
        space = CoordinateSpace(CoordinateOrigin.FRAME, ref.frame_id)
        self.assertEqual(self.vision.read_pixel(self.owner, ref, Point(1, 0, space)), (*RED, 255))
        self.assertEqual(self.vision.find_color(self.owner, ref, RED), Point(1, 0, space))
        search = PixelSearch(area=Rect(1, 0, 2, 2, space), mask=b"\0\xff\xff\xff")
        self.assertEqual(
            self.vision.find_color(self.owner, ref, RED, tolerance=5, search=search),
            Point(1, 1, space),
        )
        self.assertIsInstance(self.vision.find_color(self.owner, ref, RED, search=search), NoMatch)
        pattern = (PixelSample(-1, 0, RED, tolerance=5), PixelSample(0, 0, GREEN))
        self.assertEqual(self.vision.find_pattern(self.owner, ref, pattern), Point(2, 1, space))
        self.assertIsInstance(
            self.vision.find_pattern(
                self.owner, ref, pattern, PixelSearch(mask=b"\xff\xff\xff\xff\0\xff")
            ),
            NoMatch,
        )

    def test_compare_counts_bounds_and_mask(self):
        before = self.frame(BLACK, RED, BLUE, BLACK, GREEN, BLUE)
        after = self.frame(GREEN, RED, BLUE, BLACK, (3, 255, 0), GREEN)
        space = CoordinateSpace(CoordinateOrigin.FRAME, after.frame_id)
        delta = self.vision.compare(
            self.owner, before, after, CompareOptions(tolerance=3, mask=b"\0\1\1\1\1\1")
        )
        self.assertEqual((delta.compared_pixels, delta.changed_pixels), (5, 1))
        self.assertEqual(delta.changed_fraction, 0.2)
        self.assertEqual(delta.changed_bounds, Rect(2, 1, 1, 1, space))
        same = self.vision.compare(
            self.owner, before, after, CompareOptions(area=Rect(1, 0, 2, 1, space))
        )
        self.assertEqual((same.changed_pixels, same.changed_bounds), (0, None))

    def test_exact_pattern_resumes_with_same_anchor_after_a_row_miss(self):
        ref = self.frame(RED, BLUE, BLACK, RED, GREEN, BLACK)
        pattern = (PixelSample(0, 0, RED), PixelSample(1, 0, GREEN))
        found = self.vision.find_pattern(self.owner, ref, pattern)
        self.assertEqual((found.x, found.y), (0, 1))

    def test_owner_bounds_ranges_masks_and_filter_budget(self):
        ref = self.frame(RED, RED, RED, RED, RED, RED)
        space = CoordinateSpace(CoordinateOrigin.FRAME, ref.frame_id)
        invalid_calls = (
            (self.vision.read_pixel, (self.owner, ref, Point(3, 0, space)), {}),
            (self.vision.find_color, (self.owner, ref, RED), {"tolerance": 256}),
            (self.vision.find_pattern, (self.owner, ref, ()), {}),
            (self.vision.find_pattern, (self.owner, ref, (PixelSample(0, 0, (256, 0, 0)),)), {}),
            (self.vision.find_color, (self.owner, ref, RED), {"search": PixelSearch(mask=b"\1")}),
            (self.vision.compare, (self.owner, ref, ref, CompareOptions(mask=bytes(6))), {}),
            (self.vision.filter_frame, (self.owner, ref, FilterOptions(contrast=float("nan"))), {}),
            (self.vision.find_color, (self.owner, ref, RED), {"search": PixelSearch(timeout=0)}),
        )
        for call, args, kwargs in invalid_calls:
            with (
                self.subTest(call=call.__name__, args=args),
                self.assertRaises(CaptureError) as error,
            ):
                call(*args, **kwargs)
            self.assertEqual(error.exception.code, ErrorCode.INVALID_REQUEST)
        with self.assertRaises(CaptureError) as budget:
            self.vision.filter_frame(self.owner, ref, FilterOptions(scale=10_000))
        self.assertEqual(budget.exception.code, ErrorCode.FRAME_MEMORY_LIMIT)
        with self.assertRaises(CaptureError) as foreign:
            self.vision.read_pixel(InstanceId(uuid4()), ref, Point(0, 0, space))
        self.assertEqual(foreign.exception.code, ErrorCode.ACCESS_DENIED)
        other_area = Rect(0, 0, 2, 1, space)
        self.backend.desktop.return_value = Rect(0, 0, 1, 1, SCREEN)
        unit = self.frame(RED)
        with self.assertRaises(CaptureError) as too_small:
            self.vision.compare(self.owner, unit, ref, CompareOptions(area=other_area))
        self.assertEqual(too_small.exception.code, ErrorCode.INVALID_REQUEST)
        data = self.vision.filter_frame(self.owner, ref)
        self.assertEqual((data.stride_bytes, data.pixels), (12, bgra(*([RED] * 6))))

    def test_filter_scale_contrast_grayscale_blur_leaves_frame_intact(self):
        original = (BLACK, RED, BLUE, BLACK, GREEN, BLUE)
        ref = self.frame(*original)
        space = CoordinateSpace(CoordinateOrigin.FRAME, ref.frame_id)
        result = self.vision.filter_frame(
            self.owner, ref, FilterOptions(area=Rect(1, 0, 1, 1, space), scale=2, grayscale=True)
        )
        self.assertEqual(
            (result.width, result.height, result.pixels), (2, 2, bgra(*([(77, 77, 77)] * 4)))
        )
        contrast = self.vision.filter_frame(
            self.owner, ref, FilterOptions(area=Rect(1, 0, 1, 1, space), contrast=0)
        )
        self.assertEqual(contrast.pixels, bgra((128, 128, 128)))
        blurred = self.vision.filter_frame(
            self.owner, ref, FilterOptions(area=Rect(0, 0, 2, 1, space), blur=True)
        )
        self.assertEqual(blurred.pixels, bgra((128, 0, 0), (128, 0, 0)))
        self.assertEqual(self.capture.pixels(self.owner, ref), bgra(*original))

    def test_wait_change_appearance_disappearance_and_frame_cleanup(self):
        dark = bgra(*([BLACK] * 6))
        bright = bgra(RED, *([BLACK] * 5))
        wait = WaitOptions(timeout=1, interval=0.005)
        self.backend.grab.side_effect = [dark, dark, bright]
        changed = self.watcher.wait_for_change(self.owner, CaptureTarget(), wait=wait)
        self.assertEqual(changed.changed_pixels, 1)
        self.assertEqual(self.capture.cached_bytes, 24)
        self.capture.release(self.owner, changed.frame)
        target = Template(bmp([[(0, 0, 255)]]))
        self.backend.grab.side_effect = [dark, bright]
        found = self.watcher.wait_for_template(self.owner, CaptureTarget(), target, wait=wait)
        self.assertEqual(found.match.score, 1)
        self.capture.release(self.owner, found.frame)
        self.backend.grab.side_effect = [bright, dark]
        gone = self.watcher.wait_for_template(
            self.owner,
            CaptureTarget(),
            target,
            present=False,
            wait=wait,
            search=SearchOptions(threshold=0.99),
        )
        self.assertIsNone(gone.match)
        self.assertEqual(self.capture.cached_bytes, 24)

    def test_wait_paces_captures_and_timeout_or_cancel_does_not_keep_frames(self):
        calls = []

        def capture(*args, **kwargs):
            calls.append(time.monotonic())
            return bgra(*([BLACK] * 6))

        self.backend.grab.side_effect = capture
        pattern = Template(bmp([[(0, 0, 255)]]))
        with self.assertRaises(CaptureError) as timeout:
            self.watcher.wait_for_template(
                self.owner, CaptureTarget(), pattern, wait=WaitOptions(timeout=0.18, interval=0.065)
            )
        self.assertEqual(timeout.exception.code, ErrorCode.EXECUTION_TIMEOUT)
        self.assertGreaterEqual(len(calls), 2)
        self.assertTrue(all(b - a >= 0.06 for a, b in zip(calls, calls[1:])))
        event = Event()
        event.set()
        with self.assertRaises(CaptureError) as cancel:
            self.watcher.wait_for_change(
                self.owner, CaptureTarget(), wait=WaitOptions(cancel=event)
            )
        self.assertEqual(cancel.exception.code, ErrorCode.CANCELLED)
        self.assertEqual(self.capture.cached_bytes, 0)

    def test_polling_respects_capture_fps_and_releases_frames_on_mid_wait_cancel(self):
        calls = []
        stop = Event()
        dark = bgra(*([BLACK] * 6))

        def capture(*args, **kwargs):
            calls.append(time.monotonic())
            if len(calls) == 3:
                stop.set()
            return dark

        self.backend.grab.side_effect = capture
        pattern = Template(bmp([[(0, 0, 255)]]))
        with self.assertRaises(CaptureError) as interrupted:
            self.watcher.wait_for_template(
                self.owner,
                CaptureTarget(),
                pattern,
                wait=WaitOptions(interval=0.001, timeout=1, cancel=stop),
            )
        self.assertEqual(interrupted.exception.code, ErrorCode.CANCELLED)
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(b - a >= 0.045 for a, b in zip(calls, calls[1:])))
        self.assertEqual(self.capture.cached_bytes, 0)

    def test_changed_source_is_an_error_and_unavailable_source_is_not_disappearance(self):
        baseline = self.frame(*([BLACK] * 6))
        self.backend.desktop.return_value = Rect(40, 40, 3, 2, SCREEN)
        with self.assertRaises(CaptureError) as moved:
            self.watcher.wait_for_change(self.owner, CaptureTarget(), baseline=baseline)
        self.assertEqual(moved.exception.code, ErrorCode.TARGET_UNAVAILABLE)
        self.assertEqual(self.capture.cached_bytes, 24)
        self.capture.release(self.owner, baseline)
        self.backend.grab.side_effect = CaptureError(ErrorCode.ACCESS_DENIED, "fixture protected")
        with self.assertRaises(CaptureError) as unavailable:
            self.watcher.wait_for_template(
                self.owner, CaptureTarget(), Template(bmp([[(0, 0, 255)]])), present=False
            )
        self.assertEqual(unavailable.exception.code, ErrorCode.ACCESS_DENIED)
        self.assertEqual(self.capture.cached_bytes, 0)

    def test_wait_validation_and_rebinding_baseline_area(self):
        baseline = self.frame(*([BLACK] * 6))
        space = CoordinateSpace(CoordinateOrigin.FRAME, baseline.frame_id)
        opts = CompareOptions(area=Rect(1, 0, 2, 1, space))
        self.backend.grab.return_value = bgra(RED, BLACK, RED, BLACK, BLACK, BLACK)
        delta = self.watcher.wait_for_change(
            self.owner, CaptureTarget(), baseline=baseline, comparison=opts
        )
        self.assertEqual((delta.changed_pixels, delta.changed_bounds.left), (1, 2))
        self.capture.release(self.owner, delta.frame)
        for args in (
            {"min_changed_pixels": 0},
            {"min_changed_pixels": 3, "baseline": baseline, "comparison": opts},
            {"comparison": opts},
            {"wait": WaitOptions(interval=0)},
        ):
            with self.subTest(args=args), self.assertRaises(CaptureError) as invalid:
                self.watcher.wait_for_change(self.owner, CaptureTarget(), **args)
            self.assertEqual(invalid.exception.code, ErrorCode.INVALID_REQUEST)
        target = Template(bmp([[(0, 0, 255)]]))
        for options in (
            SearchOptions(area=opts.area),
            SearchOptions(timeout=0),
            SearchOptions(threshold=2),
        ):
            with self.subTest(options=options), self.assertRaises(CaptureError) as invalid:
                self.watcher.wait_for_template(self.owner, CaptureTarget(), target, search=options)
            self.assertEqual(invalid.exception.code, ErrorCode.INVALID_REQUEST)
        with self.assertRaises(CaptureError) as malformed:
            self.watcher.wait_for_template(
                self.owner,
                CaptureTarget(),
                replace(target, bmp=b"BM"),
                present=False,
                search=SearchOptions(timeout=1),
            )
        self.assertEqual(malformed.exception.code, ErrorCode.INVALID_REQUEST)
        self.assertEqual(self.capture.cached_bytes, 24)

    def test_revoked_baseline_discards_the_detected_frame(self):
        baseline = self.frame(*([BLACK] * 6))
        self.backend.grab.return_value = bgra(*([RED] * 6))
        compare = watch._compare_frames

        def revoke(*args):
            change = compare(*args)
            self.capture.release(self.owner, baseline)
            return change

        with patch.object(watch, "_compare_frames", side_effect=revoke):
            with self.assertRaises(CaptureError) as revoked:
                self.watcher.wait_for_change(self.owner, CaptureTarget(), baseline=baseline)
        self.assertEqual(revoked.exception.code, ErrorCode.STALE_FRAME)
        self.assertEqual(self.capture.cached_bytes, 0)


@unittest.skipUnless(
    sys.platform == "win32" and os.getenv("VIS02_LIVE") == "1",
    "requires an interactive desktop and explicit VIS02_LIVE=1",
)
class WindowsPixelVisionTests(unittest.TestCase):
    def test_real_frame_colors_filters_and_waits(self):
        import ctypes as c
        import tkinter as tk

        root = tk.Tk()
        self.addCleanup(root.destroy)
        title = f"AutoPilot VIS-02 fixture {uuid4()}"
        root.title(title)
        root.geometry("180x120+170+140")
        root.attributes("-topmost", True)
        canvas = tk.Canvas(root, bg="#101010", highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        marker = canvas.create_rectangle(25, 30, 65, 65, width=0, fill="#ff0000")
        canvas.create_rectangle(75, 30, 115, 65, width=0, fill="#0000ff")
        root.update()
        dwm = c.WinDLL("dwmapi")
        dwm.DwmFlush()
        owner = InstanceId(uuid4())

        def paint(color):
            canvas.itemconfig(marker, fill=color)
            root.update_idletasks()
            dwm.DwmFlush()

        with (
            WindowManager() as windows,
            CaptureService(windows, method=CaptureMethod.WGC) as captures,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            window = windows.select(windows.find_windows(title=title, pid=os.getpid())[0])
            target = CaptureTarget(window=window, client_only=True)
            vision = PixelVision(captures)
            watcher = FrameWatcher(captures)
            before = captures.capture(owner, window=window, client_only=True, timeout=3)
            space = CoordinateSpace(CoordinateOrigin.FRAME, before.frame_id)
            self.assertEqual(vision.read_pixel(owner, before, Point(30, 35, space)), (*RED, 255))
            found = vision.find_pattern(
                owner, before, (PixelSample(0, 0, RED), PixelSample(50, 0, BLUE))
            )
            self.assertEqual((found.x, found.y), (25, 30))
            gray = vision.filter_frame(
                owner, before, FilterOptions(area=Rect(30, 35, 1, 1, space), grayscale=True)
            )
            self.assertEqual(gray.pixels, bgra((77, 77, 77)))
            options = WaitOptions(timeout=3, interval=0.06)

            def transition(color, function, **kwargs):
                future = pool.submit(function, owner, target, wait=options, **kwargs)
                end = time.monotonic() + 4
                callback = root.after(180, paint, color)
                try:
                    while not future.done() and time.monotonic() < end:
                        root.update()
                        time.sleep(0.01)
                    return future.result(timeout=0)
                finally:
                    root.after_cancel(callback)

            change = transition(
                "#00ff00",
                watcher.wait_for_change,
                baseline=before,
                comparison=CompareOptions(tolerance=2),
                min_changed_pixels=100,
            )
            self.assertEqual(change.changed_pixels, 40 * 35)
            self.assertEqual((change.changed_bounds.left, change.changed_bounds.top), (25, 30))
            red = Template(bmp([[(0, 0, 255)]]))
            again = transition("#ff0000", watcher.wait_for_template, template=red)
            self.assertEqual((again.match.area.left, again.match.area.top), (25, 30))
            gone = transition("#00ff00", watcher.wait_for_template, template=red, present=False)
            self.assertIsNone(gone.match)
            print(f"VIS-02 WGC changed pixels={change.changed_pixels}, DPI={window.dpi}")

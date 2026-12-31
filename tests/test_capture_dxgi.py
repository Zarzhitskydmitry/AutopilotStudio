import ctypes as c
import json
import math
import os
import statistics
import sys
import time
import unittest
from ctypes import wintypes as w
from functools import cache
from unittest.mock import Mock, patch
from uuid import uuid4

from autopilot_studio.capture import CaptureError, CaptureMethod, CaptureService
from autopilot_studio.contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    InstanceId,
    Rect,
)
from autopilot_studio.windows import WindowManager

SCREEN = CoordinateSpace(CoordinateOrigin.SCREEN)
MONITOR = Rect(-100, 0, 100, 200, SCREEN)
AREA = Rect(-95, 10, 2, 1, SCREEN)


@unittest.skipUnless(sys.platform == "win32", "requires DXGI bindings")
class DuplicationTests(unittest.TestCase):
    def setUp(self):
        from autopilot_studio import _dxgi_win32 as dxgi

        self.dxgi = dxgi
        self.backend = dxgi.DXGICapture()
        self.addCleanup(self.backend.close)
        self.session = Mock()
        self.session.bounds = MONITOR
        self.session.grab.return_value = b"\x00\x40\x80\xff" * 2
        self.open = self.enterContext(patch.object(dxgi, "_open_output", return_value=self.session))
        self.enterContext(patch.object(self.backend, "monitors", return_value=(MONITOR,)))
        self.enterContext(patch.object(self.backend, "desktop", return_value=MONITOR))
        self.enterContext(patch.object(dxgi, "_check_input_desktop"))

    def test_service_uses_dxgi_source_and_reuses_duplication(self):
        owner = InstanceId(uuid4())
        with CaptureService(Mock(), self.backend, max_fps=1000) as service:
            first = service.capture(owner, area=AREA, timeout=1)
            second = service.capture(owner, area=AREA, timeout=1)
            self.assertEqual(first.source, "dxgi:area")
            self.assertEqual(first.bounds, AREA)
            self.assertFalse(service.changed(owner, first, second))
            self.open.assert_called_once_with(MONITOR)
        self.session.close.assert_called_once()

    def test_device_loss_discards_session_and_next_request_reopens(self):
        self.session.grab.side_effect = [
            CaptureError(ErrorCode.DEVICE_LOST, "test device removal"),
            bytes(8),
        ]
        with self.assertRaises(CaptureError) as removed:
            self.backend.grab(AREA)
        self.assertEqual(removed.exception.code, ErrorCode.DEVICE_LOST)
        self.session.close.assert_called_once()
        self.assertEqual(self.backend.grab(AREA), bytes(8))
        self.assertEqual(self.open.call_count, 2)

    def test_cross_output_region_is_diagnosed_without_opening_a_session(self):
        with self.assertRaises(CaptureError) as unsupported:
            self.backend.grab(Rect(-2, 0, 4, 1, SCREEN))
        self.assertEqual(unsupported.exception.code, ErrorCode.UNSUPPORTED)
        with self.assertRaises(CaptureError) as window:
            self.backend.verify_window(51, AREA)
        self.assertEqual(window.exception.code, ErrorCode.UNSUPPORTED)
        self.open.assert_not_called()

    def test_timeout_keeps_a_valid_duplication(self):
        self.session.grab.side_effect = [
            CaptureError(ErrorCode.EXECUTION_TIMEOUT, "test deadline"),
            bytes(8),
        ]
        with self.assertRaises(CaptureError) as expired:
            self.backend.grab(AREA)
        self.assertEqual(expired.exception.code, ErrorCode.EXECUTION_TIMEOUT)
        self.session.close.assert_not_called()
        self.assertEqual(self.backend.grab(AREA), bytes(8))
        self.open.assert_called_once_with(MONITOR)

    def test_cancelled_and_expired_requests_do_not_open_output(self):
        def cancel():
            raise CaptureError(ErrorCode.CANCELLED, "test cancellation")

        with self.assertRaises(CaptureError) as cancelled:
            self.backend.grab(AREA, check=cancel)
        self.assertEqual(cancelled.exception.code, ErrorCode.CANCELLED)
        with self.assertRaises(CaptureError) as expired:
            self.backend.grab(AREA, deadline=time.monotonic() - 1)
        self.assertEqual(expired.exception.code, ErrorCode.EXECUTION_TIMEOUT)
        self.open.assert_not_called()

    def test_method_selection_errors_do_not_start_capture(self):
        with self.assertRaises(ValueError):
            CaptureService(Mock(), Mock(), method=CaptureMethod.DXGI)
        with self.assertRaises(CaptureError) as unknown:
            CaptureService(Mock(), method="unknown")
        self.assertEqual(unknown.exception.code, ErrorCode.UNSUPPORTED)
        with CaptureService(Mock(), method=CaptureMethod.DXGI) as service:
            self.assertEqual(service._backend.name, "dxgi")


@unittest.skipUnless(sys.platform == "win32", "requires DXGI bindings")
class DuplicationInteropTests(unittest.TestCase):
    def setUp(self):
        from autopilot_studio import _dxgi_win32 as dxgi

        self.dxgi = dxgi
        self.released = []
        self.acquired, self.unmapped = 0, 0
        self.pixel_buffer = (c.c_ubyte * 12)(1, 2, 3, 0, 4, 5, 6, 0, 11, 12, 13, 14)
        self.capture_info = (1, False)
        self.acquire_hr = 0
        self.map_results = [0]
        self.pitch = 12
        self.description = (MONITOR.width, MONITOR.height, dxgi._BGRA8)
        self.output_available = True
        self.rotation = dxgi._IDENTITY
        self.duplicate_hr = 0
        self.copy_box = None
        self.device_hr = 0
        self.release_hr = 0
        self.creates = 0
        self.signature = self.dxgi._method
        self.enterContext(patch.object(dxgi, "_method", side_effect=self.method))
        self.enterContext(patch.object(dxgi, "_create_factory", side_effect=self.create_factory))
        self.enterContext(patch.object(dxgi, "_create_device", side_effect=self.create_device))
        self.monitor_from_rect = self.enterContext(
            patch.object(dxgi, "_monitor_from_rect", return_value=42)
        )

    def create_factory(self, iid, result):
        result._obj.value = 1
        return 0

    def create_device(
        self, adapter, driver, software, flags, features, count, sdk, device, level, context
    ):
        if self.device_hr == 0:
            device._obj.value = 4
            context._obj.value = 5
        return self.device_hr

    def method(self, obj, slot, *_):
        if slot == 2:
            return lambda obj: self.released.append(obj.value)
        return {
            (1, 12): lambda obj, index, item: self.enumerate_once(index, item, 2),
            (2, 7): lambda obj, index, item: self.enumerate_once(index, item, 3),
            (3, 7): self.output_description,
            (3, 0): lambda obj, iid, result: self.out_ptr(result, 6),
            (6, 22): self.duplicate,
            (7, 8): self.acquire,
            (7, 14): self.release_frame,
            (8, 0): lambda obj, iid, result: self.out_ptr(result, 9),
            (9, 10): self.texture_description,
            (4, 5): self.create_texture,
            (5, 46): self.copy,
            (5, 111): lambda obj: None,
            (5, 14): self.map_texture,
            (5, 15): self.unmap,
        }[obj.value, slot]

    def enumerate_once(self, index, item, value):
        if index:
            return self.dxgi._NOT_FOUND
        return self.out_ptr(item, value)

    def out_ptr(self, pointer, value):
        pointer._obj.value = value
        return 0

    def output_description(self, obj, pointer):
        desc = pointer._obj
        desc.attached = self.output_available
        desc.desktop_coordinates = w.RECT(-100, 0, 0, 200)
        desc.rotation = self.rotation
        desc.monitor = 42
        return 0

    def duplicate(self, obj, device, result):
        return self.duplicate_hr or self.out_ptr(result, 7)

    def acquire(self, obj, wait, info, result):
        self.assertLessEqual(wait, 16)
        if not self.acquire_hr:
            self.acquired += 1
            present, protected = self.capture_info
            info._obj.last_present = present
            info._obj.protected_masked = protected
            self.out_ptr(result, 8)
        return self.acquire_hr

    def release_frame(self, obj):
        self.acquired -= 1
        return self.release_hr

    def texture_description(self, obj, pointer):
        pointer._obj.width, pointer._obj.height, pointer._obj.format = self.description

    def create_texture(self, obj, desc, data, result):
        self.creates += 1
        self.assertEqual((desc._obj.usage, desc._obj.cpu_access), (3, 0x20000))
        return self.out_ptr(result, 10)

    def copy(self, context, destination, sub, x, y, z, source, source_sub, box):
        self.copy_box = (box._obj.left, box._obj.top, box._obj.right, box._obj.bottom)

    def map_texture(self, obj, texture, sub, mode, flags, pointer):
        result = self.map_results.pop(0)
        if not result:
            pointer._obj.data = c.addressof(self.pixel_buffer)
            pointer._obj.row_pitch = self.pitch
        return result

    def unmap(self, *args):
        self.unmapped += 1

    def test_staging_reuse_pitch_and_com_cleanup(self):
        engine = self.dxgi._open_output(MONITOR)
        self.addCleanup(engine.close)
        self.assertEqual(self.released, [6, 3, 2, 1])
        self.map_results = [self.dxgi._STILL_DRAWING, 0, 0, 0]
        deadline = time.monotonic() + 1
        for _ in range(2):
            self.assertEqual(
                engine.grab(AREA, lambda: None, deadline), b"\x01\x02\x03\xff\x04\x05\x06\xff"
            )
        self.assertEqual(self.copy_box, (5, 10, 7, 11))
        self.assertEqual(self.creates, 1)
        self.assertEqual(
            engine.grab(Rect(-95, 10, 1, 1, SCREEN), lambda: None, deadline), b"\x01\x02\x03\xff"
        )
        self.assertEqual(self.creates, 2)
        self.assertEqual(self.unmapped, 3)
        self.assertEqual(self.acquired, 0)
        engine.close()
        self.assertEqual(self.released[-4:], [10, 7, 5, 4])

    def test_hresult_failures_close_partial_initialization(self):
        self.device_hr = self.dxgi._DEVICE_REMOVED
        with self.assertRaises(CaptureError) as removed:
            self.dxgi._open_output(MONITOR)
        self.assertEqual(removed.exception.code, ErrorCode.DEVICE_LOST)
        self.assertEqual([x for x in self.released if x is not None], [3, 2, 1])
        self.device_hr = 0
        self.duplicate_hr = self.dxgi._UNSUPPORTED
        with self.assertRaises(CaptureError) as unsupported:
            self.dxgi._open_output(MONITOR)
        self.assertEqual(unsupported.exception.code, ErrorCode.UNSUPPORTED)
        self.assertEqual([x for x in self.released if x is not None][-6:], [6, 5, 4, 3, 2, 1])
        self.output_available = False
        with self.assertRaisesRegex(CaptureError, "No DXGI output"):
            self.dxgi._open_output(MONITOR)
        self.output_available = True
        self.rotation = 0
        with self.assertRaisesRegex(CaptureError, "rotation"):
            self.dxgi._open_output(MONITOR)
        self.monitor_from_rect.return_value = None
        with self.assertRaisesRegex(CaptureError, "no longer available"):
            self.dxgi._open_output(MONITOR)
        for status, code in (
            (self.dxgi._WAIT_TIMEOUT, ErrorCode.EXECUTION_TIMEOUT),
            (self.dxgi._E_ACCESSDENIED, ErrorCode.ACCESS_DENIED),
            (0x887A0022, ErrorCode.TARGET_UNAVAILABLE),
        ):
            with self.assertRaises(CaptureError) as failure:
                self.dxgi._check(status, "test HRESULT")
            self.assertEqual(failure.exception.code, code)

    def test_acquire_pointer_only_timeout_and_protected_content_release_frames(self):
        engine = self.dxgi._open_output(MONITOR)
        self.addCleanup(engine.close)
        seen = 0
        self.capture_info = (0, False)
        self.acquire_hr = self.dxgi._WAIT_TIMEOUT

        def check():
            nonlocal seen
            seen += 1
            if seen == 2:
                self.acquire_hr = 0
            if seen == 4:
                raise CaptureError(ErrorCode.EXECUTION_TIMEOUT, "test polling deadline")

        with self.assertRaises(CaptureError) as expired:
            engine.grab(AREA, check, time.monotonic() + 1)
        self.assertEqual(expired.exception.code, ErrorCode.EXECUTION_TIMEOUT)
        self.assertEqual(self.acquired, 0)
        self.capture_info = (1, True)
        with self.assertRaises(CaptureError) as protected:
            engine.grab(AREA, lambda: None, time.monotonic() + 1)
        self.assertEqual(protected.exception.code, ErrorCode.ACCESS_DENIED)
        self.assertEqual(self.acquired, 0)
        self.assertEqual(self.released.count(8), 2)

    def test_readback_and_release_failures_are_reported(self):
        engine = self.dxgi._open_output(MONITOR)
        self.addCleanup(engine.close)
        self.description = (100, 200, 21)
        with self.assertRaises(CaptureError) as changed:
            engine.grab(AREA, lambda: None, time.monotonic() + 1)
        self.assertEqual(changed.exception.code, ErrorCode.DEVICE_LOST)
        self.description = (100, 200, self.dxgi._BGRA8)
        self.pitch = 4
        with self.assertRaisesRegex(CaptureError, "Invalid DXGI mapped pixels"):
            engine.grab(AREA, lambda: None, time.monotonic() + 1)
        self.assertEqual((self.acquired, self.unmapped), (0, 1))
        self.pitch = 12
        self.map_results = [0]
        self.release_hr = self.dxgi._ACCESS_LOST
        with self.assertRaises(CaptureError) as lost:
            engine.grab(AREA, lambda: None, time.monotonic() + 1)
        self.assertEqual(lost.exception.code, ErrorCode.DEVICE_LOST)
        self.assertEqual((self.acquired, self.unmapped), (0, 2))

    def test_rotated_pixels_and_crop_use_top_down_upright_coordinates(self):
        dxgi = self.dxgi
        pixels = b"".join(bytes((index, 0, 0, 0)) for index in range(1, 7))
        raw = c.create_string_buffer(pixels)
        for rotation, order, coordinates in (
            (dxgi._ROTATE90, [5, 3, 1, 6, 4, 2], (10, 93, 11, 95)),
            (dxgi._ROTATE180, [6, 5, 4, 3, 2, 1], (93, 189, 95, 190)),
            (dxgi._ROTATE270, [2, 4, 6, 1, 3, 5], (189, 5, 190, 7)),
        ):
            with self.subTest(rotation=rotation):
                result = dxgi._read_pixels(c.addressof(raw), 8, 2, 3, rotation, lambda: None)
                self.assertEqual(list(result[::4]), order)
                self.assertEqual(result[3::4], b"\xff" * 6)
                box = dxgi._texture_box(MONITOR, AREA, rotation)
                self.assertEqual((box.left, box.top, box.right, box.bottom), coordinates)

    def test_com_binding_uses_the_this_pointer(self):
        calls = []
        callback = c.WINFUNCTYPE(c.c_uint32, c.c_void_p)(lambda value: calls.append(value) or 0)
        table = (c.c_void_p * 3)()
        table[2] = c.cast(callback, c.c_void_p).value
        instance = c.c_void_p(c.addressof(table))
        pointer = c.c_void_p(c.addressof(instance))
        self.signature(pointer, 2, c.c_uint32)(pointer)
        self.assertEqual(calls, [pointer.value])


@unittest.skipUnless(
    sys.platform == "win32" and os.getenv("CAP02_LIVE") == "1",
    "requires the interactive Windows desktop and CAP02_LIVE=1",
)
class WindowsDuplicationTests(unittest.TestCase):
    def test_synthetic_window_matches_gdi_and_benchmark(self):
        import tkinter as tk

        root = tk.Tk()
        self.addCleanup(root.destroy)
        title = f"AutoPilot CAP-02 fixture {uuid4()}"
        root.title(title)
        root.geometry("480x320+170+140")
        root.attributes("-topmost", True)
        root.configure(background="#204080")
        root.update()
        dwm = c.WinDLL("dwmapi")
        dwm.DwmFlush()
        time.sleep(0.25)
        owner = InstanceId(uuid4())
        optimize = {"max_fps": 1000}
        with (
            WindowManager() as windows,
            CaptureService(windows, method=CaptureMethod.GDI, **optimize) as gdi,
            CaptureService(windows, method=CaptureMethod.DXGI, **optimize) as dxgi,
        ):
            window = windows.select(windows.find_windows(title=title, pid=os.getpid())[0])
            region = Rect(24, 24, 320, 240, window.client_bounds.space)
            target = windows.convert_rect(window, region, SCREEN)
            settings = {"area": target, "timeout": 1.5}
            expected = b"\x80\x40\x20\xff" * (320 * 240)
            reference, *_ = self.await_scene(gdi, owner, settings, expected)
            first, *_ = self.await_scene(dxgi, owner, settings, expected)
            self.assertEqual((first.bounds, first.source), (target, "dxgi:area"))
            self.assertEqual(dxgi.pixels(owner, first), expected)
            self.assertEqual(gdi.pixels(owner, reference), expected)
            root.configure(background="#d06020")
            root.update()
            dwm.DwmFlush()
            second, *_ = self.await_scene(dxgi, owner, settings, b"\x20\x60\xd0\xff" * (320 * 240))
            self.assertTrue(dxgi.changed(owner, first, second))
            self.assertEqual(dxgi.pixels(owner, second), b"\x20\x60\xd0\xff" * (320 * 240))
            self.assertEqual(dxgi.pixels(owner, first), expected)
            monitor = (
                next(m for m in dxgi.monitors() if m.left < 0)
                if any(m.left < 0 for m in dxgi.monitors())
                else None
            )
            if monitor is not None:
                root.configure(background="#204080")
                original = windows.inspect(window).bounds
                windows.move_resize(
                    window,
                    Rect(
                        monitor.left + 100,
                        monitor.top + 100,
                        original.width,
                        original.height,
                        SCREEN,
                    ),
                )
                root.update()
                dwm.DwmFlush()
                time.sleep(0.15)
                moved_area = windows.convert_rect(window, region, SCREEN)
                moved, *_ = self.await_scene(
                    dxgi, owner, {"monitor": monitor, "area": moved_area}, expected
                )
                self.assertLess(moved.bounds.left, 0)
                self.assertEqual(moved.source, "dxgi:monitor")
                self.assertEqual(dxgi.pixels(owner, moved), expected)
                print(
                    f"CAP-02 secondary x={moved.bounds.left}, DPI={windows.inspect(window).window.dpi}"
                )
                windows.move_resize(window, original)
                root.update()
                dwm.DwmFlush()
                time.sleep(0.15)
            print(f"CAP-02 fixture {region.width}x{region.height}, DPI={window.dpi}")
            if os.getenv("CAP02_BENCH") == "1":
                self.benchmark(root, dwm, owner, settings, gdi, dxgi)

    def benchmark(self, root, dwm, owner, settings, gdi, dxgi):
        colors = (("#2060d0", b"\xd0\x60\x20\xff"), ("#c04020", b"\x20\x40\xc0\xff"))
        warmup = 10
        samples = 60
        for series, backends in enumerate(((gdi, dxgi), (dxgi, gdi), (gdi, dxgi)), 1):
            for service in backends:
                elapsed, cpu, rss = [], [], []
                extra_captures = 0
                for index in range(warmup + samples):
                    color, expected = colors[index % len(colors)]
                    root.configure(background=color)
                    root.update()
                    dwm.DwmFlush()
                    frame, interval, cpu_interval, retries = self.await_scene(
                        service, owner, settings, expected * (320 * 240)
                    )
                    service.release(owner, frame)
                    if index >= warmup:
                        elapsed.append(interval)
                        cpu.append(cpu_interval)
                        rss.append(_working_set() / (1024 * 1024))
                        extra_captures += retries
                result = {
                    "series": series,
                    "method": frame.source.split(":")[0],
                    "samples": samples,
                    "warmup": warmup,
                    "median_ms": round(statistics.median(elapsed), 3),
                    "p95_ms": round(sorted(elapsed)[math.ceil(0.95 * len(elapsed)) - 1], 3),
                    "cpu_cycles_per_frame": round(statistics.mean(cpu)),
                    "peak_sampled_rss_mib": round(max(rss), 2),
                    "matching_frames": samples,
                    "extra_captures": extra_captures,
                }
                print(f"CAP-02 benchmark {json.dumps(result, sort_keys=True)}")

    def await_scene(self, service, owner, settings, expected):
        # DXGI may have a pending update for another part of the output. Wait for the
        # fixture's exact pixels so that neither benchmark gets credit for an old frame.
        end = time.monotonic() + 2
        elapsed = cpu = retries = 0
        while (remaining := end - time.monotonic()) > 0:
            start_cpu = _cpu_cycles()
            start = time.perf_counter_ns()
            frame = service.capture(owner, **{**settings, "timeout": remaining})
            elapsed += (time.perf_counter_ns() - start) / 1e6
            cpu += _cpu_cycles() - start_cpu
            if service.pixels(owner, frame) == expected:
                return frame, elapsed, cpu, retries
            service.release(owner, frame)
            retries += 1
        self.fail(f"Fixture pixels did not match after {retries} captures")


class _ProcessMemory(c.Structure):
    _fields_ = [
        ("cb", w.DWORD),
        ("page_fault_count", w.DWORD),
        ("peak_working_set", c.c_size_t),
        ("working_set", c.c_size_t),
        ("quota_peak_paged_pool", c.c_size_t),
        ("quota_paged_pool", c.c_size_t),
        ("quota_peak_nonpaged_pool", c.c_size_t),
        ("quota_nonpaged_pool", c.c_size_t),
        ("pagefile", c.c_size_t),
        ("peak_pagefile", c.c_size_t),
    ]


@cache
def _process_functions():
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.K32GetProcessMemoryInfo.argtypes = [w.HANDLE, c.POINTER(_ProcessMemory), w.DWORD]
    kernel.K32GetProcessMemoryInfo.restype = w.BOOL
    kernel.QueryProcessCycleTime.argtypes = [w.HANDLE, c.POINTER(c.c_uint64)]
    kernel.QueryProcessCycleTime.restype = w.BOOL
    return kernel.GetCurrentProcess(), kernel.K32GetProcessMemoryInfo, kernel.QueryProcessCycleTime


def _working_set():
    process, read_memory, _ = _process_functions()
    memory = _ProcessMemory()
    memory.cb = c.sizeof(memory)
    if not read_memory(process, c.byref(memory), memory.cb):
        raise c.WinError(c.get_last_error())
    return memory.working_set


def _cpu_cycles():
    process, _, read_cycles = _process_functions()
    cycles = c.c_uint64()
    if not read_cycles(process, c.byref(cycles)):
        raise c.WinError(c.get_last_error())
    return cycles.value

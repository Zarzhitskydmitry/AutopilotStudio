import unittest
from threading import Event
from unittest.mock import patch

from autopilot_studio._mini_benchmark import (
    SAMPLES,
    BenchmarkResult,
    Observation,
    assess,
    measure,
    remaining,
    synthetic_search,
)
from autopilot_studio.contracts import ErrorCode, RunError
from autopilot_studio.performance import MIB


class MiniBenchmarkTests(unittest.TestCase):
    def test_times_only_measured_attempts_and_uses_nearest_rank_p95(self):
        attempts = 0

        def action(deadline, cancel):
            nonlocal attempts
            attempts += 1
            self.assertGreater(remaining(deadline, cancel), 0)
            return Observation("expected", 4 * MIB, "wgc")

        times = [value for index in range(SAMPLES) for value in (index, index + (index + 1) / 1000)]
        with patch("autopilot_studio._mini_benchmark.perf_counter", side_effect=times):
            result = measure(action, Event())
        self.assertEqual(attempts, SAMPLES + 1)
        self.assertAlmostEqual(result.median_ms, 4)
        self.assertAlmostEqual(result.p95_ms, 7)
        self.assertEqual(result.methods, ("wgc",))
        self.assertEqual(result.frame_bytes, 4 * MIB)
        self.assertTrue(result.consistent)

    def test_cancelled_and_failed_series_keep_successful_samples(self):
        cancel = Event()
        counts = 0

        def action(deadline, stop):
            nonlocal counts
            counts += 1
            if counts == 3:
                stop.set()
            return Observation("ok", MIB, "cpu")

        result = measure(action, cancel)
        self.assertEqual(result.failure, ErrorCode.CANCELLED)
        self.assertEqual(len(result.durations_ms), 1)
        self.assertEqual(
            assess(result, 10, cores=8, available=8 * 1024 * MIB, gpu=True).status, "insufficient"
        )

        def fail(_deadline, _cancel):
            raise RunError(ErrorCode.UNSUPPORTED, "fixture private message")

        result = measure(fail, Event())
        self.assertEqual(result.failure, ErrorCode.UNSUPPORTED)
        self.assertIsNone(result.p95_ms)
        self.assertNotIn("fixture private message", repr(result))
        self.assertEqual(
            assess(result, 10, cores=8, available=8 * 1024 * MIB, gpu=True).status, "limited"
        )
        with self.assertRaises(RunError) as timeout:
            remaining(0, Event())
        self.assertIs(timeout.exception.code, ErrorCode.EXECUTION_TIMEOUT)

    def test_suitability_requires_resources_and_consistent_evidence(self):
        def verdict(
            *, milliseconds=8, available=8 * 1024 * MIB, gpu=True, methods=("wgc",), consistent=True
        ):
            result = BenchmarkResult(
                (milliseconds,) * SAMPLES, 15, None, consistent, 5 * MIB, methods
            )
            return assess(result, 60, cores=8, available=available, gpu=gpu)

        self.assertEqual(verdict().status, "suitable")
        self.assertEqual(verdict(available=None).status, "insufficient")
        self.assertEqual(verdict(gpu=None).status, "insufficient")
        self.assertEqual(verdict(gpu=None, methods=("cpu",)).status, "suitable")
        self.assertEqual(verdict(consistent=False).reasons, ("unstable",))
        self.assertEqual(verdict(methods=("wgc", "gdi")).status, "insufficient")
        self.assertIn("gpu_missing", verdict(gpu=False).reasons)
        self.assertIn("memory", verdict(available=256 * MIB).reasons)
        slow = verdict(milliseconds=45)
        self.assertEqual(slow.reasons, ("latency",))
        self.assertEqual(slow.recommendation.fps, 17)

    def test_synthetic_search_uses_the_known_pixel_and_completes_the_series(self):
        result = measure(synthetic_search(), Event())
        self.assertEqual(len(result.durations_ms), SAMPLES)
        self.assertEqual(result.methods, ("cpu",))
        self.assertEqual(result.frame_bytes, 1280 * 720 * 4)
        self.assertTrue(result.consistent)
        self.assertGreater(result.p95_ms, 0)

    def test_incomplete_measurement_and_oversized_frame_are_distinct(self):
        def unreadable(_deadline, _cancel):
            raise OSError("private fixture path")

        resource = {"cores": 4, "available": 2048 * MIB, "gpu": False}
        result = measure(unreadable, Event())
        self.assertIs(result.failure, ErrorCode.INVALID_REQUEST)
        self.assertEqual(assess(result, 10, **resource).reasons, ("incomplete",))
        oversized = BenchmarkResult((5.0,) * SAMPLES, 0, None, True, 129 * MIB, ("gdi",))
        self.assertEqual(assess(oversized, 10, **resource).reasons, ("frame_size",))
        with self.assertRaises(ValueError):
            assess(oversized, 0, **resource)

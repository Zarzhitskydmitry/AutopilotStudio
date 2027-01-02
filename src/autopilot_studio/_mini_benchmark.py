"""Short, local measurements and evidence-based profile recommendations."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from math import ceil, floor
from statistics import median
from threading import Event
from time import monotonic, perf_counter, process_time
from uuid import uuid4

from .contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    Frame,
    FrameDescriptor,
    FrameId,
    FrameRef,
    Point,
    Rect,
    RunError,
)
from .performance import MIB, PROFILES, ResourceLimits
from .pixels import PixelSample, PixelSearch, _find_pattern, _Operation
from .windows import WindowError

SAMPLES = 7
TIMEOUT = 15.0


@dataclass(frozen=True, slots=True)
class Observation:
    signature: object
    frame_bytes: int
    method: str


@dataclass(frozen=True, slots=True)
class BenchmarkResult:
    durations_ms: tuple[float, ...]
    cpu_ms: float
    failure: ErrorCode | None
    consistent: bool
    frame_bytes: int
    methods: tuple[str, ...]

    @property
    def median_ms(self) -> float | None:
        return median(self.durations_ms) if self.durations_ms else None

    @property
    def p95_ms(self) -> float | None:
        ordered = sorted(self.durations_ms)
        return ordered[ceil(len(ordered) * 0.95) - 1] if ordered else None


@dataclass(frozen=True, slots=True)
class Assessment:
    status: str
    reasons: tuple[str, ...]
    recommendation: ResourceLimits | None = None


def remaining(deadline: float, cancel: Event) -> float:
    if cancel.is_set():
        raise RunError(ErrorCode.CANCELLED, "Benchmark cancelled")
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise RunError(ErrorCode.EXECUTION_TIMEOUT, "Benchmark deadline expired")
    return seconds


def measure(operation: Callable[[float, Event], Observation], cancel: Event) -> BenchmarkResult:
    """Run one warm-up and up to seven sequential attempts with a shared deadline."""
    deadline = monotonic() + TIMEOUT
    samples: list[float] = []
    cpu_ms = 0.0
    reference = None
    consistent = True
    frame_bytes = 0
    methods: set[str] = set()
    failure = None
    try:
        remaining(deadline, cancel)
        operation(deadline, cancel)
        for _ in range(SAMPLES):
            remaining(deadline, cancel)
            before, cpu_before = perf_counter(), process_time()
            observed = operation(deadline, cancel)
            elapsed = (perf_counter() - before) * 1000
            cpu_elapsed = (process_time() - cpu_before) * 1000
            remaining(deadline, cancel)
            if not samples:
                reference = observed.signature
            consistent &= reference == observed.signature
            frame_bytes = max(frame_bytes, observed.frame_bytes)
            methods.add(observed.method)
            samples.append(elapsed)
            cpu_ms += cpu_elapsed
    except (RunError, WindowError) as error:
        failure = error.code
    except OSError, ValueError:
        failure = ErrorCode.INVALID_REQUEST
    return BenchmarkResult(
        tuple(samples), cpu_ms, failure, consistent, frame_bytes, tuple(sorted(methods))
    )


def synthetic_search() -> Callable[[float, Event], Observation]:
    width, height = 1280, 720
    stride = width * 4
    frame_id = FrameId(uuid4())
    bounds = Rect(0, 0, width, height, CoordinateSpace(CoordinateOrigin.SCREEN))
    ref = FrameRef(frame_id, datetime.now(timezone.utc), "synthetic", bounds)
    frame = Frame(
        ref,
        FrameDescriptor(frame_id, width, height, stride, stride * height),
        bytes(stride * height - 4) + b"\x00\x00\xff\xff",
    )
    color = (PixelSample(0, 0, (255, 0, 0), 0),)

    def search(deadline: float, cancel: Event) -> Observation:
        timeout = remaining(deadline, cancel)
        result = _find_pattern(
            frame, color, PixelSearch(timeout=timeout, cancel=cancel), _Operation(timeout, cancel)
        )
        if not isinstance(result, Point) or (result.x, result.y) != (width - 1, height - 1):
            raise RunError(
                ErrorCode.INVALID_REQUEST, "Synthetic search result differs from the fixture"
            )
        return Observation((result.x, result.y), frame.descriptor.size_bytes, "cpu")

    return search


def assess(
    result: BenchmarkResult,
    target_fps: int,
    *,
    cores: int | None,
    available: int | None,
    gpu: bool | None,
) -> Assessment:
    maximum = PROFILES["maximum"]
    if type(target_fps) is not int or not 1 <= target_fps <= maximum.fps:
        raise ValueError("Invalid target frequency")
    if result.failure is ErrorCode.CANCELLED:
        return Assessment("insufficient", ("cancelled",))
    limited, unknown = [], []
    gpu_capture = any(method in ("wgc", "dxgi") for method in result.methods)
    if result.failure in (
        ErrorCode.UNSUPPORTED,
        ErrorCode.EXECUTION_TIMEOUT,
        ErrorCode.FRAME_MEMORY_LIMIT,
    ):
        limited.append(result.failure.value)
    elif result.failure is not None or len(result.durations_ms) != SAMPLES:
        unknown.append("incomplete")
    if not result.consistent or len(result.methods) > 1 or "unknown" in result.methods:
        unknown.append("unstable")
    if not cores or available is None or (gpu_capture and gpu is None):
        unknown.append("hardware_unknown")
    elif available < maximum.cache_mib * MIB + result.frame_bytes * 3:
        limited.append("memory")
    if result.frame_bytes > maximum.owner_mib * MIB:
        limited.append("frame_size")
    if gpu_capture and gpu is False:
        limited.append("gpu_missing")
    p95 = result.p95_ms
    if p95 is not None and p95 > 1000 / target_fps:
        limited.append("latency")
    if limited:
        base = PROFILES["eco" if "memory" in limited or gpu is not True else "balanced"]
        fps = target_fps if not p95 else max(1, floor(800 / p95))
        limits = replace(
            base, fps=min(base.fps, fps, target_fps), runs=1, gpu=gpu_capture and gpu is True
        )
        return Assessment("limited", tuple(limited + unknown), limits)
    if unknown:
        return Assessment("insufficient", tuple(unknown))
    return Assessment(
        "suitable", ("within_budget",), replace(maximum, fps=target_fps, runs=1, gpu=gpu_capture)
    )

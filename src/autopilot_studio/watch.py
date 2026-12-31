"""Cancellable polling for a frame change or a template observation."""

import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from threading import TIMEOUT_MAX, Event
from time import monotonic
from uuid import UUID

from .capture import CaptureError, CaptureService
from .contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    FrameRef,
    InstanceId,
    OperationError,
    Rect,
    Window,
)
from .pixels import CompareOptions, FrameComparison, _compare_frames, _comparison_region, _Operation
from .vision import SearchOptions, Template, TemplateMatch, TemplateMatcher


@dataclass(frozen=True, slots=True)
class CaptureTarget:
    window: Window | None = None
    area: Rect | None = None
    monitor: Rect | None = None
    client_only: bool = False


@dataclass(frozen=True, slots=True)
class WaitOptions:
    timeout: float = 5.0
    interval: float = 0.1
    cancel: Event | None = None


@dataclass(frozen=True, slots=True)
class TemplateObservation:
    frame: FrameRef
    match: TemplateMatch | None


class FrameWatcher:
    """Keep only the baseline and the current frame while polling one capture target."""

    def __init__(self, captures: CaptureService, matcher: TemplateMatcher | None = None) -> None:
        self._captures = captures
        self._matcher = TemplateMatcher(captures) if matcher is None else matcher

    def wait_for_change(
        self,
        owner: InstanceId,
        target: CaptureTarget,
        *,
        baseline: FrameRef | None = None,
        comparison: CompareOptions = CompareOptions(),
        min_changed_pixels: int = 1,
        wait: WaitOptions = WaitOptions(),
    ) -> FrameComparison:
        operation = _wait_operation(wait)
        if not isinstance(min_changed_pixels, int) or min_changed_pixels < 1:
            raise CaptureError(ErrorCode.INVALID_REQUEST, "Expected a positive changed pixel count")
        if baseline is None and comparison.area is not None:
            raise CaptureError(
                ErrorCode.INVALID_REQUEST, "A comparison area requires a baseline frame"
            )
        owns_baseline = baseline is None
        original = self._capture(owner, target, operation) if baseline is None else baseline
        result = None
        finished = False
        try:
            with self._captures.borrow(owner, original, validate_on_exit=True) as before:
                region, enabled = _comparison_region(before, comparison)
                if min_changed_pixels > enabled:
                    raise CaptureError(
                        ErrorCode.INVALID_REQUEST, "Changed pixel count exceeds the comparison area"
                    )

                def assess(ref: FrameRef) -> FrameComparison | None:
                    with self._captures.borrow(owner, ref, validate_on_exit=True) as current:
                        options = comparison
                        if comparison.area is not None:
                            options = replace(
                                comparison,
                                area=replace(
                                    region,
                                    space=CoordinateSpace(CoordinateOrigin.FRAME, ref.frame_id),
                                ),
                            )
                        delta = _compare_frames(before, current, options, operation)
                        return delta if delta.changed_pixels >= min_changed_pixels else None

                result = self._poll(
                    owner,
                    target,
                    wait.interval,
                    operation,
                    assess,
                    baseline=original,
                    initial_delay=owns_baseline,
                )
            finished = True
            return result
        finally:
            if not finished and result is not None:
                self._release(owner, result.frame)
            if owns_baseline:
                self._release(owner, original)

    def wait_for_template(
        self,
        owner: InstanceId,
        target: CaptureTarget,
        template: Template,
        *,
        present: bool = True,
        search: SearchOptions = SearchOptions(timeout=None),
        wait: WaitOptions = WaitOptions(),
    ) -> TemplateObservation:
        operation = _wait_operation(wait)
        if search.area is not None or (
            search.cancel is not None and search.cancel is not wait.cancel
        ):
            raise CaptureError(
                ErrorCode.INVALID_REQUEST,
                "Use CaptureTarget.area and WaitOptions.cancel for polling",
            )
        if search.timeout is not None and (
            not math.isfinite(search.timeout) or search.timeout <= 0
        ):
            raise CaptureError(
                ErrorCode.INVALID_REQUEST, "Search timeout must be finite and positive"
            )
        if not 0 <= search.threshold <= 1:
            raise CaptureError(ErrorCode.INVALID_REQUEST, "Expected a search score from 0 to 1")

        def assess(ref: FrameRef) -> TemplateObservation | None:
            remaining = operation.remaining()
            timeout = min(remaining, search.timeout) if search.timeout is not None else remaining
            result = self._matcher.find_one(
                owner, ref, template, replace(search, timeout=timeout, cancel=operation.cancel)
            )
            if isinstance(result, OperationError):
                raise CaptureError(result.code, result.message)
            if isinstance(result, TemplateMatch):
                return TemplateObservation(ref, result) if present else None
            return TemplateObservation(ref, None) if not present else None

        return self._poll(owner, target, wait.interval, operation, assess)

    def _poll[Result](
        self,
        owner: InstanceId,
        target: CaptureTarget,
        interval: float,
        operation: _Operation,
        assess: Callable[[FrameRef], Result | None],
        *,
        baseline: FrameRef | None = None,
        initial_delay: bool = False,
    ) -> Result:
        expected = _source(baseline) if baseline is not None else None
        next_poll = monotonic() + (interval if initial_delay else 0)
        while True:
            remaining = operation.remaining()
            delay = next_poll - monotonic()
            if delay > 0:
                operation.cancel.wait(min(delay, remaining, TIMEOUT_MAX))
                continue
            next_poll = monotonic() + interval
            ref = self._capture(owner, target, operation)
            keep = False
            try:
                if expected is None:
                    expected = _source(ref)
                elif _source(ref) != expected:
                    raise CaptureError(
                        ErrorCode.TARGET_UNAVAILABLE, "Watched source geometry changed"
                    )
                result = assess(ref)
                operation.remaining()
                if result is not None:
                    keep = True
                    return result
            finally:
                if not keep:
                    self._release(owner, ref)

    def _capture(self, owner: InstanceId, target: CaptureTarget, operation: _Operation) -> FrameRef:
        return self._captures.capture(
            owner,
            window=target.window,
            area=target.area,
            monitor=target.monitor,
            client_only=target.client_only,
            timeout=operation.remaining(),
            cancel=operation.cancel,
        )

    def _release(self, owner: InstanceId, ref: FrameRef) -> None:
        try:
            self._captures.release(owner, ref)
        except CaptureError as error:
            if error.code not in (ErrorCode.STALE_FRAME, ErrorCode.CANCELLED):
                raise


def _wait_operation(wait: WaitOptions) -> _Operation:
    if not math.isfinite(wait.interval) or wait.interval <= 0:
        raise CaptureError(
            ErrorCode.INVALID_REQUEST, "Polling interval must be finite and positive"
        )
    return _Operation(wait.timeout, wait.cancel)


def _source(ref: FrameRef) -> tuple[Rect, UUID | None, int | None, str]:
    return ref.bounds, ref.window_id, ref.dpi, ref.source.split(":", 1)[-1]

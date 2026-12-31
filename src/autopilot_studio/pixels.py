"""Pixel operations and preprocessing of captured BGRA8 images."""

import math
from dataclasses import dataclass
from threading import Event
from time import monotonic

from .capture import CaptureError, CaptureService, _validate_area
from .contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    Frame,
    FrameRef,
    InstanceId,
    NoMatch,
    Point,
    Rect,
)
from .vision import _anchor_positions

type RGB = tuple[int, int, int]
type RGBA = tuple[int, int, int, int]

_MAX_FILTER_PIXELS = 16 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class PixelSample:
    dx: int
    dy: int
    color: RGB
    tolerance: int = 0


@dataclass(frozen=True, slots=True)
class PixelSearch:
    area: Rect | None = None
    mask: bytes | None = None
    timeout: float = 5.0
    cancel: Event | None = None


@dataclass(frozen=True, slots=True)
class CompareOptions:
    area: Rect | None = None
    mask: bytes | None = None
    tolerance: int = 0


@dataclass(frozen=True, slots=True)
class FrameComparison:
    frame: FrameRef
    area: Rect
    compared_pixels: int
    changed_pixels: int
    changed_bounds: Rect | None

    @property
    def changed_fraction(self) -> float:
        return self.changed_pixels / self.compared_pixels


@dataclass(frozen=True, slots=True)
class FilterOptions:
    area: Rect | None = None
    scale: float = 1.0
    contrast: float = 1.0
    grayscale: bool = False
    blur: bool = False


@dataclass(frozen=True, slots=True)
class ProcessedImage:
    source: FrameRef
    source_area: Rect
    width: int
    height: int
    pixels: bytes

    @property
    def stride_bytes(self) -> int:
        return self.width * 4


class _Operation:
    def __init__(self, timeout: float, cancel: Event | None) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise CaptureError(ErrorCode.INVALID_REQUEST, "Timeout must be finite and positive")
        self.deadline = monotonic() + timeout
        self.cancel = Event() if cancel is None else cancel

    def remaining(self) -> float:
        if self.cancel.is_set():
            raise CaptureError(ErrorCode.CANCELLED, "Vision operation was cancelled")
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise CaptureError(ErrorCode.EXECUTION_TIMEOUT, "Vision operation deadline expired")
        return remaining

    def check(self) -> None:
        self.remaining()


class PixelVision:
    """Operate on owned frame references in frame-local physical pixels."""

    def __init__(self, captures: CaptureService) -> None:
        self._captures = captures

    def read_pixel(self, owner: InstanceId, ref: FrameRef, at: Point) -> RGBA:
        with self._captures.borrow(owner, ref, validate_on_exit=True) as frame:
            if not _region(frame, None).contains(at):
                raise CaptureError(ErrorCode.INVALID_REQUEST, "Point is outside the frame")
            offset = at.y * frame.descriptor.stride_bytes + at.x * 4
            blue, green, red, alpha = frame.pixels[offset : offset + 4]
            return red, green, blue, alpha

    def find_color(
        self,
        owner: InstanceId,
        ref: FrameRef,
        color: RGB,
        *,
        tolerance: int = 0,
        search: PixelSearch = PixelSearch(),
    ) -> Point | NoMatch:
        return self.find_pattern(owner, ref, (PixelSample(0, 0, color, tolerance),), search)

    def find_pattern(
        self,
        owner: InstanceId,
        ref: FrameRef,
        samples: tuple[PixelSample, ...],
        search: PixelSearch = PixelSearch(),
    ) -> Point | NoMatch:
        operation = _Operation(search.timeout, search.cancel)
        operation.remaining()
        if not samples or len(samples) > 1024:
            raise CaptureError(
                ErrorCode.INVALID_REQUEST, "Expected between 1 and 1024 pixel samples"
            )
        for sample in samples:
            _validate_tolerance(sample.tolerance)
            if (
                not isinstance(sample.dx, int)
                or not isinstance(sample.dy, int)
                or len(sample.color) != 3
                or any(
                    not isinstance(channel, int) or not 0 <= channel <= 255
                    for channel in sample.color
                )
            ):
                raise CaptureError(ErrorCode.INVALID_REQUEST, "Invalid pattern offset or RGB color")
        with self._captures.borrow(owner, ref, validate_on_exit=True) as frame:
            result = _find_pattern(frame, samples, search, operation)
            operation.remaining()
            return result

    def compare(
        self,
        owner: InstanceId,
        previous: FrameRef,
        current: FrameRef,
        options: CompareOptions = CompareOptions(),
        *,
        timeout: float = 5.0,
        cancel: Event | None = None,
    ) -> FrameComparison:
        operation = _Operation(timeout, cancel)
        operation.remaining()
        with (
            self._captures.borrow(owner, previous, validate_on_exit=True) as before,
            self._captures.borrow(owner, current, validate_on_exit=True) as after,
        ):
            result = _compare_frames(before, after, options, operation)
            operation.remaining()
            return result

    def filter_frame(
        self,
        owner: InstanceId,
        ref: FrameRef,
        options: FilterOptions = FilterOptions(),
        *,
        timeout: float = 5.0,
        cancel: Event | None = None,
    ) -> ProcessedImage:
        operation = _Operation(timeout, cancel)
        operation.remaining()
        with self._captures.borrow(owner, ref, validate_on_exit=True) as frame:
            result = _filter(frame, options, operation)
            operation.remaining()
            return result


def _region(frame: Frame, area: Rect | None) -> Rect:
    bounds = Rect(
        0,
        0,
        frame.descriptor.width,
        frame.descriptor.height,
        CoordinateSpace(CoordinateOrigin.FRAME, frame.ref.frame_id),
    )
    return _validate_area(bounds, area)


def _validate_mask(area: Rect, mask: bytes | None) -> None:
    if mask is not None and (not isinstance(mask, bytes) or len(mask) != area.width * area.height):
        raise CaptureError(
            ErrorCode.INVALID_REQUEST, "Mask must have one byte per pixel in the area"
        )


def _validate_tolerance(tolerance: int) -> None:
    if not isinstance(tolerance, int) or not 0 <= tolerance <= 255:
        raise CaptureError(
            ErrorCode.INVALID_REQUEST, "Color tolerance must be an integer from 0 to 255"
        )


def _find_pattern(
    frame: Frame,
    samples: tuple[PixelSample, ...],
    search: PixelSearch,
    operation: _Operation,
) -> Point | NoMatch:
    area = _region(frame, search.area)
    mask = search.mask
    _validate_mask(area, mask)
    stride = frame.descriptor.stride_bytes
    pixels = frame.pixels
    min_x = min(0, *(sample.dx for sample in samples))
    max_x = max(0, *(sample.dx for sample in samples))
    min_y = min(0, *(sample.dy for sample in samples))
    max_y = max(0, *(sample.dy for sample in samples))
    left = area.left - min_x
    right = area.left + area.width - max_x
    top = area.top - min_y
    bottom = area.top + area.height - max_y
    prepared = tuple(
        (
            sample.dy * stride + sample.dx * 4,
            sample.dy * area.width + sample.dx,
            sample.color,
            sample.tolerance,
        )
        for sample in samples
    )
    exact = next((sample for sample in samples if sample.tolerance == 0), None)
    if exact is None:
        color_bytes, anchor_offset = b"", 0
    else:
        color_bytes = bytes(reversed(exact.color))
        anchor_offset = exact.dy * stride + exact.dx * 4
    columns = range(left, right)
    for y in range(top, bottom):
        operation.remaining()
        row = y * stride
        candidates = (
            columns
            if exact is None
            else _anchor_positions(
                pixels, color_bytes, row + anchor_offset, left, right - 1, operation.check
            )
        )
        for x in candidates:
            if (x - left) % 256 == 0:
                operation.remaining()
            anchor = row + x * 4
            mask_anchor = (y - area.top) * area.width + x - area.left
            for offset, mask_offset, (red, green, blue), tolerance in prepared:
                if mask is not None and not mask[mask_anchor + mask_offset]:
                    break
                source = anchor + offset
                if (
                    abs(pixels[source] - blue) > tolerance
                    or abs(pixels[source + 1] - green) > tolerance
                    or abs(pixels[source + 2] - red) > tolerance
                ):
                    break
            else:
                return Point(x, y, area.space)
    return NoMatch()


def _comparison_region(frame: Frame, options: CompareOptions) -> tuple[Rect, int]:
    _validate_tolerance(options.tolerance)
    area = _region(frame, options.area)
    _validate_mask(area, options.mask)
    count = area.width * area.height - (options.mask.count(0) if options.mask is not None else 0)
    if not count:
        raise CaptureError(ErrorCode.INVALID_REQUEST, "Comparison mask selects no pixels")
    return area, count


def _compare_frames(
    before: Frame,
    after: Frame,
    options: CompareOptions,
    operation: _Operation,
) -> FrameComparison:
    area, count = _comparison_region(after, options)
    first, second = before.descriptor, after.descriptor
    if (
        (options.area is None and (first.width, first.height) != (second.width, second.height))
        or area.left + area.width > first.width
        or area.top + area.height > first.height
    ):
        raise CaptureError(ErrorCode.INVALID_REQUEST, "Comparison area must fit in both frames")
    mask = options.mask
    changed = 0
    left, top = area.left + area.width, area.top + area.height
    right, bottom = area.left, area.top
    row_start, row_end = area.left * 4, (area.left + area.width) * 4
    for y in range(area.top, area.top + area.height):
        operation.remaining()
        first_row, second_row = y * first.stride_bytes, y * second.stride_bytes
        if (
            before.pixels[first_row + row_start : first_row + row_end]
            == after.pixels[second_row + row_start : second_row + row_end]
        ):
            continue
        mask_row = (y - area.top) * area.width
        for x in range(area.left, area.left + area.width):
            if (x - area.left) % 1024 == 0:
                operation.remaining()
            if mask is not None and not mask[mask_row + x - area.left]:
                continue
            a, b = first_row + x * 4, second_row + x * 4
            if (
                abs(before.pixels[a] - after.pixels[b]) > options.tolerance
                or abs(before.pixels[a + 1] - after.pixels[b + 1]) > options.tolerance
                or abs(before.pixels[a + 2] - after.pixels[b + 2]) > options.tolerance
            ):
                changed += 1
                left, top = min(left, x), min(top, y)
                right, bottom = max(right, x), max(bottom, y)
    bounds = Rect(left, top, right - left + 1, bottom - top + 1, area.space) if changed else None
    return FrameComparison(after.ref, area, count, changed, bounds)


def _filter(frame: Frame, options: FilterOptions, operation: _Operation) -> ProcessedImage:
    if not 0 < options.scale <= _MAX_FILTER_PIXELS or not 0 <= options.contrast <= 16:
        raise CaptureError(
            ErrorCode.INVALID_REQUEST, "Expected positive scale and contrast from 0 to 16"
        )
    area = _region(frame, options.area)
    width = max(1, math.floor(area.width * options.scale + 0.5))
    height = max(1, math.floor(area.height * options.scale + 0.5))
    if width * height > _MAX_FILTER_PIXELS:
        raise CaptureError(ErrorCode.FRAME_MEMORY_LIMIT, "Filtered image exceeds the pixel limit")
    lookup = bytes(
        max(0, min(255, round(128 + (value - 128) * options.contrast))) for value in range(256)
    )
    pixels = bytearray(width * height * 4)
    stride = frame.descriptor.stride_bytes
    copy_rows = (
        (width, height) == (area.width, area.height)
        and options.contrast == 1
        and not options.grayscale
    )
    row_bytes = width * 4
    for y in range(height):
        operation.remaining()
        row = (area.top + y * area.height // height) * stride
        if copy_rows:
            start = row + area.left * 4
            pixels[y * row_bytes : (y + 1) * row_bytes] = frame.pixels[start : start + row_bytes]
            continue
        for x in range(width):
            if x % 1024 == 0:
                operation.remaining()
            source = row + (area.left + x * area.width // width) * 4
            blue, green, red, alpha = frame.pixels[source : source + 4]
            if options.grayscale:
                blue = green = red = (77 * red + 150 * green + 29 * blue + 128) // 256
            at = (y * width + x) * 4
            pixels[at : at + 4] = bytes((lookup[blue], lookup[green], lookup[red], alpha))
    if options.blur:
        pixels = _blur(pixels, width, height, operation)
    return ProcessedImage(frame.ref, area, width, height, bytes(pixels))


def _blur(pixels: bytearray, width: int, height: int, operation: _Operation) -> bytearray:
    result = bytearray(pixels)
    for y in range(height):
        operation.remaining()
        for x in range(width):
            if x % 1024 == 0:
                operation.remaining()
            total_b = total_g = total_r = count = 0
            for row in range(max(0, y - 1), min(height, y + 2)):
                for col in range(max(0, x - 1), min(width, x + 2)):
                    at = (row * width + col) * 4
                    total_b += pixels[at]
                    total_g += pixels[at + 1]
                    total_r += pixels[at + 2]
                    count += 1
            at = (y * width + x) * 4
            result[at : at + 3] = bytes(
                (total + count // 2) // count for total in (total_b, total_g, total_r)
            )
    return result

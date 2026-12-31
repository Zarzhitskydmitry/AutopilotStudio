"""Local BMP template search against an owned capture frame."""

import math
from array import array
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from threading import Event, Lock
from time import monotonic

from ._bmp import MAX_FILE_BYTES, MAX_PIXELS, BitmapError, decode_bmp
from .capture import CaptureError, CaptureService, _validate_area
from .contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    Frame,
    FrameRef,
    InstanceId,
    LowConfidence,
    Match,
    NoMatch,
    OperationError,
    Rect,
)


@dataclass(frozen=True, slots=True)
class Template:
    """BMP bytes and an optional row-major 8-bit mask in the original dimensions."""

    bmp: bytes
    mask: bytes | None = None
    scale: float = 1.0
    rotation: float = 0.0  # Clockwise degrees.


@dataclass(frozen=True, slots=True)
class SearchOptions:
    """Search area in frame coordinates, score threshold, and operation deadline."""

    area: Rect | None = None
    threshold: float = 1.0
    timeout: float | None = 5.0
    cancel: Event | None = None


@dataclass(frozen=True, slots=True)
class TemplateMatch(Match):
    score: float = 1.0
    template_index: int = 0


type _Failure = NoMatch | LowConfidence | OperationError
type _Results = tuple[TemplateMatch, ...] | _Failure


@dataclass(frozen=True, slots=True)
class _Prepared:
    width: int
    height: int
    xs: array[int]
    ys: array[int]
    colors: bytes
    weights: array[int]
    max_error: int

    @property
    def size_bytes(self) -> int:
        return (
            len(self.colors)
            + len(self.xs) * self.xs.itemsize
            + len(self.ys) * self.ys.itemsize
            + len(self.weights) * self.weights.itemsize
        )


class TemplateMatcher:
    """Search captured frames and share an LRU of prepared templates across queries."""

    def __init__(
        self,
        captures: CaptureService,
        *,
        cache_entries: int = 64,
        cache_bytes: int = 16 * 1024 * 1024,
        max_matches: int = 10_000,
    ) -> None:
        if min(cache_entries, cache_bytes, max_matches) <= 0:
            raise ValueError("Template cache and result limits must be positive")
        self._captures = captures
        self._cache_entries = cache_entries
        self._cache_bytes = cache_bytes
        self._max_matches = max_matches
        self._cache: OrderedDict[Template, tuple[_Prepared, int]] = OrderedDict()
        self._cached_bytes = 0
        self._lock = Lock()

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()
            self._cached_bytes = 0

    def find_one(
        self,
        owner: InstanceId,
        frame: FrameRef,
        template: Template,
        options: SearchOptions = SearchOptions(),
    ) -> TemplateMatch | _Failure:
        return self.find_any(owner, frame, (template,), options)

    def find_any(
        self,
        owner: InstanceId,
        frame: FrameRef,
        templates: tuple[Template, ...],
        options: SearchOptions = SearchOptions(),
    ) -> TemplateMatch | _Failure:
        result = self._search(owner, frame, templates, options, all_matches=False)
        return result[0] if isinstance(result, tuple) else result

    def find_all(
        self,
        owner: InstanceId,
        frame: FrameRef,
        template: Template,
        options: SearchOptions = SearchOptions(),
    ) -> _Results:
        return self._search(owner, frame, (template,), options, all_matches=True)

    def _search(
        self,
        owner: InstanceId,
        ref: FrameRef,
        templates: tuple[Template, ...],
        options: SearchOptions,
        *,
        all_matches: bool,
    ) -> _Results:
        if not templates or not 0 <= options.threshold <= 1:
            return OperationError(
                ErrorCode.INVALID_REQUEST, "Expected templates and a score from 0 to 1"
            )
        if options.timeout is not None and (
            not math.isfinite(options.timeout) or options.timeout <= 0
        ):
            return OperationError(ErrorCode.INVALID_REQUEST, "Timeout must be finite and positive")
        deadline = math.inf if options.timeout is None else monotonic() + options.timeout

        def check() -> None:
            if options.cancel is not None and options.cancel.is_set():
                raise CaptureError(ErrorCode.CANCELLED, "Template search was cancelled")
            if monotonic() >= deadline:
                raise CaptureError(ErrorCode.EXECUTION_TIMEOUT, "Template search deadline expired")

        try:
            check()
            with self._captures.borrow(owner, ref, validate_on_exit=True) as frame:
                result = self._search_frame(frame, templates, options, check, all_matches)
                check()
                return result
        except (BitmapError, CaptureError) as error:
            return OperationError(error.code, str(error))

    def _search_frame(
        self,
        frame: Frame,
        templates: tuple[Template, ...],
        options: SearchOptions,
        check: Callable[[], None],
        all_matches: bool,
    ) -> _Results:
        space = CoordinateSpace(CoordinateOrigin.FRAME, frame.ref.frame_id)
        area = _validate_area(
            Rect(0, 0, frame.descriptor.width, frame.descriptor.height, space), options.area
        )
        matches: list[TemplateMatch] = []
        best_score = -1.0
        fits = False
        for index, template in enumerate(templates):
            check()
            prepared = self._prepared(template, check)
            if prepared.width > area.width or prepared.height > area.height:
                continue
            fits = True
            for x, y, score in _scan(frame, area, prepared, options.threshold, check):
                if score >= options.threshold and (all_matches or score > best_score):
                    match = TemplateMatch(
                        frame.ref, Rect(x, y, prepared.width, prepared.height, space), score, index
                    )
                    if all_matches:
                        if len(matches) >= self._max_matches:
                            raise CaptureError(
                                ErrorCode.QUEUE_FULL, "Template match result limit reached"
                            )
                        matches.append(match)
                    elif score == 1:
                        return (match,)
                    else:
                        matches[:] = [match]
                best_score = max(best_score, score)
        if matches:
            return tuple(sorted(matches, key=lambda match: -match.score))
        if fits and options.threshold < 1:
            return LowConfidence(best_score)
        return NoMatch()

    def _prepared(self, template: Template, check: Callable[[], None]) -> _Prepared:
        if (
            not isinstance(template.bmp, bytes)
            or len(template.bmp) > MAX_FILE_BYTES
            or (
                template.mask is not None
                and (not isinstance(template.mask, bytes) or len(template.mask) > MAX_PIXELS)
            )
            or not 0 < template.scale <= MAX_PIXELS
            or not math.isfinite(template.rotation)
        ):
            raise BitmapError("Invalid BMP, mask or template transform")
        with self._lock:
            entry = self._cache.get(template)
            if entry is not None:
                self._cache.move_to_end(template)
                return entry[0]
        prepared = _prepare(template, check)
        size = len(template.bmp) + len(template.mask or b"") + prepared.size_bytes
        if size > self._cache_bytes:
            return prepared
        with self._lock:
            entry = self._cache.get(template)
            if entry is not None:
                self._cache.move_to_end(template)
                return entry[0]
            while (
                len(self._cache) >= self._cache_entries
                or self._cached_bytes + size > self._cache_bytes
            ):
                _, (_, evicted) = self._cache.popitem(last=False)
                self._cached_bytes -= evicted
            self._cache[template] = prepared, size
            self._cached_bytes += size
            return prepared


def _prepare(template: Template, check: Callable[[], None]) -> _Prepared:
    width, height, pixels = decode_bmp(template.bmp, check)
    if template.mask is not None and len(template.mask) != width * height:
        raise BitmapError("Mask dimensions do not match the BMP")
    scaled_w = max(1, math.floor(width * template.scale + 0.5))
    scaled_h = max(1, math.floor(height * template.scale + 0.5))
    angle = math.radians(template.rotation % 360)
    cosine, sine = math.cos(angle), math.sin(angle)
    out_w = 1 + math.ceil(abs(cosine) * (scaled_w - 1) + abs(sine) * (scaled_h - 1) - 1e-9)
    out_h = 1 + math.ceil(abs(sine) * (scaled_w - 1) + abs(cosine) * (scaled_h - 1) - 1e-9)
    if out_w * out_h > MAX_PIXELS:
        raise BitmapError("Transformed template exceeds the pixel limit")
    xs: array[int] = array("I")
    ys: array[int] = array("I")
    weights: array[int] = array("H")
    colors = bytearray()
    for y in range(out_h):
        check()
        dy = y + 0.5 - out_h / 2
        for x in range(out_w):
            if x and x % 1024 == 0:
                check()
            dx = x + 0.5 - out_w / 2
            px = math.floor(dx * cosine + dy * sine + scaled_w / 2 + 1e-9)
            py = math.floor(-dx * sine + dy * cosine + scaled_h / 2 + 1e-9)
            if not (0 <= px < scaled_w and 0 <= py < scaled_h):
                continue
            pixel = (py * height // scaled_h) * width + px * width // scaled_w
            start = pixel * 4
            weight = pixels[start + 3] * (255 if template.mask is None else template.mask[pixel])
            if weight:
                xs.append(x)
                ys.append(y)
                weights.append(weight)
                colors.extend(pixels[start : start + 3])
    if not weights:
        raise BitmapError("Template mask and alpha leave no pixels to compare")
    return _Prepared(out_w, out_h, xs, ys, bytes(colors), weights, sum(weights) * 765)


def _scan(
    frame: Frame, area: Rect, template: _Prepared, threshold: float, check: Callable[[], None]
) -> Iterator[tuple[int, int, float]]:
    stride = frame.descriptor.stride_bytes
    pixels = frame.pixels
    offsets: array[int] = array("Q")
    for index, (x, y) in enumerate(zip(template.xs, template.ys, strict=True)):
        if index % 1024 == 0:
            check()
        offsets.append(y * stride + x * 4)
    right = area.left + area.width - template.width
    bottom = area.top + area.height - template.height
    best_loss = template.max_error + 1
    threshold_loss = math.ceil((1 - threshold) * template.max_error)
    anchor = template.colors[:3]
    for y in range(area.top, bottom + 1):
        check()
        row = y * stride
        if threshold == 1:
            candidates = _anchor_positions(
                pixels, anchor, row + offsets[0], area.left, right, check
            )
        else:
            candidates = iter(range(area.left, right + 1))
        for index, x in enumerate(candidates):
            if index % 256 == 0:
                check()
            cutoff = 0 if threshold == 1 else max(threshold_loss, best_loss)
            loss = _loss(pixels, row + x * 4, offsets, template, cutoff, check)
            if loss is not None and (loss <= threshold_loss or loss < best_loss):
                best_loss = min(best_loss, loss)
                yield x, y, 1 - loss / template.max_error


def _anchor_positions(
    pixels: bytes, anchor: bytes, base: int, left: int, right: int, check: Callable[[], None]
) -> Iterator[int]:
    at = base + left * 4
    limit = base + right * 4 + len(anchor)
    while at < limit:
        check()
        match = pixels.find(anchor, at, limit)
        if match < 0:
            return
        pixel, misaligned = divmod(match - base, 4)
        if not misaligned:
            yield pixel
        at = base + (pixel + 1) * 4


def _loss(
    pixels: bytes,
    start: int,
    offsets: array[int],
    template: _Prepared,
    cutoff: int,
    check: Callable[[], None],
) -> int | None:
    loss = 0
    colors = template.colors
    for index, offset in enumerate(offsets):
        if index % 1024 == 0:
            check()
        source, target = start + offset, index * 3
        if cutoff == 0:
            if pixels[source : source + 3] != colors[target : target + 3]:
                return None
        else:
            loss += template.weights[index] * (
                abs(pixels[source] - colors[target])
                + abs(pixels[source + 1] - colors[target + 1])
                + abs(pixels[source + 2] - colors[target + 2])
            )
            if loss > cutoff:
                return None
    return loss

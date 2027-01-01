"""Local capture, bounded reuse of frames, and explicit export."""

import math
import sys
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from threading import TIMEOUT_MAX, Condition, Event, Lock, Thread
from time import monotonic
from types import TracebackType
from typing import Protocol, Self, runtime_checkable
from uuid import uuid4

from .contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    Frame,
    FrameDescriptor,
    FrameId,
    FrameRef,
    InstanceId,
    OperationError,
    Rect,
    Window,
)
from .windows import WindowDetails, WindowError, WindowManager, WindowState

_SCREEN = CoordinateSpace(CoordinateOrigin.SCREEN)
_MIB = 1024 * 1024


class CaptureMethod(StrEnum):
    AUTO = "auto"
    GDI = "gdi"
    DXGI = "dxgi"
    WGC = "wgc"


_METHODS = (CaptureMethod.WGC, CaptureMethod.DXGI, CaptureMethod.GDI)
_SWITCH_ERRORS = (ErrorCode.UNSUPPORTED, ErrorCode.DEVICE_LOST)


@dataclass(frozen=True, slots=True)
class CaptureAttempt:
    method: str
    error: OperationError | None = None


@dataclass(frozen=True, slots=True)
class CaptureCompatibility:
    method: CaptureMethod
    compatible: bool
    reason: str | None = None


class CaptureError(WindowError):
    """Capture or frame storage failure with an application error code."""

    def __init__(
        self, code: ErrorCode, message: str, *, attempts: tuple[CaptureAttempt, ...] = ()
    ) -> None:
        super().__init__(code, message)
        self.attempts = attempts


class CaptureBackend(Protocol):
    name: str

    def desktop(self) -> Rect: ...
    def monitors(self) -> tuple[Rect, ...]: ...
    def window_bounds(self, handle: int) -> Rect: ...
    def verify_window(self, handle: int, bounds: Rect) -> None: ...
    def grab(self, bounds: Rect, *, check: Callable[[], None], deadline: float) -> bytes: ...
    def close(self) -> None: ...


@runtime_checkable
class _WindowCaptureBackend(Protocol):
    def grab_window(
        self, handle: int, bounds: Rect, *, check: Callable[[], None], deadline: float
    ) -> bytes: ...


@dataclass(slots=True)
class _CachedFrame:
    owner: InstanceId
    frame: Frame
    expires: float
    attempts: tuple[CaptureAttempt, ...]
    pins: int = 0
    revoked: bool = False


@dataclass(frozen=True, slots=True)
class _Target:
    bounds: Rect
    source: str
    source_bounds: Rect
    window_details: WindowDetails | None = None


class CaptureService:
    """One local capture service per dispatcher. Call close to retire its frame store."""

    def __init__(
        self,
        windows: WindowManager,
        backend: CaptureBackend | None = None,
        *,
        method: CaptureMethod | None = None,
        allowed_methods: tuple[CaptureMethod, ...] | None = None,
        total_bytes: int = 256 * _MIB,
        owner_bytes: int = 64 * _MIB,
        ttl: float = 10,
        max_fps: float = 30,
    ) -> None:
        if not 0 < owner_bytes <= total_bytes or not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("Invalid frame memory limits or lifetime")
        if not math.isfinite(max_fps) or max_fps <= 0 or not math.isfinite(1 / max_fps):
            raise ValueError("Expected finite positive FPS")
        if backend is not None and method is not None:
            raise ValueError("Specify a capture method or a backend")
        self._automatic = method == CaptureMethod.AUTO
        if allowed_methods is not None and (
            not self._automatic or not allowed_methods or set(allowed_methods).difference(_METHODS)
        ):
            raise ValueError("AUTO requires a nonempty allowlist of native methods when specified")
        self._allowed = frozenset(_METHODS if allowed_methods is None else allowed_methods)
        if backend is None:
            backend = _create_backend(
                CaptureMethod.GDI if self._automatic or method is None else method
            )
        self._windows = windows
        self._backend = backend
        self._backends: dict[CaptureMethod, CaptureBackend] = (
            {CaptureMethod.GDI: backend} if self._automatic else {}
        )
        self._total_limit = total_bytes
        self._owner_limit = owner_bytes
        self._ttl = ttl
        self._interval = 1 / max_fps
        self._next_capture = 0.0
        self._capture_lock = Lock()
        self._condition = Condition()
        self._frames: OrderedDict[FrameId, _CachedFrame] = OrderedDict()
        self._reserved = 0
        self._stopped: set[InstanceId] = set()
        self._closed = False
        self._backend_closed = False
        self._reaper = Thread(target=self._expire, name="frame-expiry", daemon=True)
        self._reaper.start()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def cached_bytes(self) -> int:
        with self._condition:
            self._purge()
            return self._reserved + sum(
                entry.frame.descriptor.size_bytes for entry in self._frames.values()
            )

    def monitors(self) -> tuple[Rect, ...]:
        return self._backend.monitors()

    def compatibility(
        self,
        *,
        window: Window | None = None,
        area: Rect | None = None,
        monitor: Rect | None = None,
        client_only: bool = False,
    ) -> tuple[CaptureCompatibility, ...]:
        """Check source geometry and selection policy without opening capture sessions."""
        target = self._target(window, area, monitor, client_only)
        return self._compatibility(target, self.monitors() if window is None else ())

    def attempts(self, owner: InstanceId, ref: FrameRef) -> tuple[CaptureAttempt, ...]:
        """Return the chosen method and any earlier failure for this cached frame."""
        with self._condition:
            return self._entry(owner, ref).attempts

    def capture(
        self,
        owner: InstanceId,
        *,
        window: Window | None = None,
        area: Rect | None = None,
        monitor: Rect | None = None,
        client_only: bool = False,
        timeout: float | None = None,
        cancel: Event | None = None,
    ) -> FrameRef:
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Capture timeout must be finite and positive")
        deadline = math.inf if timeout is None else monotonic() + timeout
        cancel = Event() if cancel is None else cancel

        def check() -> None:
            with self._condition:
                self._check_owner(owner)
            if cancel.is_set():
                raise CaptureError(ErrorCode.CANCELLED, "Capture was cancelled")
            if monotonic() >= deadline:
                raise CaptureError(ErrorCode.EXECUTION_TIMEOUT, "Capture deadline expired")

        while True:
            check()
            if self._capture_lock.acquire(timeout=min(0.02, max(0, deadline - monotonic()))):
                break
        try:
            while (remaining := self._next_capture - monotonic()) > 0:
                check()
                cancel.wait(min(remaining, 0.02, max(0, deadline - monotonic())))
            check()
            attempts: list[CaptureAttempt] = []
            try:
                target = self._target(window, area, monitor, client_only)
                bounds = target.bounds
                details = target.window_details
                stride = bounds.width * 4
                size = stride * bounds.height
                layout = self.monitors() if self._automatic and window is None else None
                methods: list[CaptureMethod | None] = [None]
                if self._automatic:
                    compatibility = self._compatibility(target, layout or ())
                    methods = [entry.method for entry in compatibility if entry.compatible]
                    if not methods:
                        reason = " | ".join(
                            f"{entry.method}: {entry.reason}" for entry in compatibility
                        )
                        raise CaptureError(ErrorCode.UNSUPPORTED, reason)
                for index, method in enumerate(methods):
                    check()
                    if layout is not None:
                        self._verify_desktop(target, monitor, layout)
                    name = str(method) if method is not None else self._backend.name
                    try:
                        backend = self._get_backend(method)
                        if window is not None:
                            backend.verify_window(window.handle, bounds)
                        with self._reservation(owner, size):
                            check()
                            self._next_capture = monotonic() + self._interval
                            if window is not None and isinstance(backend, _WindowCaptureBackend):
                                pixels = backend.grab_window(
                                    window.handle, bounds, check=check, deadline=deadline
                                )
                            else:
                                pixels = backend.grab(bounds, check=check, deadline=deadline)
                            captured_at = datetime.now(timezone.utc)
                            captured = monotonic()
                            check()
                            if window is not None and details is not None:
                                self._verify_target(window, target, details, client_only, backend)
                            else:
                                self._verify_desktop(target, monitor, layout)
                            if len(pixels) != size:
                                raise CaptureError(
                                    ErrorCode.TARGET_UNAVAILABLE, "Incomplete capture pixel buffer"
                                )
                            ref = FrameRef(
                                FrameId(uuid4()),
                                captured_at,
                                f"{backend.name}:{target.source}",
                                bounds,
                                window.window_id if window is not None else None,
                                details.window.dpi if details is not None else None,
                            )
                            frame = Frame(
                                ref,
                                FrameDescriptor(
                                    ref.frame_id, bounds.width, bounds.height, stride, size
                                ),
                                pixels,
                            )
                            with self._condition:
                                check()
                                self._frames[ref.frame_id] = _CachedFrame(
                                    owner,
                                    frame,
                                    captured + self._ttl,
                                    (*attempts, CaptureAttempt(name)),
                                )
                                self._reserved = 0
                                self._condition.notify_all()
                            return ref
                    except WindowError as error:
                        attempts.append(
                            CaptureAttempt(name, OperationError(error.code, str(error)))
                        )
                        if error.code not in _SWITCH_ERRORS or index + 1 == len(methods):
                            raise
                raise AssertionError("Capture requires at least one backend")
            except WindowError as error:
                if isinstance(error, CaptureError) and not attempts:
                    raise
                raise CaptureError(error.code, str(error), attempts=tuple(attempts)) from error
        finally:
            self._capture_lock.release()

    @contextmanager
    def borrow(
        self, owner: InstanceId, ref: FrameRef, *, validate_on_exit: bool = False
    ) -> Iterator[Frame]:
        with self._condition:
            entry = self._entry(owner, ref)
            entry.pins += 1
            self._frames.move_to_end(ref.frame_id)
        try:
            yield entry.frame
            if validate_on_exit:
                with self._condition:
                    self._check_owner(owner)
                    if entry.revoked:
                        raise CaptureError(ErrorCode.STALE_FRAME, "Frame access was revoked")
        finally:
            with self._condition:
                entry.pins -= 1
                self._purge()
                self._condition.notify_all()

    def describe(self, owner: InstanceId, ref: FrameRef) -> FrameDescriptor:
        with self.borrow(owner, ref) as frame:
            return frame.descriptor

    def pixels(self, owner: InstanceId, ref: FrameRef) -> bytes:
        with self.borrow(owner, ref) as frame:
            return memoryview(frame.pixels).tobytes()

    def changed(self, owner: InstanceId, previous: FrameRef, current: FrameRef) -> bool:
        with self.borrow(owner, previous) as before, self.borrow(owner, current) as after:
            return (
                before.ref.source,
                before.ref.bounds,
                before.ref.window_id,
                before.ref.dpi,
                before.pixels,
            ) != (
                after.ref.source,
                after.ref.bounds,
                after.ref.window_id,
                after.ref.dpi,
                after.pixels,
            )

    def export(
        self,
        owner: InstanceId,
        ref: FrameRef,
        path: Path,
        *,
        authorize: Callable[[Path], bool] | None = None,
        before_publish: Callable[[], None] | None = None,
    ) -> None:
        with self.borrow(owner, ref) as frame:
            destination = path.resolve()
            if authorize is None or not authorize(destination):
                raise CaptureError(
                    ErrorCode.ACCESS_DENIED, "Frame export needs a destination grant"
                )
            if sys.platform != "win32":
                raise CaptureError(ErrorCode.UNSUPPORTED, "GDI+ export requires Windows")
            from ._image_win32 import save_frame

            save_frame(frame, destination, before_publish=before_publish)

    def release(self, owner: InstanceId, ref: FrameRef) -> None:
        with self._condition:
            self._entry(owner, ref).revoked = True
            self._purge()
            self._condition.notify_all()

    def release_owner(self, owner: InstanceId) -> None:
        with self._condition:
            self._stopped.add(owner)
            for entry in self._frames.values():
                if entry.owner == owner:
                    entry.revoked = True
            self._purge()
            self._condition.notify_all()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._purge()
            self._condition.notify_all()
        self._reaper.join()
        # A native copy may still be returning after cancellation.
        with self._capture_lock:
            if not self._backend_closed:
                self._backend_closed = True
                with ExitStack() as cleanup:
                    for backend in self._backends.values() if self._automatic else (self._backend,):
                        cleanup.callback(backend.close)

    def forget_owner(self, owner: InstanceId) -> None:
        """Forget a retired owner once all its operations have stopped."""
        with self._condition:
            self._stopped.discard(owner)

    def _get_backend(self, method: CaptureMethod | None) -> CaptureBackend:
        if method is None:
            return self._backend
        if method not in self._backends:
            self._backends[method] = _create_backend(method)
        return self._backends[method]

    def _compatibility(
        self, target: _Target, monitors: tuple[Rect, ...]
    ) -> tuple[CaptureCompatibility, ...]:
        window = target.window_details is not None
        single_monitor = any(_contains(monitor, target.bounds) for monitor in monitors)
        entries = []
        for method in _METHODS:
            reason = None
            if self._automatic and method not in self._allowed:
                reason = "Method excluded by allowed_methods"
            elif window and method == CaptureMethod.DXGI:
                reason = "DXGI does not capture an individual window"
            elif not window and not single_monitor and method != CaptureMethod.GDI:
                reason = "Capture area must fit in one monitor"
            elif self._automatic and method == CaptureMethod.GDI and (window or single_monitor):
                reason = "GDI requires explicit selection for an individual window or monitor"
            entries.append(CaptureCompatibility(method, reason is None, reason))
        return tuple(entries)

    def _target(
        self, window: Window | None, area: Rect | None, monitor: Rect | None, client_only: bool
    ) -> _Target:
        if window is not None:
            if monitor is not None:
                raise CaptureError(ErrorCode.INVALID_REQUEST, "Select a window or a monitor")
            details = self._windows.inspect(window)
            base = self._visible_bounds(window, details, client_only)
            if area is not None:
                area = self._windows.convert_rect(window, area, _SCREEN)
            return _Target(_validate_area(base, area), "window", base, details)
        if client_only:
            raise CaptureError(ErrorCode.INVALID_REQUEST, "Client geometry requires a window")
        desktop = self._backend.desktop()
        if monitor is not None:
            if monitor not in self.monitors():
                raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Monitor is unavailable")
            return _Target(_validate_area(monitor, area), "monitor", desktop)
        source = "area" if area is not None else "desktop"
        return _Target(_validate_area(desktop, area), source, desktop)

    def _visible_bounds(self, window: Window, details: WindowDetails, client_only: bool) -> Rect:
        if details.state in (WindowState.HIDDEN, WindowState.MINIMIZED):
            raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Window is hidden or minimized")
        if client_only:
            assert details.client_screen_bounds is not None
            return details.client_screen_bounds
        return self._backend.window_bounds(window.handle)

    def _verify_target(
        self,
        window: Window,
        target: _Target,
        before: WindowDetails,
        client_only: bool,
        backend: CaptureBackend,
    ) -> None:
        after = self._windows.inspect(window)
        current = self._visible_bounds(window, after, client_only)
        if (before.window, before.bounds, before.client_screen_bounds) != (
            after.window,
            after.bounds,
            after.client_screen_bounds,
        ) or current != target.source_bounds:
            raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Window geometry or DPI changed")
        backend.verify_window(window.handle, target.bounds)

    def _verify_desktop(
        self, target: _Target, monitor: Rect | None, layout: tuple[Rect, ...] | None
    ) -> None:
        if self._backend.desktop() != target.source_bounds:
            raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Desktop geometry changed")
        if layout is not None or monitor is not None:
            current = self.monitors()
            if (layout is not None and current != layout) or (
                monitor is not None and monitor not in current
            ):
                raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Monitor layout changed")

    def _check_owner(self, owner: InstanceId) -> None:
        if self._closed or owner in self._stopped:
            raise CaptureError(ErrorCode.CANCELLED, "Frame access was stopped")

    def _entry(self, owner: InstanceId, ref: FrameRef) -> _CachedFrame:
        self._check_owner(owner)
        self._purge()
        entry = self._frames.get(ref.frame_id)
        if entry is None or entry.revoked or entry.expires <= monotonic() or entry.frame.ref != ref:
            raise CaptureError(ErrorCode.STALE_FRAME, "Frame reference is no longer available")
        if entry.owner != owner:
            raise CaptureError(ErrorCode.ACCESS_DENIED, "Frame belongs to another instance")
        return entry

    @contextmanager
    def _reservation(self, owner: InstanceId, size: int) -> Iterator[None]:
        with self._condition:
            self._check_owner(owner)
            self._purge()
            own = sum(
                e.frame.descriptor.size_bytes for e in self._frames.values() if e.owner == owner
            )
            total = sum(e.frame.descriptor.size_bytes for e in self._frames.values())
            victims: set[FrameId] = set()
            for key, entry in self._frames.items():
                if own <= self._owner_limit - size:
                    break
                if entry.owner == owner and not entry.pins:
                    victims.add(key)
                    own -= entry.frame.descriptor.size_bytes
                    total -= entry.frame.descriptor.size_bytes
            for key, entry in self._frames.items():
                if total <= self._total_limit - size:
                    break
                if key not in victims and not entry.pins:
                    victims.add(key)
                    total -= entry.frame.descriptor.size_bytes
            if own + size > self._owner_limit or total + size > self._total_limit:
                raise CaptureError(ErrorCode.FRAME_MEMORY_LIMIT, "Frame memory limit reached")
            for key in victims:
                del self._frames[key]
            self._reserved = size
        try:
            yield
        finally:
            with self._condition:
                self._reserved = 0
                self._condition.notify_all()

    def _purge(self) -> None:
        now = monotonic()
        expired = [
            key
            for key, entry in self._frames.items()
            if not entry.pins and (self._closed or entry.revoked or entry.expires <= now)
        ]
        for key in expired:
            del self._frames[key]

    def _expire(self) -> None:
        with self._condition:
            while not self._closed:
                self._purge()
                next_expiry = min(
                    (entry.expires for entry in self._frames.values() if not entry.pins),
                    default=math.inf,
                )
                timeout = (
                    None
                    if next_expiry == math.inf
                    else min(TIMEOUT_MAX, max(0, next_expiry - monotonic()))
                )
                self._condition.wait(timeout)


def _create_backend(method: CaptureMethod) -> CaptureBackend:
    if sys.platform != "win32":
        raise CaptureError(ErrorCode.UNSUPPORTED, "Desktop capture requires Windows")
    if method == CaptureMethod.DXGI:
        from ._dxgi_win32 import DXGICapture

        return DXGICapture()
    if method == CaptureMethod.WGC:
        from ._wgc_win32 import WindowsGraphicsCapture

        return WindowsGraphicsCapture()
    if method == CaptureMethod.GDI:
        from ._capture_win32 import GDICapture

        return GDICapture()
    raise CaptureError(ErrorCode.UNSUPPORTED, "Unknown capture method")


def _contains(outer: Rect, inner: Rect) -> bool:
    return (
        outer.space == inner.space
        and outer.left <= inner.left <= inner.left + inner.width <= outer.left + outer.width
        and outer.top <= inner.top <= inner.top + inner.height <= outer.top + outer.height
    )


def _validate_area(base: Rect, area: Rect | None) -> Rect:
    bounds = base if area is None else area
    if not bounds.width or not bounds.height or not _contains(base, bounds):
        raise CaptureError(ErrorCode.INVALID_REQUEST, "Capture area is empty or outside its source")
    return bounds

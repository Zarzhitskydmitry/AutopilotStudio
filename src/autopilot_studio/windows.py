"""Discover windows and manage explicit bindings."""

import sys
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from threading import RLock
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID, uuid4

from .contracts import CoordinateOrigin, CoordinateSpace, ErrorCode, Point, Rect, Window

_Bounds = tuple[int, int, int, int]
_SCREEN = CoordinateSpace(CoordinateOrigin.SCREEN)


@dataclass(frozen=True, slots=True)
class ProcessInfo:
    pid: int
    executable: str
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class WindowCandidate:
    handle: int
    thread_id: int
    process: ProcessInfo
    title: str

    def same_owner(self, other: WindowCandidate) -> bool:
        return (
            self.handle == other.handle
            and self.thread_id == other.thread_id
            and self.process.pid == other.process.pid
            and self.process.created_at is not None
            and self.process.created_at == other.process.created_at
        )


class WindowState(StrEnum):
    NORMAL = "normal"
    MINIMIZED = "minimized"
    MAXIMIZED = "maximized"
    HIDDEN = "hidden"


@dataclass(frozen=True, slots=True)
class WindowDetails:
    window: Window
    title: str
    bounds: Rect
    state: WindowState
    client_screen_bounds: Rect | None = None


class WindowError(RuntimeError):
    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


class _WindowBackend(Protocol):
    def list_processes(self) -> tuple[ProcessInfo, ...]: ...
    def process(self, pid: int) -> ProcessInfo | None: ...
    def window_handles(self) -> tuple[int, ...]: ...
    def candidate(self, handle: int, *, include_title: bool = True) -> WindowCandidate | None: ...
    def cursor_window(self) -> int | None: ...
    def bind(self, handle: int, marker: UUID) -> None: ...
    def has_marker(self, handle: int, marker: UUID) -> bool: ...
    def unbind(self, handle: int, marker: UUID) -> None: ...
    def geometry(self, handle: int) -> tuple[_Bounds, _Bounds, int, WindowState]: ...
    def move_resize(self, handle: int, bounds: Rect) -> None: ...
    def show(self, handle: int, state: WindowState) -> None: ...


class WindowManager:
    """Keep live bindings in one Windows session. Release them when no longer needed."""

    def __init__(self, backend: _WindowBackend | None = None) -> None:
        if backend is None:
            if sys.platform != "win32":
                raise WindowError(ErrorCode.UNSUPPORTED, "Window management requires Windows")
            from ._win32 import Win32Backend

            backend = Win32Backend()
        self._backend = backend
        self._bindings: dict[UUID, WindowCandidate] = {}
        self._lock = RLock()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def find_processes(
        self, *, pid: int | None = None, exe: str | None = None
    ) -> tuple[ProcessInfo, ...]:
        _check_identifier(pid, (1 << 32) - 1, "PID")
        return tuple(
            process
            for process in self._backend.list_processes()
            if _matches_process(process, pid, exe)
        )

    def select_process(self, pid: int) -> ProcessInfo:
        """Read the identity of the current process with the explicitly selected PID."""
        _check_identifier(pid, (1 << 32) - 1, "PID")
        process = self._backend.process(pid)
        if process is None or process.created_at is None:
            raise WindowError(ErrorCode.TARGET_UNAVAILABLE, "Process identity is unavailable")
        return process

    def find_windows(
        self,
        *,
        title: str | None = None,
        pid: int | None = None,
        hwnd: int | None = None,
        exe: str | None = None,
    ) -> tuple[WindowCandidate, ...]:
        """Find top-level candidates with all filters applied. Title is a substring."""
        _check_identifier(pid, (1 << 32) - 1, "PID")
        _check_identifier(hwnd, (1 << 64) - 1, "HWND")
        handles = (hwnd,) if hwnd is not None else self._backend.window_handles()
        return tuple(
            candidate
            for handle in handles
            if (candidate := self._backend.candidate(handle)) is not None
            and _matches_process(candidate.process, pid, exe)
            and (title is None or title.casefold() in candidate.title.casefold())
        )

    def select(self, candidate: WindowCandidate) -> Window:
        """Explicitly bind a fresh candidate and recheck its owner after binding."""
        _check_identifier(candidate.handle, (1 << 64) - 1, "HWND")
        with self._lock:
            current = self._backend.candidate(candidate.handle)
            if (
                current is None
                or not candidate.same_owner(current)
                or current.title != candidate.title
            ):
                raise _lost_window()
            window_id = uuid4()
            self._backend.bind(candidate.handle, window_id)
            self._bindings[window_id] = current
            try:
                return self._inspect(window_id, current).window
            except BaseException:
                self._forget(window_id)
                raise

    def select_at_cursor(self) -> Window:
        handle = self._backend.cursor_window()
        candidate = None if handle is None else self._backend.candidate(handle)
        if candidate is None:
            raise _lost_window()
        return self.select(candidate)

    def inspect(self, window: Window, *, refresh_title: bool = True) -> WindowDetails:
        """Check live geometry and identity. Optionally reuse the title from selection."""
        with self._lock:
            return self._inspect(
                window.window_id, self._binding_for(window), refresh_title=refresh_title
            )

    def convert_point(self, window: Window, point: Point, target: CoordinateSpace) -> Point:
        """Translate a point through the current window geometry in physical pixels."""
        dx, dy = self._coordinate_offset(window, point.space, target)
        return Point(point.x + dx, point.y + dy, target)

    def convert_rect(self, window: Window, bounds: Rect, target: CoordinateSpace) -> Rect:
        """Translate a rectangle without clipping or changing its size."""
        dx, dy = self._coordinate_offset(window, bounds.space, target)
        return Rect(bounds.left + dx, bounds.top + dy, bounds.width, bounds.height, target)

    def move_resize(self, window: Window, bounds: Rect) -> None:
        """Request new outer bounds using physical screen pixels."""
        values = (bounds.left, bounds.top, bounds.width, bounds.height)
        if (
            bounds.space != _SCREEN
            or bounds.width == 0
            or bounds.height == 0
            or any(not -(1 << 31) <= value < (1 << 31) for value in values)
        ):
            raise WindowError(ErrorCode.INVALID_REQUEST, "Expected positive physical screen bounds")
        with self._lock:
            self._check_binding(window.window_id, self._binding_for(window))
            self._backend.move_resize(window.handle, bounds)

    def minimize(self, window: Window) -> None:
        with self._lock:
            self._check_binding(window.window_id, self._binding_for(window))
            self._backend.show(window.handle, WindowState.MINIMIZED)

    def restore(self, window: Window) -> None:
        with self._lock:
            self._check_binding(window.window_id, self._binding_for(window))
            self._backend.show(window.handle, WindowState.NORMAL)

    def release(self, window: Window) -> None:
        with self._lock:
            self._forget(window.window_id)

    def close(self) -> None:
        with self._lock:
            for window_id in tuple(self._bindings):
                self._forget(window_id)

    def _binding_for(self, window: Window) -> WindowCandidate:
        candidate = self._bindings.get(window.window_id)
        if (
            candidate is None
            or candidate.handle != window.handle
            or candidate.process.pid != window.process_id
            or candidate.process.created_at != window.process_created_at
        ):
            raise _lost_window()
        return candidate

    def _coordinate_offset(
        self, window: Window, source: CoordinateSpace, target: CoordinateSpace
    ) -> tuple[int, int]:
        for space in (source, target):
            if space.origin not in (
                CoordinateOrigin.SCREEN,
                CoordinateOrigin.WINDOW,
                CoordinateOrigin.CLIENT,
            ) or (space != _SCREEN and space.reference != window.window_id):
                raise WindowError(
                    ErrorCode.INVALID_REQUEST, "Expected screen or coordinates of this window"
                )
        details = self.inspect(window, refresh_title=False)
        if details.state is WindowState.MINIMIZED:
            raise WindowError(ErrorCode.TARGET_UNAVAILABLE, "Window is minimized")
        client = details.client_screen_bounds
        assert client is not None  # inspect always returns screen bounds for the client.
        origins = {
            CoordinateOrigin.SCREEN: (0, 0),
            CoordinateOrigin.WINDOW: (details.bounds.left, details.bounds.top),
            CoordinateOrigin.CLIENT: (client.left, client.top),
        }
        source_x, source_y = origins[source.origin]
        target_x, target_y = origins[target.origin]
        return source_x - target_x, source_y - target_y

    def _inspect(
        self, window_id: UUID, candidate: WindowCandidate, *, refresh_title: bool = True
    ) -> WindowDetails:
        self._check_binding(window_id, candidate)
        try:
            bounds, client, dpi, state = self._backend.geometry(candidate.handle)
        except WindowError:
            self._check_binding(window_id, candidate)
            raise
        latest = self._check_binding(window_id, candidate, refresh_title=refresh_title)
        created_at = latest.process.created_at
        assert created_at is not None  # The binding check requires a verified creation time.
        client_bounds = Rect(*client, _SCREEN)
        window = Window(
            window_id,
            latest.handle,
            latest.process.pid,
            created_at,
            Rect(
                0,
                0,
                client_bounds.width,
                client_bounds.height,
                CoordinateSpace(CoordinateOrigin.CLIENT, window_id),
            ),
            dpi,
        )
        title = latest.title if refresh_title else candidate.title
        return WindowDetails(window, title, Rect(*bounds, _SCREEN), state, client_bounds)

    def _check_binding(
        self, window_id: UUID, candidate: WindowCandidate, *, refresh_title: bool = False
    ) -> WindowCandidate:
        current = self._backend.candidate(candidate.handle, include_title=refresh_title)
        if (
            current is None
            or not candidate.same_owner(current)
            or not self._backend.has_marker(candidate.handle, window_id)
        ):
            self._forget(window_id)
            raise _lost_window()
        return current

    def _forget(self, window_id: UUID) -> None:
        candidate = self._bindings.pop(window_id, None)
        if candidate is not None and self._backend.has_marker(candidate.handle, window_id):
            self._backend.unbind(candidate.handle, window_id)


def _matches_process(process: ProcessInfo, pid: int | None, exe: str | None) -> bool:
    return (pid is None or process.pid == pid) and (
        exe is None or process.executable.casefold() == exe.casefold()
    )


def _check_identifier(value: int | None, maximum: int, name: str) -> None:
    if value is not None and (
        not isinstance(value, int) or isinstance(value, bool) or not 0 < value <= maximum
    ):
        raise WindowError(ErrorCode.INVALID_REQUEST, f"Invalid {name}")


def _lost_window() -> WindowError:
    return WindowError(ErrorCode.TARGET_UNAVAILABLE, "Window binding lost; choose a window again")

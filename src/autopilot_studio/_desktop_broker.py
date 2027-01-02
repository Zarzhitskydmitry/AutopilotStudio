"""Own desktop resources in the dispatcher and bind them to a worker connection."""

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from ntpath import isreserved
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from uuid import UUID, uuid4

from . import ipc
from ._permissions import PermissionLease
from .capture import CaptureError, CaptureMethod, CaptureService
from .contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    ErrorCode,
    FrameRef,
    Input,
    InputMode,
    InstanceId,
    Rect,
    RunError,
    Window,
)
from .desktop import _decode_action, _number
from .input import ActiveInputAdapter, InputController
from .input_queue import InputQueue, InputTicket
from .performance import MIB, ResourceLimits
from .windows import WindowError, WindowManager

type ClientArea = tuple[int, int, int, int]


def parse_capture_area(value: ipc.JsonValue) -> ClientArea:
    if not isinstance(value, list) or len(value) != 4 or any(type(n) is not int for n in value):
        raise ValueError("Expected four integer client coordinates")
    x, y, width, height = value
    assert (
        isinstance(x, int)
        and isinstance(y, int)
        and isinstance(width, int)
        and isinstance(height, int)
    )
    if not (0 <= x < x + width <= 32768 and 0 <= y < y + height <= 32768):
        raise ValueError("Invalid client capture area")
    return x, y, width, height


@dataclass(frozen=True, slots=True)
class DesktopGrant:
    titles: tuple[str, ...] = ()
    input: bool = False
    capture: bool = False
    regions: tuple[tuple[str, ClientArea], ...] = ()
    exports: tuple[Path, ...] = ()

    def __post_init__(self) -> None:
        if (
            len(self.titles) > 16
            or len(set(self.titles)) != len(self.titles)
            or any(not title.strip() or len(title) > 256 or "\0" in title for title in self.titles)
            or bool(self.titles) != bool(self.input or self.capture)
            or ((self.regions or self.exports) and not self.capture)
            or len(self.regions) > 16
            or len(self.exports) > 16
            or len({title for title, _ in self.regions}) != len(self.regions)
        ):
            raise ValueError("Desktop access requires explicit titles and permissions")
        for title, coordinates in self.regions:
            if title not in self.titles:
                raise ValueError("Capture region requires a granted title")
            parse_capture_area(list(coordinates))
        for path in self.exports:
            if (
                not path.is_absolute()
                or len(path.drive) != 2
                or not path.drive[0].isascii()
                or not path.drive[0].isalpha()
                or path.drive[1] != ":"
                or any(isreserved(part) for part in path.parts[1:])
                or path.suffix.casefold() not in {".bmp", ".png", ".jpg", ".jpeg"}
                or path != path.resolve()
                or not path.parent.is_dir()
            ):
                raise ValueError("Frame export requires an explicit canonical local image path")


@dataclass(slots=True)
class DesktopOwner:
    grant: DesktopGrant
    lease: PermissionLease | None = None
    cancel: Event = field(default_factory=Event)
    windows: dict[UUID, Window] = field(default_factory=dict)
    titles: dict[UUID, str] = field(default_factory=dict)
    frames: dict[UUID, FrameRef] = field(default_factory=dict)
    pending: Future[ipc.JsonObject] | None = None
    release_input: InputTicket | None = None

    def authorize(self) -> None:
        if self.cancel.is_set():
            raise RunError(ErrorCode.CANCELLED, "Run desktop resources were revoked")
        if self.lease is not None:
            self.lease.check("desktop")


class DesktopBroker:
    def __init__(
        self,
        adapter: ActiveInputAdapter | None = None,
        *,
        limits: ResourceLimits = ResourceLimits(),
    ) -> None:
        self.windows = WindowManager()
        self._adapter = adapter
        self._input: InputQueue | None = None
        self._capture: CaptureService | None = None
        self._resources = Lock()
        self._blocked = False
        self._limits = limits
        self._pool = ThreadPoolExecutor(max_workers=limits.workers, thread_name_prefix="desktop")

    def submit(
        self, owner: InstanceId, scope: DesktopOwner, name: str, data: ipc.JsonObject
    ) -> Future[ipc.JsonObject]:
        scope.authorize()
        if scope.pending is not None and not scope.pending.done():
            raise RunError(ErrorCode.QUEUE_FULL, "One desktop request per script is allowed")
        scope.pending = self._pool.submit(self._call, owner, scope, name, data)
        return scope.pending

    def _call(
        self, owner: InstanceId, scope: DesktopOwner, name: str, data: ipc.JsonObject
    ) -> ipc.JsonObject:
        scope.authorize()
        if name == "select":
            title, pid = data["title"], data["pid"]
            if not isinstance(title, str) or title not in scope.grant.titles:
                raise RunError(ErrorCode.ACCESS_DENIED, "Window title was not granted")
            if pid is not None and type(pid) is not int:
                raise ValueError("Invalid process ID")
            if len(scope.windows) == 16:
                raise RunError(ErrorCode.QUEUE_FULL, "Window binding limit reached")
            matches = [
                candidate
                for candidate in self.windows.find_windows(title=title, pid=pid)
                if candidate.title == title
            ]
            if len(matches) != 1:
                raise RunError(
                    ErrorCode.TARGET_UNAVAILABLE, "Granted window is unavailable or ambiguous"
                )
            scope.authorize()
            target = self.windows.select(matches[0])
            # Use a separate capability ID so no caller-supplied HWND reaches an input operation.
            capability = uuid4()
            scope.windows[capability] = target
            scope.titles[capability] = title
            return {"id": str(capability)}
        identifier = data["id"]
        if not isinstance(identifier, str):
            raise ValueError("Expected a desktop resource ID")
        key = UUID(identifier)
        if name == "release":
            ref = scope.frames.pop(key, None)
            if ref is None or self._capture is None:
                raise RunError(ErrorCode.STALE_FRAME, "Frame is unavailable to this run")
            self._capture.release(owner, ref)
            return {}
        if name == "export":
            ref = scope.frames.get(key)
            if ref is None or self._capture is None:
                raise RunError(ErrorCode.STALE_FRAME, "Frame is unavailable to this run")
            destination = data.get("path")
            if not isinstance(destination, str) or not any(
                str(path) == destination for path in scope.grant.exports
            ):
                raise RunError(ErrorCode.ACCESS_DENIED, "Frame export destination was not granted")
            path = Path(destination)

            def authorize_export() -> None:
                scope.authorize()
                if path.resolve() != path:
                    raise RunError(ErrorCode.ACCESS_DENIED, "Frame export destination changed")

            self._capture.export(
                owner,
                ref,
                path,
                authorize=lambda resolved: resolved == path,
                before_publish=authorize_export,
            )
            return {}
        window = scope.windows.get(key)
        if window is None:
            raise RunError(ErrorCode.ACCESS_DENIED, "Window is unavailable to this run")
        title = scope.titles.get(key)

        def authorize_target() -> None:
            scope.authorize()
            if title is not None and self.windows.inspect(window).title != title:
                raise RunError(ErrorCode.ACCESS_DENIED, "Window title changed after selection")

        timeout = _number(data["timeout"])
        if timeout <= 0:
            raise ValueError("Expected a positive desktop deadline")
        if name == "input" and scope.grant.input:
            action = _decode_action(data["action"], window.window_id)
            with self._resources:
                if self._blocked or scope.cancel.is_set():
                    raise RunError(ErrorCode.CANCELLED, "Run desktop resources were revoked")
                if self._adapter is None:
                    raise RunError(
                        ErrorCode.UNSUPPORTED, "Managed input requires an independent guard"
                    )
                if self._input is None:
                    self._input = InputQueue(
                        InputController(self.windows, self._adapter),
                        guarded_send=getattr(self._adapter, "send_checked", None),
                    )
                ticket = self._input.submit(
                    Input(window, InputMode.ACTIVE, action, owner),
                    timeout=timeout,
                    authorize=authorize_target,
                )
            ticket.result()
            return {}
        if name == "capture" and scope.grant.capture:
            area = None
            permitted = dict(scope.grant.regions).get(title) if title is not None else None
            requested = data.get("area")
            coordinates = parse_capture_area(requested) if requested is not None else permitted
            if coordinates is not None:
                x, y, width, height = coordinates
                if permitted is not None:
                    left, top, max_width, max_height = permitted
                    if not (
                        left <= x
                        and top <= y
                        and x + width <= left + max_width
                        and y + height <= top + max_height
                    ):
                        raise RunError(ErrorCode.ACCESS_DENIED, "Capture area was not granted")
                area = Rect(
                    x, y, width, height, CoordinateSpace(CoordinateOrigin.CLIENT, window.window_id)
                )
            with self._resources:
                if self._blocked or scope.cancel.is_set():
                    raise RunError(ErrorCode.CANCELLED, "Run desktop resources were revoked")
                if self._capture is None:
                    limits = self._limits
                    self._capture = CaptureService(
                        self.windows,
                        method=CaptureMethod.AUTO if limits.gpu else CaptureMethod.GDI,
                        total_bytes=limits.cache_mib * MIB,
                        owner_bytes=limits.owner_mib * MIB,
                        max_fps=limits.fps,
                    )
                capture = self._capture
            if len(scope.frames) >= 128:
                for resource, previous in tuple(scope.frames.items()):
                    try:
                        capture.describe(owner, previous)
                    except WindowError as error:
                        if error.code != ErrorCode.STALE_FRAME:
                            raise
                        del scope.frames[resource]
                if len(scope.frames) >= 128:
                    raise RunError(
                        ErrorCode.QUEUE_FULL, "Release a previous frame before capturing"
                    )
            authorize_target()
            ref = capture.capture(
                owner,
                window=window,
                client_only=True,
                area=area,
                timeout=timeout,
                cancel=scope.cancel,
            )
            try:
                authorize_target()
            except RunError, WindowError:
                with suppress(CaptureError):
                    capture.release(owner, ref)
                raise
            descriptor = capture.describe(owner, ref)
            scope.frames[ref.frame_id] = ref
            return {
                "id": str(ref.frame_id),
                "width": descriptor.width,
                "height": descriptor.height,
                "source": ref.source,
            }
        raise RunError(ErrorCode.ACCESS_DENIED, "Desktop operation was not granted")

    def emergency_stop(self) -> InputTicket | None:
        with self._resources:
            self._blocked = True
            return self._input.emergency_stop() if self._input is not None else None

    def allow_launch(self) -> None:
        with self._resources:
            if self._blocked and self._input is not None:
                self._input.resume()
            self._blocked = False

    def revoke(self, owner: InstanceId, scope: DesktopOwner) -> None:
        scope.cancel.set()
        with self._resources:
            if self._input is not None:
                scope.release_input = self._input.stop_owner(owner)
            if self._capture is not None:
                self._capture.release_owner(owner)

    def finish(self, owner: InstanceId, scope: DesktopOwner, timeout: float) -> None:
        deadline = monotonic() + timeout
        if scope.pending is not None:
            try:
                scope.pending.result(max(0, deadline - monotonic()))
            except RunError, WindowError, OSError, ValueError, KeyError:
                pass
        if scope.release_input is not None:
            scope.release_input.result(max(0, deadline - monotonic()))
        for window in scope.windows.values():
            self.windows.release(window)
        scope.windows.clear()
        scope.titles.clear()
        scope.frames.clear()
        if self._input is not None:
            self._input.forget_owner(owner)
        if self._capture is not None:
            self._capture.forget_owner(owner)

    def close(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=True)
        try:
            if self._input is not None:
                self._input.close()
        finally:
            try:
                if self._capture is not None:
                    self._capture.close()
            finally:
                self.windows.close()

"""Own desktop resources in the dispatcher and bind them to a worker connection."""

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Event, Lock
from time import monotonic
from uuid import UUID, uuid4

from . import ipc
from .capture import CaptureMethod, CaptureService
from .contracts import ErrorCode, FrameRef, Input, InputMode, InstanceId, RunError, Window
from .desktop import _decode_action, _number
from .input import ActiveInputAdapter, InputController
from .input_queue import InputQueue, InputTicket
from .windows import WindowError, WindowManager


@dataclass(frozen=True, slots=True)
class DesktopGrant:
    titles: tuple[str, ...] = ()
    input: bool = False
    capture: bool = False

    def __post_init__(self) -> None:
        if (
            len(self.titles) > 16
            or len(set(self.titles)) != len(self.titles)
            or any(not title.strip() or len(title) > 256 or "\0" in title for title in self.titles)
            or bool(self.titles) != bool(self.input or self.capture)
        ):
            raise ValueError("Desktop access requires explicit titles and permissions")


@dataclass(slots=True)
class DesktopOwner:
    grant: DesktopGrant
    cancel: Event = field(default_factory=Event)
    windows: dict[UUID, Window] = field(default_factory=dict)
    frames: dict[UUID, FrameRef] = field(default_factory=dict)
    pending: Future[ipc.JsonObject] | None = None
    release_input: InputTicket | None = None


class DesktopBroker:
    def __init__(self, adapter: ActiveInputAdapter | None = None) -> None:
        self.windows = WindowManager()
        self._adapter = adapter
        self._input: InputQueue | None = None
        self._capture: CaptureService | None = None
        self._resources = Lock()
        self._blocked = False
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="desktop")

    def submit(
        self, owner: InstanceId, scope: DesktopOwner, name: str, data: ipc.JsonObject
    ) -> Future[ipc.JsonObject]:
        if scope.cancel.is_set():
            raise RunError(ErrorCode.CANCELLED, "Run desktop resources were revoked")
        if scope.pending is not None and not scope.pending.done():
            raise RunError(ErrorCode.QUEUE_FULL, "One desktop request per script is allowed")
        scope.pending = self._pool.submit(self._call, owner, scope, name, data)
        return scope.pending

    def _call(
        self, owner: InstanceId, scope: DesktopOwner, name: str, data: ipc.JsonObject
    ) -> ipc.JsonObject:
        if scope.cancel.is_set():
            raise RunError(ErrorCode.CANCELLED, "Run desktop resources were revoked")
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
            target = self.windows.select(matches[0])
            # Use a separate capability ID so no caller-supplied HWND reaches an input operation.
            capability = uuid4()
            scope.windows[capability] = target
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
        window = scope.windows.get(key)
        if window is None:
            raise RunError(ErrorCode.ACCESS_DENIED, "Window is unavailable to this run")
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
                    Input(window, InputMode.ACTIVE, action, owner), timeout=timeout
                )
            ticket.result()
            return {}
        if name == "capture" and scope.grant.capture:
            with self._resources:
                if self._blocked or scope.cancel.is_set():
                    raise RunError(ErrorCode.CANCELLED, "Run desktop resources were revoked")
                if self._capture is None:
                    self._capture = CaptureService(self.windows, method=CaptureMethod.AUTO)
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
            ref = capture.capture(
                owner, window=window, client_only=True, timeout=timeout, cancel=scope.cancel
            )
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

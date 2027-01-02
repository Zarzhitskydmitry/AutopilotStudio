"""Versioned entry point for Python automation without a GUI."""

import sys
from contextlib import ExitStack
from threading import Event, Lock
from types import TracebackType
from typing import TYPE_CHECKING, Self
from uuid import uuid4

from . import _script_worker
from ._desktop_broker import DesktopGrant
from ._permissions import TrustMode
from .capture import CaptureError, CaptureMethod, CaptureService
from .contracts import (
    Click,
    CoordinateOrigin,
    CoordinateSpace,
    Drag,
    ErrorCode,
    FrameDescriptor,
    FrameRef,
    Input,
    InputAction,
    InputMode,
    InstanceId,
    KeyChord,
    KeyPress,
    KeySequence,
    LowConfidence,
    MouseButton,
    MouseMove,
    NoMatch,
    OcrResult,
    OcrSpan,
    Point,
    Press,
    ProjectId,
    Rect,
    RunError,
    Scroll,
    TextInput,
    Window,
)
from .desktop import DesktopFrame, DesktopWindow, ManagedDesktop
from .input import InputController
from .input_queue import InputQueue
from .ocr import LocalOcr, OcrAdapter, OcrMode, OcrOptions, OcrService, TesseractOcr, WindowsOcr
from .ocr_numbers import (
    NumberKind,
    NumberReading,
    NumberValue,
    extract_number,
    find_phrase,
    parse_number,
)
from .pixels import (
    CompareOptions,
    FilterOptions,
    FrameComparison,
    PixelSample,
    PixelSearch,
    PixelVision,
    ProcessedImage,
)
from .project import ProjectChannel, sleep, sleep_async
from .recovery import ErrorPolicy, RecoveryStep, StepContext, run_steps
from .runtime import RunManager, RunSpec, checkpoint
from .vision import SearchOptions, Template, TemplateMatch, TemplateMatcher
from .watch import CaptureTarget, FrameWatcher, WaitOptions
from .windows import WindowError, WindowManager

if TYPE_CHECKING:
    from .dispatcher import RuntimeClient as RuntimeClient

API_VERSION = "0.1.0"

__all__ = [
    "API_VERSION",
    "CaptureError",
    "CaptureMethod",
    "CaptureService",
    "CaptureTarget",
    "Click",
    "CompareOptions",
    "CoordinateOrigin",
    "CoordinateSpace",
    "DesktopFrame",
    "DesktopGrant",
    "DesktopWindow",
    "Drag",
    "ErrorCode",
    "ErrorPolicy",
    "FilterOptions",
    "FrameComparison",
    "FrameDescriptor",
    "FrameRef",
    "FrameWatcher",
    "InputMode",
    "InstanceId",
    "KeyChord",
    "KeyPress",
    "KeySequence",
    "LocalOcr",
    "LowConfidence",
    "ManagedDesktop",
    "MouseButton",
    "MouseMove",
    "NoMatch",
    "NumberKind",
    "NumberReading",
    "NumberValue",
    "OcrAdapter",
    "OcrMode",
    "OcrOptions",
    "OcrResult",
    "OcrService",
    "OcrSpan",
    "PixelSample",
    "PixelSearch",
    "PixelVision",
    "Point",
    "Press",
    "ProcessedImage",
    "ProjectChannel",
    "ProjectId",
    "Rect",
    "RecoveryStep",
    "RunError",
    "RunManager",
    "RunSpec",
    "RuntimeClient",
    "Scroll",
    "SearchOptions",
    "Studio",
    "StepContext",
    "Template",
    "TemplateMatch",
    "TemplateMatcher",
    "TesseractOcr",
    "TextInput",
    "TrustMode",
    "WaitOptions",
    "Window",
    "WindowError",
    "WindowManager",
    "WindowsOcr",
    "checkpoint",
    "extract_number",
    "find_phrase",
    "parse_number",
    "run_steps",
    "sleep",
    "sleep_async",
]


def __getattr__(name: str) -> "type[RuntimeClient]":
    if name == "RuntimeClient":
        from .dispatcher import RuntimeClient

        return RuntimeClient
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class Studio:
    """Own a local window manager, frame cache, vision services and optional input queue."""

    def __init__(
        self,
        *,
        capture_method: CaptureMethod = CaptureMethod.AUTO,
        allowed_methods: tuple[CaptureMethod, ...] | None = None,
        ocr_adapter: OcrAdapter | None = None,
    ) -> None:
        self._owner = InstanceId(uuid4())
        self._lock = Lock()
        self._queue: InputQueue | None = None
        self._closed = False
        with ExitStack() as stack:
            self.windows = stack.enter_context(WindowManager())
            self.frames = stack.enter_context(
                CaptureService(self.windows, method=capture_method, allowed_methods=allowed_methods)
            )
            self.vision = TemplateMatcher(self.frames)
            self.pixels = PixelVision(self.frames)
            self.watch = FrameWatcher(self.frames, self.vision)
            self.ocr = OcrService(self.frames, ocr_adapter)
            self._resources = stack.pop_all()

    @property
    def owner(self) -> InstanceId:
        """Owner ID to pass to frame, vision and OCR services for this session."""
        return self._owner

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._resources.close()

    def select_window(self, title: str, *, pid: int | None = None) -> Window:
        if not title.strip():
            raise WindowError(ErrorCode.INVALID_REQUEST, "Expected a full window title")
        candidates = [
            item for item in self.windows.find_windows(title=title, pid=pid) if item.title == title
        ]
        if not candidates:
            raise WindowError(ErrorCode.TARGET_UNAVAILABLE, "Window title did not match")
        if len(candidates) != 1:
            raise WindowError(
                ErrorCode.INVALID_REQUEST, "Window title is ambiguous; supply its PID"
            )
        return self.windows.select(candidates[0])

    def capture(
        self,
        *,
        window: Window | None = None,
        area: Rect | None = None,
        monitor: Rect | None = None,
        client_only: bool = False,
        timeout: float = 5,
        cancel: Event | None = None,
    ) -> FrameRef:
        return self.frames.capture(
            self.owner,
            window=window,
            area=area,
            monitor=monitor,
            client_only=client_only,
            timeout=timeout,
            cancel=cancel,
        )

    def send_input(
        self,
        window: Window,
        action: InputAction,
        *,
        mode: InputMode = InputMode.ACTIVE,
        frame: FrameRef | None = None,
        timeout: float = 5,
        confirm: bool = False,
    ) -> None:
        if confirm is not True:
            raise WindowError(
                ErrorCode.ACCESS_DENIED, "Physical input requires explicit confirmation"
            )
        if _script_worker.is_managed():
            raise WindowError(ErrorCode.UNSUPPORTED, "Managed input requires the dispatcher broker")
        if mode is not InputMode.ACTIVE:
            raise WindowError(ErrorCode.UNSUPPORTED, "Background input unsupported for target")
        if frame is not None:
            raise WindowError(
                ErrorCode.STALE_FRAME, "Frame-bound input is unavailable in this session"
            )
        with self._lock:
            if self._closed:
                raise WindowError(ErrorCode.CANCELLED, "Studio is closed")
            if self._queue is None:
                self._queue = self._open_input()
            ticket = self._queue.submit(
                Input(window, mode, action, self.owner, frame), timeout=timeout
            )
        ticket.result()

    def _open_input(self) -> InputQueue:
        if sys.platform != "win32":
            raise WindowError(ErrorCode.UNSUPPORTED, "Physical input requires Windows")
        from . import _run_pipe

        # An exclusive local listener reserves the input queue for this Windows logon.
        with ExitStack() as acquisition:
            try:
                lease = _run_pipe.Listener(_run_pipe.address("standalone-input"), Event())
            except OSError as error:
                raise WindowError(
                    ErrorCode.TARGET_UNAVAILABLE, "Exclusive input queue unavailable"
                ) from error
            acquisition.callback(lease.close)
            queue = InputQueue(InputController(self.windows))
            acquisition.callback(queue.close)
            self._resources.callback(acquisition.pop_all().close)
            return queue

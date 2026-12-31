"""Platform-independent values and adapter interfaces for the Python API."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import ClassVar, NewType, Protocol, TypeVar
from uuid import UUID

ProjectId = NewType("ProjectId", UUID)
InstanceId = NewType("InstanceId", UUID)
OperationId = NewType("OperationId", UUID)
FrameId = NewType("FrameId", UUID)


class ErrorCode(StrEnum):
    VERSION_MISMATCH = "version_mismatch"
    INVALID_REQUEST = "invalid_request"
    ACCESS_DENIED = "access_denied"
    UNSUPPORTED = "unsupported"
    TARGET_UNAVAILABLE = "target_unavailable"
    STALE_FRAME = "stale_frame"
    FRAME_MEMORY_LIMIT = "frame_memory_limit"
    QUEUE_FULL = "queue_full"
    CANCELLED = "cancelled"
    EXECUTION_TIMEOUT = "execution_timeout"
    DEVICE_LOST = "device_lost"


@dataclass(frozen=True, slots=True)
class OperationError:
    code: ErrorCode
    message: str


class RunError(RuntimeError):
    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


class CoordinateOrigin(StrEnum):
    SCREEN = "screen"
    WINDOW = "window"
    CLIENT = "client"
    FRAME = "frame"


@dataclass(frozen=True, slots=True)
class CoordinateSpace:
    origin: CoordinateOrigin
    reference: UUID | None = None

    def __post_init__(self) -> None:
        if (self.origin == CoordinateOrigin.SCREEN) != (self.reference is None):
            raise ValueError("Only non-screen coordinates require a reference")


@dataclass(frozen=True, slots=True)
class Point:
    x: int
    y: int
    space: CoordinateSpace


@dataclass(frozen=True, slots=True)
class Rect:
    left: int
    top: int
    width: int
    height: int
    space: CoordinateSpace

    def __post_init__(self) -> None:
        if self.width < 0 or self.height < 0:
            raise ValueError("Rectangle dimensions must be non-negative")

    def contains(self, point: Point) -> bool:
        return (
            point.space == self.space
            and self.left <= point.x < self.left + self.width
            and self.top <= point.y < self.top + self.height
        )


@dataclass(frozen=True, slots=True)
class Window:
    window_id: UUID
    handle: int
    process_id: int
    process_created_at: datetime
    client_bounds: Rect
    dpi: int


@dataclass(frozen=True, slots=True)
class FrameRef:
    frame_id: FrameId
    captured_at: datetime
    source: str
    bounds: Rect
    window_id: UUID | None = None
    dpi: int | None = None


@dataclass(frozen=True, slots=True)
class FrameDescriptor:
    pixel_format: ClassVar[str] = "BGRA8"
    frame_id: FrameId
    width: int
    height: int
    stride_bytes: int
    size_bytes: int

    def __post_init__(self) -> None:
        if (
            self.width <= 0
            or self.height <= 0
            or self.stride_bytes < self.width * 4
            or self.size_bytes != self.height * self.stride_bytes
        ):
            raise ValueError("Invalid BGRA8 dimensions, stride or byte count")


@dataclass(frozen=True, slots=True)
class Frame:
    ref: FrameRef
    descriptor: FrameDescriptor
    pixels: bytes

    def __post_init__(self) -> None:
        if (
            self.ref.frame_id != self.descriptor.frame_id
            or len(self.pixels) != self.descriptor.size_bytes
        ):
            raise ValueError("Pixel buffer does not match the frame descriptor")


@dataclass(frozen=True, slots=True)
class Match:
    frame: FrameRef
    area: Rect
    score: float | None = None


@dataclass(frozen=True, slots=True)
class NoMatch:
    """The search completed without a candidate."""


@dataclass(frozen=True, slots=True)
class LowConfidence:
    score: float | None = None


SearchResult = Match | NoMatch | LowConfidence | OperationError


@dataclass(frozen=True, slots=True)
class OcrSpan:
    text: str
    area: Rect
    confidence: float | None = None


@dataclass(frozen=True, slots=True)
class OcrResult:
    text: str
    engine: str
    spans: tuple[OcrSpan, ...]
    number: Decimal | None = None
    lines: tuple[OcrSpan, ...] = ()


class InputMode(StrEnum):
    ACTIVE = "active"
    BACKGROUND = "background"


class Press(StrEnum):
    TAP = "tap"
    DOWN = "down"
    UP = "up"


class MouseButton(StrEnum):
    LEFT = "left"
    RIGHT = "right"
    MIDDLE = "middle"


@dataclass(frozen=True, slots=True)
class Click:
    point: Point
    button: MouseButton = MouseButton.LEFT
    press: Press = Press.TAP
    count: int = 1
    hold: float = 0.0
    interval: float = 0.0


@dataclass(frozen=True, slots=True)
class KeyPress:
    key: str
    press: Press = Press.TAP
    hold: float = 0.0


@dataclass(frozen=True, slots=True)
class KeyChord:
    keys: tuple[str, ...]
    hold: float = 0.0


@dataclass(frozen=True, slots=True)
class KeySequence:
    keys: tuple[KeyPress | KeyChord, ...]
    interval: float = 0.0


@dataclass(frozen=True, slots=True)
class TextInput:
    text: str


@dataclass(frozen=True, slots=True)
class MouseMove:
    point: Point
    duration: float = 0.0


@dataclass(frozen=True, slots=True)
class Drag:
    start: Point
    end: Point
    button: MouseButton = MouseButton.LEFT
    duration: float = 0.0


@dataclass(frozen=True, slots=True)
class Scroll:
    point: Point
    delta: int
    horizontal: bool = False


InputAction = Click | KeyPress | KeyChord | KeySequence | TextInput | MouseMove | Drag | Scroll


@dataclass(frozen=True, slots=True)
class Input:
    window: Window
    mode: InputMode
    action: InputAction
    owner: InstanceId
    frame: FrameRef | None = None


class InstanceState(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class InstanceStatus:
    instance_id: InstanceId
    project_id: ProjectId
    state: InstanceState


@dataclass(frozen=True, slots=True)
class InstanceEvent:
    dispatcher_id: UUID
    sequence: int
    instance: InstanceStatus


@dataclass(frozen=True, slots=True)
class InstanceSnapshot:
    dispatcher_id: UUID
    sequence: int
    instances: tuple[InstanceStatus, ...]

    def is_followed_by(self, event: InstanceEvent) -> bool:
        """Check continuity between a snapshot and the first subsequent event."""
        return event.dispatcher_id == self.dispatcher_id and event.sequence == self.sequence + 1


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    interface_version: int
    operations: frozenset[str]
    unavailable_reason: str | None = None


RequestT = TypeVar("RequestT", contravariant=True)
ResultT = TypeVar("ResultT", covariant=True)


class Adapter(Protocol[RequestT, ResultT]):
    """Contract shared by platform and provider adapters."""

    def capabilities(self) -> ProviderCapabilities: ...

    def execute(self, request: RequestT) -> ResultT | OperationError: ...

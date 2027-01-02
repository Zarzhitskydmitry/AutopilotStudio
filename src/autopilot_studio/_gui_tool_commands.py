"""Read-only desktop operations behind the workspace tools."""

from collections.abc import Callable
from dataclasses import dataclass
from os.path import isreserved
from pathlib import Path
from threading import Event

from . import api
from ._bmp import MAX_FILE_BYTES
from ._mini_benchmark import Observation, remaining
from .capture import CaptureAttempt
from .contracts import ErrorCode, OperationError
from .windows import WindowCandidate, WindowDetails

type Area = tuple[int, int, int, int]
type RGB = tuple[int, int, int]


@dataclass(frozen=True)
class Command:
    operation: str
    template: str = ""
    threshold: float = 1.0
    color: RGB = (255, 0, 0)
    tolerance: int = 0
    languages: tuple[str, ...] = ("eng",)
    engine: str = "tesseract"
    digits: bool = False


@dataclass(frozen=True)
class Preview:
    window: WindowDetails
    bounds: api.Rect
    descriptor: api.FrameDescriptor
    pixels: bytes
    methods: tuple[CaptureAttempt, ...]
    outcome: str = ""
    detail: str = ""
    boxes: tuple[Area, ...] = ()


@dataclass(frozen=True)
class WindowBenchmark:
    candidate: WindowCandidate
    method: api.CaptureMethod
    selection: Area | None
    command: Command
    bounds: api.Rect | None = None
    dpi: int | None = None

    def operation(self) -> Callable[[float, Event], Observation]:
        expected, dpi = self.bounds, self.dpi
        template: api.Template | None = None

        def capture(deadline: float, cancel: Event) -> Observation:
            nonlocal expected, dpi, template
            if self.command.operation == "template" and template is None:
                template = load_template(self.command.template)
            preview = inspect_window(
                self.candidate,
                self.method,
                self.selection,
                self.command,
                cancel,
                expected=expected,
                expected_dpi=dpi,
                deadline=deadline,
                template=template,
            )
            expected, dpi = preview.bounds, preview.window.window.dpi
            method = next(
                (item.method for item in reversed(preview.methods) if item.error is None), "unknown"
            )
            return Observation(
                (preview.outcome, preview.detail, preview.boxes),
                preview.descriptor.size_bytes,
                method,
            )

        return capture


def load_template(path: str) -> api.Template:
    """Read only the format's supported size, even if the selected file is larger."""
    with Path(path).open("rb") as stream:
        return api.Template(stream.read(MAX_FILE_BYTES + 1))


def list_windows() -> tuple[WindowCandidate, ...]:
    with api.WindowManager() as windows:
        return tuple(sorted(windows.find_windows(), key=lambda item: item.title.casefold()))


def screenshot_destination(path: Path) -> Path:
    if (
        not path.is_absolute()
        or len(path.drive) != 2
        or isreserved(path.name)
        or path.suffix.lower() != ".png"
    ):
        raise ValueError("Choose a local PNG destination")
    from ctypes.wintypes import LPCWSTR, UINT

    from ._kernel_win32 import _api, _kernel

    drive_type = _api(_kernel, "GetDriveTypeW", UINT, LPCWSTR)
    if drive_type(path.anchor) != 3:
        raise ValueError("Choose a local fixed drive")
    parent = path.parent.resolve(strict=True)
    if not parent.is_dir() or drive_type(parent.anchor) != 3:
        raise ValueError("Choose a local destination directory")
    destination = parent / path.name
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    return destination


def save_error_screenshot(candidate: WindowCandidate, destination: Path, cancel: Event) -> None:
    def authorize() -> None:
        if cancel.is_set():
            raise api.CaptureError(ErrorCode.CANCELLED, "Screenshot cancelled")
        if screenshot_destination(destination) != destination:
            raise api.CaptureError(ErrorCode.ACCESS_DENIED, "Screenshot destination changed")

    authorize()
    with api.Studio(capture_method=api.CaptureMethod.WGC) as studio:
        window = studio.windows.select(candidate)
        frame = studio.capture(window=window, client_only=True, cancel=cancel)
        studio.frames.export(
            studio.owner,
            frame,
            destination,
            authorize=lambda path: path == destination,
            before_publish=authorize,
        )


def _box(rect: api.Rect) -> Area:
    return rect.left, rect.top, rect.width, rect.height


def inspect_window(
    candidate: WindowCandidate,
    method: api.CaptureMethod,
    selection: Area | None,
    command: Command,
    cancel: Event,
    *,
    expected: api.Rect | None = None,
    expected_dpi: int | None = None,
    deadline: float | None = None,
    template: api.Template | None = None,
) -> Preview:
    def timeout(default: float) -> float:
        return default if deadline is None else min(default, remaining(deadline, cancel))

    adapter = api.WindowsOcr() if command.engine == "windows" else None
    with api.Studio(capture_method=method, ocr_adapter=adapter) as studio:
        window = studio.windows.select(candidate)
        details = studio.windows.inspect(window)
        frame = studio.capture(window=window, client_only=True, cancel=cancel, timeout=timeout(5))
        if (expected is not None and frame.bounds != expected) or (
            expected_dpi is not None and frame.dpi != expected_dpi
        ):
            raise api.CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Window geometry changed")
        space = api.CoordinateSpace(api.CoordinateOrigin.FRAME, frame.frame_id)
        area = api.Rect(*selection, space) if selection is not None else None
        descriptor = studio.frames.describe(studio.owner, frame)
        pixels = studio.frames.pixels(studio.owner, frame)
        methods = studio.frames.attempts(studio.owner, frame)
        boxes: tuple[Area, ...]
        if command.operation == "capture" and selection is not None:
            studio.frames.release(studio.owner, frame)
            client_space = api.CoordinateSpace(api.CoordinateOrigin.CLIENT, window.window_id)
            crop = studio.capture(
                window=window,
                client_only=True,
                area=api.Rect(*selection, client_space),
                cancel=cancel,
                timeout=timeout(5),
            )
            if studio.windows.inspect(window) != details:
                raise api.CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Window geometry changed")
            methods = studio.frames.attempts(studio.owner, crop)
            outcome, detail, boxes = (
                "captured",
                f"{crop.bounds.width} × {crop.bounds.height} px",
                (),
            )
        else:
            outcome, detail, boxes = _test_frame(
                studio, frame, area, command, cancel, timeout, template
            )
        return Preview(
            details,
            frame.bounds,
            descriptor,
            pixels,
            methods,
            outcome,
            detail,
            boxes,
        )


def _test_frame(
    studio: api.Studio,
    frame: api.FrameRef,
    area: api.Rect | None,
    command: Command,
    cancel: Event,
    timeout: Callable[[float], float],
    template: api.Template | None,
) -> tuple[str, str, tuple[Area, ...]]:
    owner = studio.owner
    if command.operation == "template":
        match = studio.vision.find_one(
            owner,
            frame,
            template if template is not None else load_template(command.template),
            api.SearchOptions(
                area=area, threshold=command.threshold, cancel=cancel, timeout=timeout(5)
            ),
        )
        if isinstance(match, OperationError):
            raise api.CaptureError(match.code, match.message)
        if isinstance(match, api.LowConfidence):
            return "low_confidence", str(match.score) if match.score is not None else "", ()
        if isinstance(match, api.TemplateMatch):
            return (
                "match",
                f"{match.score:.3f}" if match.score is not None else "",
                (_box(match.area),),
            )
        return "no_match", "", ()
    if command.operation == "color":
        point = studio.pixels.find_color(
            owner,
            frame,
            command.color,
            tolerance=command.tolerance,
            search=api.PixelSearch(area=area, cancel=cancel, timeout=timeout(5)),
        )
        if isinstance(point, api.Point):
            return "match", f"({point.x}, {point.y})", ((point.x, point.y, 1, 1),)
        return "no_match", "", ()
    if command.operation == "ocr":
        result = studio.ocr.recognize(
            owner,
            frame,
            api.OcrOptions(
                area=area,
                languages=command.languages,
                digits_only=command.digits,
                cancel=cancel,
                timeout=timeout(10),
            ),
        )
        spans = []
        for span in result.spans:
            confidence = f"  {span.confidence:.1%}" if span.confidence is not None else ""
            spans.append(f"{span.text}  {_box(span.area)}{confidence}")
        return (
            "ocr" if result.text else "no_match",
            "\n".join((result.engine, result.text, *spans)),
            tuple(_box(span.area) for span in result.spans),
        )
    if command.operation != "capture":
        raise ValueError("Unknown desktop tool")
    return "captured", "", ()


def python_source(
    title: str, pid: int, method: api.CaptureMethod, selection: Area | None, command: Command
) -> str:
    imports = ["CaptureMethod", "Studio"]
    prefix = []
    adapter = ""
    analysis_area = "None"
    capture_area = ""
    if selection is not None:
        imports.extend(("CoordinateOrigin", "CoordinateSpace", "Rect"))
        origin, reference = (
            ("CLIENT", "window.window_id")
            if command.operation == "capture"
            else ("FRAME", "frame.frame_id")
        )
        area = [
            f"space = CoordinateSpace(CoordinateOrigin.{origin}, {reference})",
            f"area = Rect({', '.join(map(str, selection))}, space)",
        ]
        if command.operation == "capture":
            prefix.extend(area)
            capture_area = ", area=area"
        else:
            analysis_area = "area"
    else:
        area = []
    if command.operation == "capture":
        body = ["result = studio.frames.describe(studio.owner, frame)"]
    elif command.operation == "template":
        imports.extend(("SearchOptions", "Template"))
        body = [
            f"with open({command.template!r}, 'rb') as template_file:",
            f"    template = Template(template_file.read({MAX_FILE_BYTES + 1:_}))",
            "result = studio.vision.find_one(",
            "    studio.owner, frame, template,",
            f"    SearchOptions(area={analysis_area}, threshold={command.threshold!r}),",
            ")",
        ]
    elif command.operation == "color":
        imports.append("PixelSearch")
        body = [
            "result = studio.pixels.find_color(",
            f"    studio.owner, frame, {command.color!r}, tolerance={command.tolerance},",
            f"    search=PixelSearch(area={analysis_area}),",
            ")",
        ]
    elif command.operation == "ocr":
        imports.append("OcrOptions")
        if command.engine == "windows":
            imports.append("WindowsOcr")
            adapter = ", ocr_adapter=WindowsOcr()"
        body = [
            "result = studio.ocr.recognize(",
            "    studio.owner, frame,",
            f"    OcrOptions(languages={command.languages!r}, area={analysis_area},",
            f"               digits_only={command.digits!r}),",
            ")",
        ]
    else:
        raise ValueError("Unknown desktop tool")
    lines = [
        "from autopilot_studio.api import (",
        *(f"    {name}," for name in sorted(imports)),
        ")",
        "",
        f"with Studio(capture_method=CaptureMethod.{method.name}{adapter}) as studio:",
        f"    window = studio.select_window({title!r}, pid={pid})",
        *(f"    {line}" for line in prefix),
        f"    frame = studio.capture(window=window, client_only=True{capture_area})",
        *(f"    {line}" for line in (area if command.operation != "capture" else [])),
        *(f"    {line}" for line in body),
        "    print(result)",
        "",
    ]
    return "\n".join(lines)

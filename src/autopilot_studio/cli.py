"""Headless command line for the public automation API."""

import argparse
import json
import sys
from dataclasses import asdict, is_dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from . import api, examples
from ._bmp import MAX_FILE_BYTES
from .catalog import operations
from .dispatcher import main as runtime_main


def _json(value: object) -> object:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (UUID, Decimal, Path)):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    raise TypeError(f"Cannot serialize {type(value).__name__}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="autopilot", description="Local Windows automation")
    parser.add_argument(
        "--version", action="version", version=f"AutoPilot Studio API {api.API_VERSION}"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    help_command = commands.add_parser("help", help="search the offline API reference")
    help_command.add_argument("query", nargs="?", default="")
    example = commands.add_parser("example", help="run a built-in Python example")
    example.add_argument("name", choices=("basics", "window"))
    example.add_argument("--title")
    example.add_argument("--pid", type=int)
    windows = commands.add_parser("windows", help="list windows matching all filters")
    windows.add_argument("--title")
    windows.add_argument("--pid", type=int)
    windows.add_argument("--exe")
    input_command = commands.add_parser("input", help="send a key to an explicit foreground window")
    input_command.add_argument("--title", required=True)
    input_command.add_argument("--pid", type=int)
    input_command.add_argument("--key", required=True)
    input_command.add_argument("--confirm-input", action="store_true", required=True)
    for name in ("capture", "vision", "ocr"):
        command = commands.add_parser(name)
        target = command.add_mutually_exclusive_group(required=True)
        target.add_argument("--title", help="exact title of a window")
        target.add_argument("--monitor", type=int, help="zero-based monitor index")
        target.add_argument(
            "--desktop", action="store_true", help="explicitly select virtual desktop"
        )
        command.add_argument("--pid", type=int)
        command.add_argument("--client-only", action="store_true")
        command.add_argument("--area", nargs=4, type=int, metavar=("X", "Y", "WIDTH", "HEIGHT"))
        command.add_argument(
            "--method", choices=list(api.CaptureMethod), default=api.CaptureMethod.AUTO
        )
        command.add_argument("--timeout", type=float, default=5)
        if name == "capture":
            command.add_argument(
                "--output", type=Path, help="explicit BMP, PNG or JPEG output path"
            )
        elif name == "vision":
            search = command.add_mutually_exclusive_group(required=True)
            search.add_argument("--template", type=Path)
            search.add_argument("--color", nargs=3, type=int, metavar=("R", "G", "B"))
            command.add_argument("--threshold", type=float, default=1)
            command.add_argument("--tolerance", type=int, default=0)
        else:
            command.add_argument("--engine", choices=("tesseract", "windows"), default="tesseract")
            command.add_argument("--executable", type=Path)
            command.add_argument("--tessdata", type=Path)
            command.add_argument("--language", action="append")
            command.add_argument("--line", action="store_true")
            command.add_argument("--digits", action="store_true")
            command.add_argument("--locale", choices=("ru-RU", "en-US", "en-GB"))
    commands.add_parser("run", help="manage scripts through the local dispatcher")
    commands.add_parser("project", help="create and run local Python projects")
    commands.add_parser("security", help="manage Windows credentials")
    commands.add_parser("plugin", help="inspect and test isolated developer plugins")
    return parser


def _frame(studio: api.Studio, args: argparse.Namespace) -> api.FrameRef:
    window = studio.select_window(args.title, pid=args.pid) if args.title is not None else None
    monitor = None
    if args.monitor is not None:
        monitors = studio.frames.monitors()
        if not 0 <= args.monitor < len(monitors):
            raise ValueError("Monitor index out of range")
        monitor = monitors[args.monitor]
    area = None
    if args.area is not None:
        x, y, width, height = args.area
        area = api.Rect(x, y, width, height, api.CoordinateSpace(api.CoordinateOrigin.SCREEN))
    return studio.capture(
        window=window,
        monitor=monitor,
        area=area,
        client_only=args.client_only,
        timeout=args.timeout,
    )


def _use_frame(args: argparse.Namespace) -> object:
    if args.title is None and (args.pid is not None or args.client_only):
        raise ValueError("--pid and --client-only require --title")
    adapter: api.OcrAdapter | None = None
    if args.command == "ocr":
        if args.engine == "windows":
            if args.executable is not None or args.tessdata is not None:
                raise ValueError("--executable and --tessdata require Tesseract")
            adapter = api.WindowsOcr()
        else:
            adapter = api.TesseractOcr(args.executable, args.tessdata)
    with api.Studio(capture_method=api.CaptureMethod(args.method), ocr_adapter=adapter) as studio:
        frame = _frame(studio, args)
        owner = studio.owner
        if args.command == "capture":
            if args.output is not None:
                destination = args.output.resolve()
                studio.frames.export(
                    owner, frame, destination, authorize=lambda path: path == destination
                )
            return {
                "frame": frame,
                "attempts": studio.frames.attempts(owner, frame),
                "output": args.output,
            }
        if args.command == "vision":
            if args.template is not None:
                with args.template.open("rb") as source:
                    template = api.Template(source.read(MAX_FILE_BYTES + 1))
                return studio.vision.find_one(
                    owner,
                    frame,
                    template,
                    api.SearchOptions(threshold=args.threshold, timeout=args.timeout),
                )
            color = tuple(args.color)
            return studio.pixels.find_color(
                owner,
                frame,
                color,
                tolerance=args.tolerance,
                search=api.PixelSearch(timeout=args.timeout),
            )
        options = api.OcrOptions(
            languages=tuple(args.language or ("eng",)),
            mode=api.OcrMode.LINE if args.line else api.OcrMode.BLOCK,
            digits_only=args.digits,
            timeout=args.timeout,
        )
        if args.locale is not None:
            return studio.ocr.recognize_number(owner, frame, args.locale, options=options)
        return studio.ocr.recognize(owner, frame, options)


def _dispatch(args: argparse.Namespace) -> object:
    match args.command:
        case "help":
            return operations(args.query)
        case "example":
            if args.name == "basics":
                return examples.basics()
            if args.title is None:
                raise ValueError("The window example requires --title")
            return examples.window(args.title, pid=args.pid)
        case "windows":
            with api.WindowManager() as windows:
                return windows.find_windows(title=args.title, pid=args.pid, exe=args.exe)
        case "input":
            with api.Studio() as studio:
                window = studio.select_window(args.title, pid=args.pid)
                studio.send_input(window, api.KeyPress(args.key), confirm=args.confirm_input)
            return {"status": "ok"}
        case _:
            return _use_frame(args)


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == ["run"]:
        return runtime_main(arguments[1:])
    if arguments[:1] == ["project"]:
        from .project_cli import main as project_main

        return project_main(arguments[1:])
    if arguments[:1] == ["security"]:
        from ._security_cli import main as security_main

        return security_main(arguments[1:])
    if arguments[:1] == ["plugin"]:
        from ._plugin_cli import main as plugin_main

        return plugin_main(arguments[1:])
    args = _parser().parse_args(arguments)
    try:
        result = _dispatch(args)
        if isinstance(result, api.NoMatch):
            result = {"status": "no_match"}
        elif isinstance(result, api.LowConfidence):
            result = {"status": "low_confidence", "score": result.score}
        print(json.dumps(result, default=_json, allow_nan=False))
        return 0
    except (api.WindowError, api.RunError, ValueError, OSError) as error:
        if isinstance(error, (api.WindowError, api.RunError)):
            code = error.code.value
        else:
            code = "invalid_request" if isinstance(error, ValueError) else "io_error"
        print(json.dumps({"error": code, "message": str(error)}), file=sys.stderr)
        return 1

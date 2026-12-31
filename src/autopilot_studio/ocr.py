"""Offline OCR adapters for owned captured frames."""

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from struct import pack
from threading import Event
from typing import Protocol

from ._ocr_winrt import WINDOWS_OCR_SCRIPT
from .capture import CaptureError, CaptureService
from .contracts import ErrorCode, Frame, FrameRef, InstanceId, OcrResult, OcrSpan, Rect
from .pixels import _Operation, _region

_MAX_PIXELS = 16 * 1024 * 1024
_MAX_OUTPUT = 16 * 1024 * 1024
_TSV_HEADER = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)


class OcrMode(StrEnum):
    BLOCK = "block"
    LINE = "line"


@dataclass(frozen=True, slots=True)
class OcrOptions:
    languages: tuple[str, ...] = ("eng",)
    mode: OcrMode = OcrMode.BLOCK
    area: Rect | None = None
    digits_only: bool = False
    whitelist: str | None = None
    timeout: float = 10.0
    cancel: Event | None = None


@dataclass(frozen=True, slots=True)
class OcrImage:
    area: Rect
    bmp: bytes


class OcrAdapter(Protocol):
    def recognize(
        self, image: OcrImage, options: OcrOptions, operation: _Operation
    ) -> OcrResult: ...


class OcrService:
    """Recognize a frame region using Tesseract or an explicitly selected local adapter."""

    def __init__(self, captures: CaptureService, adapter: OcrAdapter | None = None) -> None:
        self._captures = captures
        self._adapter = TesseractOcr() if adapter is None else adapter

    def recognize(
        self, owner: InstanceId, ref: FrameRef, options: OcrOptions = OcrOptions()
    ) -> OcrResult:
        operation = _Operation(options.timeout, options.cancel)
        operation.check()
        if (
            not 1 <= len(options.languages) <= 16
            or len(set(options.languages)) != len(options.languages)
            or any(
                re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,31}", lang) is None
                for lang in options.languages
            )
            or options.mode not in (OcrMode.LINE, OcrMode.BLOCK)
        ):
            raise CaptureError(
                ErrorCode.INVALID_REQUEST, "Invalid OCR languages or segmentation mode"
            )
        allowed = options.whitelist
        if allowed is not None and (
            options.digits_only or not 1 <= len(allowed) <= 256 or not allowed.isprintable()
        ):
            raise CaptureError(ErrorCode.INVALID_REQUEST, "Invalid OCR character whitelist")
        with self._captures.borrow(owner, ref, validate_on_exit=True) as frame:
            area = _region(frame, options.area)
            image = OcrImage(area, _encode_bmp(frame, area, operation))
            result = self._adapter.recognize(image, options, operation)
            operation.check()
            return result


class TesseractOcr:
    def __init__(self, executable: Path | None = None, tessdata: Path | None = None) -> None:
        self._executable = executable
        self._tessdata = tessdata

    def recognize(self, image: OcrImage, options: OcrOptions, operation: _Operation) -> OcrResult:
        executable = _tesseract_path(self._executable)
        configuration: tuple[str, ...] = ()
        if self._tessdata is not None:
            data = self._tessdata.resolve()
            if not data.is_dir():
                raise CaptureError(
                    ErrorCode.UNSUPPORTED, "Tesseract language data directory is unavailable"
                )
            configuration = ("--tessdata-dir", str(data))
        code, inventory = _run((executable, "--list-langs", *configuration), None, operation)
        if code != 0:
            raise CaptureError(
                ErrorCode.TARGET_UNAVAILABLE, "Cannot list local Tesseract languages"
            )
        installed = set(_decode(inventory).splitlines()[1:])
        missing = tuple(language for language in options.languages if language not in installed)
        if missing:
            raise CaptureError(
                ErrorCode.UNSUPPORTED, f"Tesseract language unavailable: {', '.join(missing)}"
            )
        arguments = (
            executable,
            "stdin",
            "stdout",
            "-l",
            "+".join(options.languages),
            "--psm",
            "7" if options.mode == OcrMode.LINE else "6",
            *configuration,
        )
        allowed = "0123456789" if options.digits_only else options.whitelist
        if allowed is not None:
            arguments += ("-c", f"tessedit_char_whitelist={allowed}")
        code, output = _run(arguments + ("-c", "tessedit_create_tsv=1"), image.bmp, operation)
        if code != 0:
            raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Local Tesseract recognition failed")
        return _parse_tsv(output, image.area, "tesseract", operation)


class WindowsOcr:
    """Use the Windows OCR capability with one installed language per request."""

    def recognize(self, image: OcrImage, options: OcrOptions, operation: _Operation) -> OcrResult:
        if sys.platform != "win32":
            raise CaptureError(ErrorCode.UNSUPPORTED, "Windows OCR requires Windows")
        if len(options.languages) != 1 or options.digits_only or options.whitelist is not None:
            raise CaptureError(
                ErrorCode.UNSUPPORTED,
                "Windows OCR supports one language and no character whitelist",
            )
        language = {"eng": "en-US", "rus": "ru"}.get(options.languages[0])
        if language is None:
            raise CaptureError(
                ErrorCode.UNSUPPORTED, "Only English and Russian are mapped for Windows OCR"
            )
        windows = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        executable = windows / "System32/WindowsPowerShell/v1.0/powershell.exe"
        args = (
            str(executable),
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            WINDOWS_OCR_SCRIPT,
        )
        env = dict(os.environ, AUTOPILOT_OCR_LANGUAGE=language)
        code, output = _run(args, image.bmp, operation, env=env)
        if code == 20:
            raise CaptureError(
                ErrorCode.UNSUPPORTED, "Windows OCR language capability is unavailable"
            )
        if code == 21:
            raise CaptureError(
                ErrorCode.INVALID_REQUEST, "Image exceeds Windows OCR dimension limit"
            )
        if code != 0:
            raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Local Windows OCR recognition failed")
        result = _parse_tsv(output, image.area, "windows-ocr", operation)
        if options.mode == OcrMode.LINE and len(result.lines) > 1:
            raise CaptureError(ErrorCode.INVALID_REQUEST, "Windows OCR found more than one line")
        return result


def _tesseract_path(configured: Path | None) -> str:
    if configured is not None:
        path = configured.resolve()
        if path.is_file() and (sys.platform != "win32" or path.suffix.lower() == ".exe"):
            return str(path)
    else:
        name = "tesseract.exe" if sys.platform == "win32" else "tesseract"
        for directory in map(Path, os.get_exec_path()):
            if directory.is_absolute() and (directory / name).is_file():
                return str(directory / name)
        if sys.platform == "win32":
            path = (
                Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tesseract-OCR" / name
            )
            if path.is_absolute() and path.is_file():
                return str(path)
    raise CaptureError(ErrorCode.UNSUPPORTED, "Tesseract executable is unavailable")


def _run(
    args: tuple[str, ...],
    payload: bytes | None,
    operation: _Operation,
    *,
    env: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    operation.check()
    try:
        process = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            env=env,
        )
    except OSError as error:
        code = (
            ErrorCode.UNSUPPORTED
            if isinstance(error, FileNotFoundError)
            else ErrorCode.ACCESS_DENIED
            if isinstance(error, PermissionError)
            else ErrorCode.TARGET_UNAVAILABLE
        )
        raise CaptureError(code, "Cannot start the local OCR executable") from error
    try:
        with process:
            try:
                while True:
                    try:
                        output, _ = process.communicate(
                            payload, timeout=min(0.05, operation.remaining())
                        )
                        operation.check()
                        return process.returncode, output
                    except subprocess.TimeoutExpired:
                        payload = None
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
    except OSError as error:
        raise CaptureError(
            ErrorCode.TARGET_UNAVAILABLE, "Local OCR process communication failed"
        ) from error


def _encode_bmp(frame: Frame, area: Rect, operation: _Operation) -> bytes:
    if area.width * area.height > _MAX_PIXELS:
        raise CaptureError(ErrorCode.FRAME_MEMORY_LIMIT, "OCR image exceeds the pixel limit")
    stride = (area.width * 3 + 3) & ~3
    size = stride * area.height
    dpi = round((frame.ref.dpi or 96) / 0.0254)
    header = pack("<2sIII", b"BM", 54 + size, 0, 54)
    header += pack("<IiiHHIIiiII", 40, area.width, -area.height, 1, 24, 0, size, dpi, dpi, 0, 0)
    output = bytearray(header) + bytearray(size)
    for y in range(area.height):
        operation.check()
        start = (area.top + y) * frame.descriptor.stride_bytes + area.left * 4
        end = start + area.width * 4
        target = 54 + y * stride
        for channel in range(3):
            output[target + channel : target + area.width * 3 : 3] = frame.pixels[
                start + channel : end : 4
            ]
    return bytes(output)


def _decode(data: bytes) -> str:
    if len(data) > _MAX_OUTPUT:
        raise CaptureError(ErrorCode.FRAME_MEMORY_LIMIT, "OCR output exceeds the size limit")
    try:
        return data.decode("utf-8-sig")
    except UnicodeError as error:
        raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "OCR output is not valid UTF-8") from error


def _parse_tsv(data: bytes, area: Rect, engine: str, operation: _Operation) -> OcrResult:
    rows = iter(_decode(data).splitlines())
    if next(rows, None) != _TSV_HEADER:
        raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Invalid OCR TSV header")
    groups: dict[tuple[int, ...], list[OcrSpan]] = {}
    words = []
    try:
        for index, row in enumerate(rows):
            if index % 256 == 0:
                operation.check()
            if not row:
                continue
            fields = row.split("\t", 11)
            if len(fields) != 12 or fields[0] not in ("1", "2", "3", "4", "5"):
                raise ValueError("Invalid TSV row")
            text = fields[11].strip()
            if fields[0] != "5" or not text:
                continue
            key = tuple(map(int, fields[1:5]))
            x, y, width, height = map(int, fields[6:10])
            confidence = float(fields[10])
            if (
                min(key) < 1
                or x < 0
                or y < 0
                or width <= 0
                or height <= 0
                or x + width > area.width
                or y + height > area.height
                or (confidence != -1 and not 0 <= confidence <= 100)
            ):
                raise ValueError("Invalid OCR word geometry or confidence")
            bounds = Rect(area.left + x, area.top + y, width, height, area.space)
            word = OcrSpan(text, bounds, None if confidence == -1 else confidence / 100)
            words.append(word)
            groups.setdefault(key, []).append(word)
    except ValueError as error:
        raise CaptureError(ErrorCode.TARGET_UNAVAILABLE, "Invalid OCR word record") from error
    lines = tuple(_line(group, area) for group in groups.values())
    return OcrResult("\n".join(line.text for line in lines), engine, tuple(words), lines=lines)


def _line(words: list[OcrSpan], area: Rect) -> OcrSpan:
    left = min(word.area.left for word in words)
    top = min(word.area.top for word in words)
    right = max(word.area.left + word.area.width for word in words)
    bottom = max(word.area.top + word.area.height for word in words)
    scores = [word.confidence for word in words if word.confidence is not None]
    return OcrSpan(
        " ".join(word.text for word in words),
        Rect(left, top, right - left, bottom - top, area.space),
        sum(scores) / len(scores) if len(scores) == len(words) else None,
    )

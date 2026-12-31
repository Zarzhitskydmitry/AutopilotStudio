"""Path and atomic-file operations for project data."""

import json
import os
import re
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep

from .contracts import ErrorCode, RunError

MAX_FILE = 2 * 1024 * 1024
MANIFEST = "autopilot.json"
LOCK = "autopilot.lock.json"
PRIVATE = {".git", ".venv", ".autopilot", "__pycache__", "credentials.json", "secrets.json"}
_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$)", re.I)


class ProjectError(RunError):
    """A project operation failed without including file content in the error."""


def invalid(message: str) -> ProjectError:
    return ProjectError(ErrorCode.INVALID_REQUEST, message)


def private(part: str) -> bool:
    name = part.casefold()
    return (
        name in PRIVATE
        or name == ".env"
        or name.startswith(".env.")
        or name.endswith((".pem", ".key", ".pfx", ".p12", ".kdbx"))
    )


def parts(path: str) -> tuple[str, ...]:
    if path == ".":
        return ()
    result = tuple(path.split("/"))
    if len(path) > 512 or any(
        not part
        or part in (".", "..")
        or part.endswith((" ", "."))
        or re.search(r'[\\:*?"<>|\x00-\x1f]', part)
        or _DEVICE.fullmatch(part.split(".")[0])
        for part in result
    ):
        raise invalid("Expected a portable, project-relative path")
    return result


def is_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def contained(root: Path, relative: str, *, user: bool = True) -> Path:
    segments = parts(relative)
    if user and (
        any(private(part) for part in segments) or relative.casefold() in (MANIFEST, LOCK)
    ):
        raise ProjectError(ErrorCode.ACCESS_DENIED, "This project path is reserved")
    path = root
    for segment in segments:
        path /= segment
        if is_link(path):
            raise ProjectError(
                ErrorCode.ACCESS_DENIED, "Project paths cannot use links or junctions"
            )
    if is_link(root) or not path.resolve().is_relative_to(root):
        raise ProjectError(ErrorCode.ACCESS_DENIED, "Project path is outside the root")
    return path


def read_bytes(path: Path) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise invalid("Project file exceeds 2 MiB")
    return data


def _unique(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    if len(result) != len(items):
        raise invalid("Duplicate fields in project JSON")
    return result


def read_json(path: Path) -> object:
    try:
        return json.loads(read_bytes(path).decode("utf-8"), object_pairs_hook=_unique)
    except UnicodeError, ValueError, RecursionError:
        raise invalid("Invalid project JSON") from None


def write_bytes(root: Path, path: Path, data: bytes) -> None:
    if len(data) > MAX_FILE:
        raise invalid("Project file exceeds 2 MiB")
    relative = path.relative_to(root).as_posix()
    contained(root, relative, user=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(3):
            contained(root, relative, user=False)
            try:
                temporary.replace(path)
                break
            except PermissionError as error:
                # Windows can briefly deny replacement while a reader has the file open.
                if getattr(error, "winerror", None) not in (5, 32, 33) or attempt == 2:
                    raise
                sleep(0.03 * (attempt + 1))
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_json(root: Path, path: Path, value: object) -> None:
    write_bytes(root, path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())

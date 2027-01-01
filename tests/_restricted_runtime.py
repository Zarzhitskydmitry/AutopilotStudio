"""Stage a private CPython layout for the restricted startup compatibility test."""

import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from struct import calcsize

import autopilot_studio
from autopilot_studio.contracts import ErrorCode, RunError

_MAX_SCRIPT = 1024 * 1024
_PYTHON_PACKAGE = Path(autopilot_studio.__file__).parent
_OMIT = {"__pycache__", "site-packages", "test", "tests", "ensurepip", "idlelib", "tkinter"}


@dataclass(frozen=True, slots=True)
class WorkerLayout:
    python: Path
    script: Path


def check_platform() -> None:
    if sys.platform != "win32" or calcsize("P") != 8 or sys.getwindowsversion().build < 19041:
        raise RunError(ErrorCode.UNSUPPORTED, "Restricted execution requires supported Windows x64")


def _ignore(directory: str, names: list[str]) -> set[str]:
    parent = Path(directory)
    return {
        name
        for name in names
        if name.casefold() in _OMIT or (parent / name).is_symlink() or (parent / name).is_junction()
    }


def stage_worker(root: Path, source: Path) -> WorkerLayout:
    check_platform()
    base = Path(sys.base_prefix)
    exe = base / "python.exe"
    parts = (exe, base / "Lib", base / "DLLs")
    if not exe.is_file() or any(
        path.is_symlink() or path.is_junction() or not path.exists() for path in parts
    ):
        raise RunError(ErrorCode.UNSUPPORTED, "The installed CPython layout cannot be isolated")
    with source.open("rb") as stream:
        data = stream.read(_MAX_SCRIPT + 1)
    if len(data) > _MAX_SCRIPT:
        raise RunError(ErrorCode.INVALID_REQUEST, "Restricted script exceeds the 1 MiB limit")
    program = root / "python.exe"
    shutil.copyfile(exe, program)
    for binary in base.glob("*.dll"):
        if binary.is_file() and not binary.is_symlink():
            shutil.copyfile(binary, root / binary.name)
    for name in ("Lib", "DLLs"):
        shutil.copytree(base / name, root / name, ignore=_ignore, copy_function=shutil.copyfile)
    package_root = root / "app"
    package = package_root / "autopilot_studio"
    package.mkdir(parents=True)
    for module in _PYTHON_PACKAGE.glob("*.py"):
        if module.is_file() and not module.is_symlink():
            shutil.copyfile(module, package / module.name)
    script = root / "entry.py"
    script.write_bytes(data)
    (root / "python._pth").write_text("Lib\nDLLs\napp\n", encoding="ascii")
    return WorkerLayout(program, script)

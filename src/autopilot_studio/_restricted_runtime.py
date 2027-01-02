"""Load an explicitly provisioned CPython bundle for the Windows LPAC worker."""

import hashlib
import ntpath
import os
import re
import shutil
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryFile

from .contracts import ErrorCode, RunError

_MAX_SCRIPT = 1024 * 1024
_MAX_ARCHIVE = 64 * 1024 * 1024
_MAX_EXPANDED = 256 * 1024 * 1024
_OMIT = {"__pycache__", "site-packages", "test", "tests", "ensurepip", "idlelib", "tkinter"}
_REQUIRED = {
    "python.exe",
    "python314.dll",
    "libffi-8.dll",
    "dlls/_ctypes.pyd",
    "lib/encodings/__init__.py",
}
_VERIFIED_WINDOWS = {(26300, 10251), (19044, 1288)}


def check_platform() -> None:
    if sys.platform != "win32" or os.environ.get("PROCESSOR_ARCHITECTURE", "").upper() != "AMD64":
        raise RunError(ErrorCode.UNSUPPORTED, "Restricted execution requires verified Windows x64")
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
        ) as key:
            revision, _ = winreg.QueryValueEx(key, "UBR")
    except OSError as error:
        raise RunError(ErrorCode.UNSUPPORTED, "Cannot verify the Windows revision") from error
    if (sys.getwindowsversion().build, revision) not in _VERIFIED_WINDOWS:
        raise RunError(
            ErrorCode.UNSUPPORTED, "Restricted execution is unavailable on this Windows build"
        )


@dataclass(frozen=True, slots=True)
class RestrictedRuntime:
    archive: Path
    sha256: str

    @classmethod
    def configured(cls) -> RestrictedRuntime | None:
        location = os.getenv("AUTOPILOT_RESTRICTED_RUNTIME")
        digest = os.getenv("AUTOPILOT_RESTRICTED_RUNTIME_SHA256", "")
        if location and re.fullmatch(r"[a-fA-F0-9]{64}", digest):
            path = Path(location)
            if path.is_absolute() and not str(path).startswith("\\\\"):
                return cls(path, digest.lower())
        return None

    def stage(self, root: Path, source: Path) -> Path:
        check_platform()
        with source.open("rb") as stream:
            script = stream.read(_MAX_SCRIPT + 1)
        if len(script) > _MAX_SCRIPT:
            raise RunError(ErrorCode.INVALID_REQUEST, "Restricted script exceeds the 1 MiB limit")
        self._prepare(root)
        entry = root / "entry.py"
        entry.write_bytes(script)
        return entry

    def stage_plugin(self, root: Path, payload: bytes, *, native: bool) -> None:
        check_platform()
        self._prepare(root)
        entry = root / ("extension.dll" if native else "extension.py")
        entry.write_bytes(payload)

    def _prepare(self, root: Path) -> None:
        try:
            self._copy_runtime(root)
        except (OSError, ValueError, zipfile.BadZipFile, NotImplementedError) as error:
            raise RunError(
                ErrorCode.UNSUPPORTED, "Restricted CPython bundle failed verification"
            ) from error

        package = root / "app" / "autopilot_studio"
        package.mkdir(parents=True)
        for module in Path(__file__).parent.glob("*.py"):
            if module.is_file() and not module.is_symlink():
                shutil.copyfile(module, package / module.name)
        (root / "python._pth").write_text("Lib\nDLLs\napp\n", encoding="ascii")

    def _copy_runtime(self, root: Path) -> None:
        digest = hashlib.sha256()
        with self.archive.open("rb") as source, TemporaryFile(dir=root) as snapshot:
            size = 0
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                if size > _MAX_ARCHIVE:
                    raise ValueError("Restricted runtime archive is too large")
                digest.update(chunk)
                snapshot.write(chunk)
            if digest.hexdigest() != self.sha256:
                raise ValueError("Restricted runtime archive digest mismatch")
            snapshot.seek(0)
            with zipfile.ZipFile(snapshot) as archive:
                _extract_runtime(archive, root)


def _extract_runtime(archive: zipfile.ZipFile, root: Path) -> None:
    files: set[str] = set()
    members = archive.infolist()
    if len(members) > 16000 or sum(item.file_size for item in members) > _MAX_EXPANDED:
        raise ValueError("Restricted runtime archive exceeds the extraction limits")
    for item in members:
        if item.is_dir():
            continue
        name = PurePosixPath(item.filename)
        parts = name.parts
        if (
            not parts
            or name.is_absolute()
            or any(part in {"..", "."} or "\\" in part or ntpath.isreserved(part) for part in parts)
            or (item.external_attr >> 28) == 0xA
            or item.flag_bits & 1
            or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
        ):
            raise ValueError("Invalid restricted runtime entry")
        lower = tuple(part.casefold() for part in parts)
        if _OMIT.intersection(lower):
            continue
        if len(parts) == 1:
            if lower[0] != "python.exe" and name.suffix.casefold() != ".dll":
                raise ValueError("Unexpected restricted runtime file")
        elif lower[0] not in {"lib", "dlls"}:
            raise ValueError("Unexpected restricted runtime directory")
        key = "/".join(lower)
        if key in files:
            raise ValueError("Duplicate restricted runtime file")
        files.add(key)
        target = root.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(item) as source, target.open("xb") as destination:
            shutil.copyfileobj(source, destination)
    if not _REQUIRED <= files:
        raise ValueError("Incomplete restricted runtime archive")

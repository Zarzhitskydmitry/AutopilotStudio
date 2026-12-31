"""Bounded ZIP exchange for portable projects."""

import hashlib
import json
import os
import re
import stat
import unicodedata
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile, ZipInfo

from ._project_files import (
    MANIFEST,
    ProjectError,
    _unique,
    contained,
    invalid,
    is_link,
    parts,
    private,
)
from .projects import Project, ProjectManifest

INDEX = "archive-index.json"
MAX_ENTRIES = 1024
MAX_FILE = 32 * 1024 * 1024
MAX_TOTAL = 128 * 1024 * 1024
_PRIVATE = {
    ".aws",
    ".ssh",
    ".gnupg",
    ".npmrc",
    ".netrc",
    "_netrc",
    ".pypirc",
    ".git-credentials",
    "secrets.toml",
    "id_rsa",
    "id_ed25519",
}
_CREDENTIAL = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----|"
    rb"github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|"
    rb"(?:AKIA|ASIA)[A-Z0-9]{16}|(?:sk-(?:proj-|ant-)?)[A-Za-z0-9_-]{20,}|"
    rb"https?://[^/\s:@]+:[^/\s@]+@|"
    rb"""(?i:(?:password|api[_-]?key|access[_-]?token|client[_-]?secret)["']?\s*[:=]\s*["'][^"'\r\n]{4,}["'])"""
)


def excluded(name: str) -> bool:
    return private(name) or name.casefold() in _PRIVATE


def check_content(data: bytes, manifest: ProjectManifest | None = None) -> None:
    if _CREDENTIAL.search(data) or (
        manifest is not None
        and any(
            (value := os.environ.get(source)) and value.encode() in data
            for _, profile in manifest.profiles
            for _, source in profile.secret_refs
        )
    ):
        raise invalid("File content matches a credential or local secret")


def _key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def portable_name(name: str) -> tuple[str, ...]:
    segments = parts(name)
    if not segments or any(excluded(part) for part in segments):
        raise invalid("Archive or Git path is reserved")
    return segments


def _validate_names(files: list[str], directories: list[str]) -> None:
    seen: dict[str, tuple[str, bool]] = {}
    explicit: set[str] = set()
    if len(files) + len(directories) > MAX_ENTRIES:
        raise invalid("Too many project archive entries")
    for entries, directory in ((files, False), (directories, True)):
        for name in entries:
            path = portable_name(name)
            if _key(name) == INDEX or _key(name) in explicit:
                raise invalid("Duplicate or reserved project archive entry")
            explicit.add(_key(name))
            for depth in range(1, len(path) + 1):
                full = "/".join(path[:depth])
                kind = directory or depth < len(path)
                if seen.setdefault(_key(full), (full, kind)) != (full, kind):
                    raise invalid("Colliding project archive paths")


def _read(stream: ZipFile, entry: ZipInfo, limit: int) -> bytes:
    mode = stat.S_IFMT(entry.external_attr >> 16)
    if (
        entry.orig_filename != entry.filename
        or entry.is_dir()
        or mode not in (0, stat.S_IFREG)
        or entry.external_attr & 0x400
        or entry.flag_bits & 1
        or entry.file_size > limit
    ):
        raise invalid("Unsupported project archive member or size")
    with stream.open(entry) as member:
        data = member.read(limit + 1)
    if len(data) != entry.file_size:
        raise invalid("Invalid project archive member size")
    return data


def export_archive(project: Project, destination: Path) -> Path:
    destination = destination.parent.resolve(strict=True) / destination.name
    if destination.exists() or is_link(destination):
        raise invalid("Choose a new archive file")
    if destination.is_relative_to(project.root):
        raise invalid("Choose an archive file outside the source project")
    files = [
        name for name in project.files() if not any(excluded(part) for part in name.split("/"))
    ]
    directories: list[str] = []
    for parent, subdirs, names in os.walk(project.root):
        folder = Path(parent)
        subdirs[:] = [name for name in subdirs if not excluded(name) and not is_link(folder / name)]
        if folder != project.root and not subdirs and not names:
            directories.append(folder.relative_to(project.root).as_posix())
    _validate_names(files, directories)
    for name in (*files, *directories):
        check_content(name.encode(), project.manifest)
    if MANIFEST not in files:
        raise invalid("Project manifest is unavailable")
    total = 0
    with NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
        temp = Path(handle.name)
    try:
        hashes = {}
        with ZipFile(temp, "w", compression=ZIP_DEFLATED) as archive:
            for name in files:
                path = contained(project.root, name, user=False)
                info = path.stat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise invalid("Archive requires a regular project file")
                with path.open("rb") as source:
                    data = source.read(MAX_FILE + 1)
                total += len(data)
                if len(data) > MAX_FILE or total > MAX_TOTAL:
                    raise invalid("Project archive exceeds size limits")
                check_content(data, project.manifest)
                hashes[name] = hashlib.sha256(data).hexdigest()
                archive.writestr(name, data)
            archive.writestr(
                INDEX, json.dumps({"schema": 1, "files": hashes, "directories": directories})
            )
        if os.name == "nt":
            temp.rename(destination)
        else:
            os.link(temp, destination)
    finally:
        temp.unlink(missing_ok=True)
    return destination


def import_archive(source: Path, destination: Path) -> Project:
    if (
        not source.is_file()
        or is_link(source)
        or source.stat().st_size > MAX_TOTAL + 2 * 1024 * 1024
    ):
        raise invalid("Expected a bounded, regular project archive")
    destination = destination.parent.resolve(strict=True) / destination.name
    if destination.exists() or is_link(destination):
        raise invalid("Choose a new project directory")
    with TemporaryDirectory(dir=destination.parent) as temp:
        root = Path(temp).resolve() / "project"
        root.mkdir()
        try:
            with ZipFile(source) as archive:
                entries = archive.infolist()
                names = [entry.filename for entry in entries if entry.filename != INDEX]
                if len(names) != len(entries) - 1:
                    raise invalid("Expected exactly one project archive index")
                index = json.loads(
                    _read(archive, archive.getinfo(INDEX), 1024 * 1024), object_pairs_hook=_unique
                )
                if (
                    not isinstance(index, dict)
                    or set(index) != {"schema", "files", "directories"}
                    or type(index["schema"]) is not int
                    or index["schema"] != 1
                    or not isinstance(index["files"], dict)
                    or not isinstance(index["directories"], list)
                    or not all(isinstance(name, str) for name in index["directories"])
                    or set(names) != set(index["files"])
                    or MANIFEST not in names
                ):
                    raise invalid("Invalid project archive index")
                _validate_names(names, index["directories"])
                manifest = ProjectManifest.parse(
                    json.loads(
                        _read(archive, archive.getinfo(MANIFEST), 2 * 1024 * 1024),
                        object_pairs_hook=_unique,
                    )
                )
                for name in (*names, *index["directories"]):
                    check_content(name.encode(), manifest)
                if sum(entry.file_size for entry in entries if entry.filename != INDEX) > MAX_TOTAL:
                    raise invalid("Project archive exceeds size limits")
                for entry in entries:
                    if entry.filename == INDEX:
                        continue
                    data = _read(archive, entry, MAX_FILE)
                    if hashlib.sha256(data).hexdigest() != index["files"][entry.filename]:
                        raise invalid("Project archive checksum mismatch")
                    check_content(data, manifest)
                    path = contained(root, entry.filename, user=False)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as file:
                        file.write(data)
                for name in index["directories"]:
                    contained(root, name, user=False).mkdir(parents=True, exist_ok=True)
            project = Project.open(root)
        except ProjectError:
            raise
        except BadZipFile, ValueError, RuntimeError, RecursionError:
            raise invalid("Invalid or unsupported project archive") from None
        if destination.exists() or is_link(destination):
            raise invalid("Choose a new project directory")
        root.rename(destination)
    return Project(destination, project.manifest)

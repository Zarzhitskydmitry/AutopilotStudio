"""Read a plugin package without executing install code or extracting an archive."""

import ctypes
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile, ZipInfo

from ._project_archive import MAX_ENTRIES, MAX_FILE, MAX_TOTAL, _read, _validate_names
from ._project_files import is_link
from .contracts import ErrorCode, RunError
from .plugin_sdk import PluginManifest, parse_manifest
from .plugins import artifact_limit, validate_artifact
from .projects import LaunchProfile

MANIFEST_NAME = "plugin.json"
_MANIFEST_LIMIT = 65536


@dataclass(frozen=True, slots=True)
class PluginSource:
    kind: str
    location: str


def _invalid(message: str) -> RunError:
    return RunError(ErrorCode.INVALID_REQUEST, message)


def _local(value: str) -> Path:
    path = Path(value).absolute()
    if str(path).startswith(("\\\\", "//")) or (
        os.name == "nt" and ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 4
    ):
        raise _invalid("Select a local filesystem path")
    if any(is_link(part) for part in (path, *path.parents)):
        raise _invalid("Plugin package paths cannot contain links or junctions")
    return path.resolve(strict=True)


def _file(path: Path, limit: int) -> bytes:
    path = _local(str(path))
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise _invalid("Expected a bounded, regular plugin package file")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise _invalid("Plugin package file exceeds its size limit")
    return data


def _package(
    read: Callable[[str, int], bytes],
) -> tuple[PluginManifest, bytes, bytes]:
    raw = read(MANIFEST_NAME, _MANIFEST_LIMIT)
    manifest = parse_manifest(raw)
    payload = read(manifest.entry, artifact_limit(manifest))
    validate_artifact(manifest, payload)
    return manifest, raw, payload


def _archive(path: Path) -> tuple[PluginManifest, bytes, bytes]:
    if not path.is_file() or path.stat().st_size > MAX_TOTAL:
        raise _invalid("Expected a bounded ZIP plugin package")
    try:
        with ZipFile(path) as archive:
            files: dict[str, ZipInfo] = {}
            directories = []
            total = 0
            entries = archive.infolist()
            if len(entries) > MAX_ENTRIES:
                raise _invalid("Too many plugin archive entries")
            for entry in entries:
                directory = entry.is_dir()
                mode = stat.S_IFMT(entry.external_attr >> 16)
                total += entry.file_size
                if (
                    entry.orig_filename != entry.filename
                    or entry.external_attr & 0x400
                    or entry.flag_bits & 1
                    or mode not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
                    or entry.file_size > MAX_FILE
                    or total > MAX_TOTAL
                ):
                    raise _invalid("Unsupported plugin archive member or size")
                if directory:
                    directories.append(entry.filename[:-1])
                elif entry.filename in files:
                    raise _invalid("Duplicate plugin archive entry")
                else:
                    files[entry.filename] = entry
            _validate_names(list(files), directories)
            manifests = [
                name
                for name in files
                if name.count("/") <= 1 and name.split("/")[-1] == MANIFEST_NAME
            ]
            if len(manifests) != 1:
                raise _invalid("ZIP must contain one plugin.json at its root or one level below")
            prefix = manifests[0].removesuffix(MANIFEST_NAME)
            return _package(lambda name, limit: _read(archive, files[prefix + name], limit))
    except (BadZipFile, KeyError, NotImplementedError, RuntimeError) as error:
        if isinstance(error, RunError):
            raise
        raise _invalid("Cannot read the ZIP plugin package") from None


def _git(
    location: str,
    allow_network: bool,
) -> tuple[PluginManifest, bytes, bytes]:
    url = urlsplit(location)
    remote = url.scheme.casefold() == "https"
    if remote:
        if (
            not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or "\\" in location
            or any(char.isspace() or ord(char) < 32 for char in location)
        ):
            raise _invalid("Use an HTTPS Git URL without credentials, query or fragment")
        if not allow_network:
            raise RunError(ErrorCode.ACCESS_DENIED, "HTTPS Git requires explicit network consent")
    else:
        if not Path(location).is_absolute():
            raise _invalid("Use an absolute local Git path or HTTPS URL")
        location = str(_local(location))
    executable = shutil.which("git")
    if executable is None:
        raise RunError(ErrorCode.UNSUPPORTED, "Git executable is unavailable")
    env = LaunchProfile().process_environment()
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_LITERAL_PATHSPECS="1",
    )
    with TemporaryDirectory() as work:
        repository = str(Path(work) / "repository")

        def git(*args: str) -> bytes:
            try:
                return subprocess.run(
                    [
                        str(Path(executable).resolve()),
                        "-c",
                        "protocol.allow=never",
                        "-c",
                        f"protocol.{'https' if remote else 'file'}.allow=always",
                        "-c",
                        "http.followRedirects=false",
                        "-c",
                        "credential.helper=",
                        "-c",
                        "fetch.fsckObjects=true",
                        *args,
                    ],
                    cwd=work,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=30,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                ).stdout
            except OSError, subprocess.SubprocessError:
                raise _invalid("Cannot read the selected Git repository") from None

        git(
            "clone",
            "--bare",
            "--no-local",
            "--depth=1",
            "--no-tags",
            "--template=",
            "-q",
            "--",
            location,
            repository,
        )

        def read(name: str, limit: int) -> bytes:
            tree = git("-C", repository, "ls-tree", "-z", "HEAD", "--", name)
            match = re.fullmatch(
                rb"100(?:644|755) blob ([a-f0-9]{40}|[a-f0-9]{64})\t([^\0]+)\0", tree
            )
            if match is None or match[2] != name.encode("ascii"):
                raise _invalid("Git package requires regular plugin.json and entry files at HEAD")
            blob = match[1].decode("ascii")
            if int(git("-C", repository, "cat-file", "-s", blob)) > limit:
                raise _invalid("Git package file exceeds its size limit")
            return git("-C", repository, "cat-file", "blob", blob)

        return _package(read)


def read_source(
    source: PluginSource,
    *,
    allow_network: bool,
) -> tuple[PluginManifest, bytes, bytes]:
    try:
        if source.kind == "git":
            return _git(source.location, allow_network)
        path = _local(source.location)
        if source.kind == "folder" and path.is_dir():
            return _package(lambda name, limit: _file(path / name, limit))
        if source.kind == "archive":
            return _archive(path)
        raise _invalid("Select a plugin folder, ZIP archive or Git repository")
    except OSError:
        raise _invalid("Cannot read the selected plugin package") from None
    except ValueError, RecursionError:
        raise _invalid("Malformed plugin metadata or source") from None

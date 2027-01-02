"""Local projects, launch profiles and recovery drafts."""

import hashlib
import math
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock, Timer
from typing import TYPE_CHECKING, cast
from uuid import UUID, uuid4

from ._permissions import TrustMode, authorize_launch
from ._project_files import (
    LOCK,
    MANIFEST,
    contained,
    invalid,
    is_link,
    parts,
    private,
    read_bytes,
    read_json,
    write_bytes,
    write_json,
)
from ._project_files import ProjectError as ProjectError
from .contracts import ErrorCode, ProjectId, RunError

if TYPE_CHECKING:
    from .runtime import RunSpec

_TEMPLATES = {
    "python": '# Python project\n\ndef main():\n    print("Hello from AutoPilot Studio")\n\n\nif __name__ == "__main__":\n    main()\n',
    "blank": "# Write your Python script here.\n",
}
_SENSITIVE = re.compile(r"password|passwd|secret|token|key|credential|auth|cookie", re.I)
_SYSTEM = (
    "SYSTEMROOT",
    "WINDIR",
    "SYSTEMDRIVE",
    "COMSPEC",
    "PATHEXT",
    "PATH",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "HOMEDRIVE",
    "HOMEPATH",
    "LANG",
)


def _object(value: object, fields: set[str]) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) != fields:
        raise invalid("Invalid project fields")
    return cast(dict[str, object], value)


def _text(value: object) -> str:
    if not isinstance(value, str) or "\0" in value:
        raise invalid("Expected project text")
    return value


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise invalid("Expected a list of strings")
    return tuple(_text(item) for item in value)


def package_name(value: str) -> str:
    if re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9])?", value) is None:
        raise invalid("Invalid Python package name")
    return re.sub(r"[-_.]+", "-", value).lower()


def package_version(value: str) -> str:
    if re.fullmatch(r"[0-9][a-zA-Z0-9._+!-]{0,80}", value) is None:
        raise invalid("Expected an exact Python package version")
    return value


def _env_name(name: str) -> None:
    if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,79}", name) is None or name.upper().startswith(
        ("PYTHON", "PIP_", "AUTOPILOT_", "VIRTUAL_ENV")
    ):
        raise invalid("Invalid or reserved environment variable name")


@dataclass(frozen=True)
class LaunchProfile:
    entry: str = "main.py"
    working_directory: str = "."
    args: tuple[str, ...] = ()
    environment: str = "project"
    variables: tuple[tuple[str, str], ...] = ()
    secret_refs: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        parts(self.entry)
        parts(self.working_directory)
        if not self.entry.lower().endswith(".py") or self.environment not in ("project", "system"):
            raise invalid("Expected a Python entry point and a valid environment")
        if len(self.args) > 32 or sum(len(_text(arg)) for arg in self.args) > 1024:
            raise invalid("Invalid launch arguments")
        keys = set()
        for key, value in (*self.variables, *self.secret_refs):
            _env_name(key)
            if key.upper() in keys:
                raise invalid("Duplicate profile environment variable")
            keys.add(key.upper())
            _text(value)
        for key, _ in self.variables:
            if _SENSITIVE.search(key):
                raise invalid("Sensitive variables must reference external environment variables")
        for _, name in self.secret_refs:
            _env_name(name)

    @classmethod
    def parse(cls, raw: object) -> LaunchProfile:
        row = _object(raw, set(cls.__dataclass_fields__))

        def pairs(key: str) -> tuple[tuple[str, str], ...]:
            value = row[key]
            if not isinstance(value, (list, tuple)):
                raise invalid("Invalid environment variables")
            result = []
            for pair in value:
                name, text = _strings(pair)
                result.append((name, text))
            return tuple(result)

        return cls(
            _text(row["entry"]),
            _text(row["working_directory"]),
            _strings(row["args"]),
            _text(row["environment"]),
            pairs("variables"),
            pairs("secret_refs"),
        )

    def process_environment(self) -> dict[str, str]:
        existing = {key.upper(): value for key, value in os.environ.items()}
        result = {key: existing[key] for key in _SYSTEM if key in existing}
        result.update((key.upper(), value) for key, value in self.variables)
        for key, ref in self.secret_refs:
            if ref.upper() not in existing:
                raise ProjectError(
                    ErrorCode.TARGET_UNAVAILABLE, "A referenced environment variable is unavailable"
                )
            result[key.upper()] = existing[ref.upper()]
        return result


@dataclass(frozen=True)
class ProjectManifest:
    project_id: ProjectId
    name: str
    profiles: tuple[tuple[str, LaunchProfile], ...] = (("default", LaunchProfile()),)
    dependencies: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _text(self.name).strip() or len(self.name) > 100:
            raise invalid("Invalid project name")
        names = [name for name, _ in self.profiles]
        if (
            not names
            or len(set(names)) != len(names)
            or any(re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", name) is None for name in names)
        ):
            raise invalid("Invalid launch profile names")
        self.requirements()

    def requirements(self) -> dict[str, str]:
        pins: dict[str, str] = {}
        for pin in self.dependencies:
            name, marker, version = pin.partition("==")
            key = package_name(name)
            if not marker or key in pins:
                raise invalid("Dependencies must have unique, exact version pins")
            pins[key] = package_version(version)
        return pins

    def wire(self) -> dict[str, object]:
        return {
            "schema": 1,
            "id": str(self.project_id),
            "name": self.name,
            "profiles": {key: asdict(value) for key, value in self.profiles},
            "dependencies": self.dependencies,
        }

    @classmethod
    def parse(cls, raw: object) -> ProjectManifest:
        data = _object(raw, {"schema", "id", "name", "profiles", "dependencies"})
        profiles = data["profiles"]
        if type(data["schema"]) is not int or data["schema"] != 1 or not isinstance(profiles, dict):
            raise invalid("Unsupported project manifest")
        return cls(
            ProjectId(UUID(_text(data["id"]))),
            _text(data["name"]),
            tuple((_text(key), LaunchProfile.parse(value)) for key, value in profiles.items()),
            _strings(data["dependencies"]),
        )


@dataclass(frozen=True)
class Source:
    text: str
    revision: str


@dataclass(frozen=True)
class Draft:
    text: str
    base_revision: str | None
    conflict: bool


class AutosaveBuffer:
    """Persist the latest edit after a quiet interval, without changing the saved file."""

    def __init__(
        self,
        project: Project,
        relative: str,
        base_revision: str | None,
        *,
        delay: float = 1.0,
    ) -> None:
        if not math.isfinite(delay) or not 0 < delay <= 60:
            raise invalid("Invalid autosave interval")
        project._source_path(relative)
        self.project = project
        self.relative = relative
        self.base_revision = base_revision
        self.delay = delay
        self._lock = RLock()
        self._timer: Timer | None = None
        self._pending: str | None = None
        self._generation = 0
        self.error: ProjectError | None = None

    def update(self, text: str) -> None:
        with self._lock:
            self._cancel()
            self._pending = text
            self._timer = Timer(self.delay, self._persist, args=(self._generation,))
            self._timer.daemon = True
            self._timer.start()

    def _cancel(self) -> None:
        self._generation += 1
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _persist(self, generation: int) -> None:
        with self._lock:
            if generation != self._generation or self._pending is None:
                return
            try:
                self.project.autosave(self.relative, self._pending, self.base_revision)
            except OSError, UnicodeError, ProjectError:
                self.error = ProjectError(
                    ErrorCode.TARGET_UNAVAILABLE, "Autosave could not write the draft"
                )
                return
            self._pending = None
            self.error = None

    def flush(self) -> None:
        with self._lock:
            self._cancel()
            self._persist(self._generation)
            if self.error is not None:
                raise self.error

    def discard(self) -> None:
        with self._lock:
            self._cancel()
            self._pending = None
            self.error = None
            self.project.discard_draft(self.relative)


class Project:
    def __init__(self, root: Path, manifest: ProjectManifest) -> None:
        self.root = root
        self.manifest = manifest

    @classmethod
    def create(cls, root: Path, *, template: str = "python", name: str | None = None) -> Project:
        if template not in _TEMPLATES:
            raise invalid("Unknown project template")
        target = root.absolute()
        if is_link(target) or target.exists():
            raise invalid("Choose a new directory for the project")
        target = target.parent.resolve(strict=True) / target.name
        manifest = ProjectManifest(ProjectId(uuid4()), target.name if name is None else name)
        with TemporaryDirectory(dir=target.parent) as stage:
            staged = Path(stage).resolve() / "project"
            staged.mkdir()
            project = cls(staged, manifest)
            project.write_manifest(manifest)
            project.save("main.py", _TEMPLATES[template])
            write_bytes(
                staged,
                staged / ".gitignore",
                b".venv/\n.autopilot/\n.env\n.env.*\n__pycache__/\n*.pem\n*.key\n*.pfx\n*.p12\ncredentials.json\nsecrets.json\n",
            )
            staged.rename(target)
        return cls(target, manifest)

    @classmethod
    def open(cls, root: Path) -> Project:
        actual = root.resolve(strict=True)
        return cls(
            actual, ProjectManifest.parse(read_json(contained(actual, MANIFEST, user=False)))
        )

    def write_manifest(self, manifest: ProjectManifest) -> None:
        if manifest.project_id != self.manifest.project_id:
            raise invalid("A project ID cannot change")
        write_json(self.root, self.root / MANIFEST, manifest.wire())
        self.manifest = manifest

    def files(self) -> tuple[str, ...]:
        result: list[str] = []
        for directory, subdirs, files in os.walk(self.root):
            parent = Path(directory)
            subdirs[:] = [
                name for name in subdirs if not private(name) and not is_link(parent / name)
            ]
            result.extend(
                (parent / name).relative_to(self.root).as_posix()
                for name in files
                if not private(name) and not is_link(parent / name)
            )
        return tuple(sorted(result))

    def path(self, relative: str) -> Path:
        return contained(self.root, relative)

    def read(self, relative: str) -> Source:
        data = read_bytes(self._source_path(relative))
        try:
            return Source(data.decode("utf-8"), hashlib.sha256(data).hexdigest())
        except UnicodeError:
            raise invalid("Expected a UTF-8 project file") from None

    def save(self, relative: str, text: str) -> Source:
        write_bytes(self.root, self._source_path(relative), text.encode("utf-8"))
        return self.read(relative)

    def _draft_file(self, relative: str) -> Path:
        self._source_path(relative)
        key = hashlib.sha256(relative.casefold().encode()).hexdigest()
        return contained(self.root, f".autopilot/drafts/{key}.json", user=False)

    def _source_path(self, relative: str) -> Path:
        if relative == ".":
            raise invalid("Expected a file path inside the project")
        return self.path(relative)

    def _revision(self, relative: str) -> str | None:
        try:
            return self.read(relative).revision
        except FileNotFoundError:
            return None

    def autosave(self, relative: str, text: str, base_revision: str | None) -> None:
        if base_revision is not None and not re.fullmatch(r"[a-f0-9]{64}", base_revision):
            raise invalid("Invalid draft revision")
        write_json(
            self.root,
            self._draft_file(relative),
            {"path": relative, "base": base_revision, "text": text},
        )

    def draft(self, relative: str) -> Draft | None:
        try:
            data = _object(read_json(self._draft_file(relative)), {"path", "base", "text"})
        except FileNotFoundError:
            return None
        if _text(data["path"]).casefold() != relative.casefold():
            raise invalid("Draft does not match the project file")
        revision = _text(data["base"]) if data["base"] is not None else None
        return Draft(_text(data["text"]), revision, self._revision(relative) != revision)

    def recover(self, relative: str) -> Source:
        draft = self.draft(relative)
        if draft is None or draft.conflict:
            raise ProjectError(
                ErrorCode.TARGET_UNAVAILABLE,
                "Draft is unavailable or conflicts with the saved file",
            )
        result = self.save(relative, draft.text)
        self.discard_draft(relative)
        return result

    def discard_draft(self, relative: str) -> None:
        self._draft_file(relative).unlink(missing_ok=True)

    def run_spec(
        self,
        profile: str,
        *,
        trusted: bool = False,
        capture_output: bool = False,
        trust_mode: TrustMode | None = None,
        confirm_user: bool = False,
    ) -> RunSpec:
        from ._project_environment import ProjectEnvironment
        from .runtime import RunSpec

        try:
            mode = authorize_launch(
                trust_mode,
                confirm_user if trust_mode == TrustMode.USER else trusted,
                allow_restricted=True,
            )
        except RunError as error:
            raise ProjectError(error.code, str(error)) from None
        launch = dict(self.manifest.profiles).get(profile)
        if launch is None:
            raise invalid("Unknown launch profile")
        if mode is TrustMode.RESTRICTED:
            if (
                launch.variables
                or launch.secret_refs
                or launch.working_directory != "."
                or self.manifest.dependencies
                or (self.root / LOCK).exists()
            ):
                raise ProjectError(
                    ErrorCode.UNSUPPORTED,
                    "Restricted profiles use the isolated entry and provisioned runtime",
                )
            return RunSpec(
                self.manifest.project_id,
                self.path(launch.entry),
                launch.args,
                capture_output=capture_output,
                trust_mode=mode,
            )
        if mode is TrustMode.USER and launch.secret_refs:
            raise ProjectError(
                ErrorCode.ACCESS_DENIED, "Environment secret references require trusted execution"
            )
        if capture_output and launch.secret_refs:
            raise ProjectError(
                ErrorCode.ACCESS_DENIED,
                "Profiles with secret references cannot capture script output",
            )
        entry = self.path(launch.entry)
        directory = self.path(launch.working_directory)
        if not entry.is_file() or not directory.is_dir():
            raise ProjectError(
                ErrorCode.TARGET_UNAVAILABLE, "Project entry or working directory is unavailable"
            )
        interpreter = None
        if launch.environment == "project":
            environment = ProjectEnvironment(self)
            interpreter = environment.check()
        elif self.manifest.dependencies or (self.root / LOCK).exists():
            raise invalid("Project dependencies require the project environment")
        variables = launch.process_environment()
        if interpreter is not None:
            variables["VIRTUAL_ENV"] = str(self.root / ".venv")
            variables["PATH"] = os.pathsep.join(
                filter(None, (str(interpreter.parent), variables.get("PATH")))
            )
        return RunSpec(
            self.manifest.project_id,
            entry,
            launch.args,
            trusted,
            capture_output,
            interpreter=interpreter,
            working_directory=directory,
            environment=tuple(variables.items()),
            trust_mode=mode,
            confirm_user=confirm_user,
        )

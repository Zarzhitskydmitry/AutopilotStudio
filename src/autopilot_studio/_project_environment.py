"""Reproduce a project venv from exact, hashed local wheels."""

import filecmp
import hashlib
import importlib.metadata
import os
import re
import subprocess
import sys
import sysconfig
import venv
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from ._project_files import LOCK, ProjectError, contained, invalid, is_link, read_json, write_json
from .contracts import ErrorCode
from .projects import LaunchProfile, Project, _object, _text, package_name, package_version


class ProjectEnvironment:
    def __init__(self, project: Project) -> None:
        self.project = project

    @property
    def executable(self) -> Path:
        relative = ".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python"
        return contained(self.project.root, relative, user=False)

    def create(self) -> Path:
        directory = contained(self.project.root, ".venv", user=False)
        with self._mutation():
            if not directory.exists():
                self._run(
                    Path(sys.executable), "-m", "venv", "--copies", str(directory), timeout=120
                )
            return self._validate()

    def _marker(self) -> Path:
        return contained(self.project.root, ".autopilot/environment.busy", user=False)

    @contextmanager
    def _mutation(self) -> Iterator[None]:
        marker = self._marker()
        marker.parent.mkdir(parents=True, exist_ok=True)
        try:
            marker.touch(exist_ok=False)
        except FileExistsError:
            raise ProjectError(
                ErrorCode.TARGET_UNAVAILABLE, "Project environment update is in progress"
            ) from None
        try:
            yield
        finally:
            marker.unlink()

    def _validate(self) -> Path:
        cfg = contained(self.project.root, ".venv/pyvenv.cfg", user=False)
        try:
            data = cfg.read_text(encoding="utf-8").splitlines()
        except OSError, UnicodeError:
            raise ProjectError(
                ErrorCode.TARGET_UNAVAILABLE, "Project environment is missing or incomplete"
            ) from None
        configuration = {
            key.strip().lower(): value.strip()
            for key, _, value in (line.partition("=") for line in data)
        }
        if (
            configuration.get("include-system-site-packages") != "false"
            or not self.executable.is_file()
        ):
            raise invalid("Expected an isolated project Python environment")
        if configuration.get("version", "").split(".")[:2] != [
            str(sys.version_info.major),
            str(sys.version_info.minor),
        ]:
            raise invalid("Project environment uses a different Python minor version")
        base = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
        if Path(configuration.get("home", "")).resolve() != base.parent:
            raise invalid("Project environment uses a different Python installation")
        launcher = base
        if os.name == "nt":
            threaded = "t" if sysconfig.get_config_var("Py_GIL_DISABLED") else ""
            debug = "_d" if sysconfig.get_config_var("Py_DEBUG") else ""
            launcher = (
                Path(venv.__file__).parent / "scripts" / "nt" / f"venvlauncher{threaded}{debug}.exe"
            )
        if not filecmp.cmp(self.executable, launcher, shallow=False):
            raise ProjectError(
                ErrorCode.ACCESS_DENIED,
                "Project Python launcher does not match the installed Python",
            )
        return self.executable

    def lock(self, wheels: tuple[Path, ...]) -> None:
        with self._mutation():
            self._lock(wheels)

    def _lock(self, wheels: tuple[Path, ...]) -> None:
        packages = {}
        for wheel in wheels:
            if is_link(wheel) or not wheel.is_file() or wheel.suffix.lower() != ".whl":
                raise invalid("Expected a regular local wheel file")
            fields = wheel.stem.split("-")
            if len(fields) not in (5, 6):
                raise invalid("Invalid wheel filename")
            name, version = package_name(fields[0]), package_version(fields[1])
            if name in packages:
                raise invalid("Choose one wheel per package")
            with wheel.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            packages[name] = (version, digest)
        self._match_manifest(packages)
        write_json(
            self.project.root,
            self.project.root / LOCK,
            {
                "schema": 1,
                "wheels": [
                    {"name": name, "version": version, "sha256": digest}
                    for name, (version, digest) in sorted(packages.items())
                ],
            },
        )

    def _match_manifest(self, packages: dict[str, tuple[str, str]]) -> None:
        if any(
            name not in packages or packages[name][0] != version
            for name, version in self.project.manifest.requirements().items()
        ):
            raise invalid("The dependency lock does not match the project manifest")

    def _packages(self) -> dict[str, tuple[str, str]]:
        path = contained(self.project.root, LOCK, user=False)
        try:
            data = _object(read_json(path), {"schema", "wheels"})
        except FileNotFoundError:
            if self.project.manifest.dependencies:
                raise ProjectError(
                    ErrorCode.TARGET_UNAVAILABLE, "Project dependency lock is missing"
                ) from None
            return {}
        if (
            type(data["schema"]) is not int
            or data["schema"] != 1
            or not isinstance(data["wheels"], list)
        ):
            raise invalid("Unsupported dependency lock")
        packages = {}
        for raw in data["wheels"]:
            row = _object(raw, {"name", "version", "sha256"})
            name, version = package_name(_text(row["name"])), package_version(_text(row["version"]))
            digest = _text(row["sha256"])
            if name in packages or re.fullmatch(r"[a-f0-9]{64}", digest) is None:
                raise invalid("Invalid locked package or hash")
            packages[name] = version, digest
        self._match_manifest(packages)
        return packages

    def check(self) -> Path:
        if self._marker().exists():
            raise ProjectError(
                ErrorCode.TARGET_UNAVAILABLE, "Project environment update is in progress"
            )
        return self._check()

    def _receipt(self) -> Path:
        return contained(self.project.root, ".autopilot/installed.json", user=False)

    def _check(self, *, recording: bool = False) -> Path:
        executable = self._validate()
        packages = self._packages()
        if packages:
            directory = str(self.project.root / ".venv")
            lib = Path(
                sysconfig.get_path(
                    "purelib", scheme="venv", vars={"base": directory, "platbase": directory}
                )
            )
            local = contained(
                self.project.root, lib.relative_to(self.project.root).as_posix(), user=False
            )
            installed = {
                package_name(name): distribution.version
                for distribution in importlib.metadata.distributions(path=[str(local)])
                if (name := distribution.metadata.get("Name")) is not None
            }
            mismatch = [
                name for name, (version, _) in packages.items() if installed.get(name) != version
            ]
            if mismatch:
                raise ProjectError(
                    ErrorCode.TARGET_UNAVAILABLE,
                    "Missing or incompatible locked dependencies: " + ", ".join(sorted(mismatch)),
                )
            expected = [
                [name, version, digest] for name, (version, digest) in sorted(packages.items())
            ]
            receipt = self._receipt()
            if recording:
                write_json(self.project.root, receipt, expected)
            else:
                try:
                    verified = read_json(receipt)
                except FileNotFoundError:
                    verified = None
                if verified != expected:
                    raise ProjectError(
                        ErrorCode.TARGET_UNAVAILABLE,
                        "Install and verify the current dependency lock first",
                    )
        return executable

    def install(self, wheelhouse: Path, *, confirm: bool = False) -> Path:
        if confirm is not True:
            raise ProjectError(
                ErrorCode.ACCESS_DENIED, "Explicit dependency installation approval is required"
            )
        with self._mutation():
            return self._install(wheelhouse)

    def _install(self, wheelhouse: Path) -> Path:
        executable = self._validate()
        packages = self._packages()
        directory = wheelhouse.resolve(strict=True)
        if not directory.is_dir() or str(directory).startswith("\\\\"):
            raise invalid("Expected a local wheel directory")
        if not packages:
            return executable
        self._receipt().unlink(missing_ok=True)
        with TemporaryDirectory() as temporary:
            requirements = Path(temporary) / "requirements.txt"
            requirements.write_text(
                "".join(
                    f"{name}=={version} --hash=sha256:{digest}\n"
                    for name, (version, digest) in sorted(packages.items())
                ),
                encoding="ascii",
            )
            self._run(
                executable,
                "-m",
                "pip",
                "--disable-pip-version-check",
                "--no-input",
                "install",
                "--no-index",
                "--no-deps",
                "--only-binary=:all:",
                "--require-hashes",
                "--force-reinstall",
                "--find-links",
                str(directory),
                "-r",
                str(requirements),
                timeout=180,
            )
        self._run(executable, "-m", "pip", "--disable-pip-version-check", "check")
        return self._check(recording=True)

    @staticmethod
    def _run(executable: Path, *args: str, timeout: int = 15) -> str:
        env = LaunchProfile().process_environment()
        env["PIP_CONFIG_FILE"] = os.devnull
        try:
            result = subprocess.run(
                [str(executable), "-I", "-B", *args],
                env=env,
                capture_output=True,
                timeout=timeout,
                check=True,
            )
        except OSError, subprocess.SubprocessError:
            raise ProjectError(
                ErrorCode.TARGET_UNAVAILABLE,
                "Project Python or dependency operation failed. Check the environment and local wheels.",
            ) from None
        return result.stdout.decode("utf-8", "replace")

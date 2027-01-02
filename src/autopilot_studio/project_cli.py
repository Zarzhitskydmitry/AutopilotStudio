"""Project commands for the headless AutoPilot Studio CLI."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from threading import Thread
from uuid import UUID

from ._project_archive import export_archive, import_archive
from ._project_environment import ProjectEnvironment
from ._project_files import invalid
from ._project_git import ProjectGit
from .contracts import RunError
from .dispatcher import RuntimeClient, add_permission_arguments, permission_arguments
from .projects import LaunchProfile, Project


def open_ide(
    project: Project,
    executable: Path,
    profile: str = "default",
    *,
    arguments: tuple[str, ...] = (),
    confirm: bool = False,
) -> int:
    if confirm is not True:
        raise invalid("Explicit approval is required to open a project in an external IDE")
    if not executable.is_absolute():
        raise invalid("Choose the absolute path to the installed IDE executable")
    executable = executable.resolve(strict=True)
    if (
        executable.is_relative_to(project.root)
        or not executable.is_file()
        or (os.name == "nt" and executable.suffix.lower() != ".exe")
    ):
        raise invalid("Choose an installed IDE executable outside the project")
    launch = dict(project.manifest.profiles).get(profile)
    if launch is None:
        raise invalid("Unknown launch profile")
    entry = project.path(launch.entry)
    if not entry.is_file():
        raise invalid("The selected launch profile entry is unavailable")
    process = subprocess.Popen(
        [str(executable), *arguments, str(project.root), str(entry)],
        cwd=project.root,
        env=LaunchProfile().process_environment(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    Thread(target=process.wait, name="project-ide-reaper", daemon=True).start()
    return process.pid


def _git_parser(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="git_action", required=True)
    for action in ("init", "status", "diff", "history"):
        commands.add_parser(action)
    commit = commands.add_parser("commit")
    commit.add_argument("--message", required=True)
    commit.add_argument("--author", required=True)
    commit.add_argument("--email", required=True)
    commit.add_argument("files", nargs="+")
    for action in ("preview", "sync"):
        command = commands.add_parser(action)
        command.add_argument("direction", choices=("push", "pull"))
        command.add_argument("target")
        command.add_argument("branch")
        if action == "sync":
            command.add_argument("--confirm", required=True)


def _git_command(project: Project, args: argparse.Namespace) -> object:
    repo = ProjectGit(project)
    match args.git_action:
        case "init":
            repo.init()
            return {"initialized": True}
        case "status":
            return repo.status()
        case "diff":
            return repo.diff()
        case "history":
            return repo.history()
        case "commit":
            return {"commit": repo.commit(args.message, tuple(args.files), args.author, args.email)}
        case "preview":
            return repo.preview(args.direction, args.target, args.branch)
        case _:
            repo.sync(args.direction, args.target, args.branch, args.confirm)
            return {"synced": True}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="autopilot project")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in (
        "new",
        "open",
        "files",
        "env",
        "lock",
        "install",
        "run",
        "recover",
        "export",
        "import",
        "git",
        "ide",
    ):
        command = commands.add_parser(name)
        command.add_argument("root", type=Path)
        match name:
            case "new":
                command.add_argument("--template", choices=("python", "blank"), default="python")
                command.add_argument("--name")
            case "run":
                command.add_argument("--profile", default="default")
                add_permission_arguments(command)
                command.add_argument("--capture-output", action="store_true")
                command.add_argument("--run-timeout", type=float)
                command.add_argument("--cpu-percent", type=int)
                command.add_argument("--ram-mib", type=int)
                command.add_argument("--namespace", default="runtime", help=argparse.SUPPRESS)
            case "lock":
                command.add_argument("wheel", type=Path, nargs="*")
            case "install":
                command.add_argument("wheelhouse", type=Path)
                command.add_argument("--confirm", action="store_true", required=True)
            case "recover":
                command.add_argument("file")
            case "export" | "import":
                command.add_argument("archive", type=Path)
            case "git":
                _git_parser(command)
            case "ide":
                command.add_argument("--executable", type=Path, required=True)
                command.add_argument("--profile", default="default")
                command.add_argument("--ide-arg", action="append", default=[])
                command.add_argument("--confirm", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "new":
            project = Project.create(args.root, template=args.template, name=args.name)
            data: object = project.manifest.wire()
        elif args.command == "import":
            data = import_archive(args.archive, args.root).manifest.wire()
        elif args.command == "run":
            permissions = permission_arguments(args)
            if args.run_timeout is not None:
                permissions["run_timeout"] = args.run_timeout
            permissions.update(
                {
                    name: getattr(args, name)
                    for name in ("cpu_percent", "ram_mib")
                    if getattr(args, name) is not None
                }
            )
            with RuntimeClient(namespace=args.namespace) as client:
                operation = client.call(
                    "start_project",
                    {
                        "root": str(args.root.resolve()),
                        "profile": args.profile,
                        **permissions,
                        "capture_output": args.capture_output,
                    },
                )
            if not isinstance(operation, UUID):
                raise ValueError("Dispatcher did not accept the project launch")
            data = {"operation_id": str(operation)}
        else:
            project = Project.open(args.root)
            environment = ProjectEnvironment(project)
            match args.command:
                case "open":
                    data = project.manifest.wire()
                case "files":
                    data = project.files()
                case "env":
                    data = {"interpreter": str(environment.create())}
                case "lock":
                    environment.lock(tuple(args.wheel))
                    data = {"locked": True}
                case "install":
                    data = {
                        "interpreter": str(
                            environment.install(args.wheelhouse, confirm=args.confirm)
                        )
                    }
                case "export":
                    data = {"archive": str(export_archive(project, args.archive))}
                case "git":
                    data = _git_command(project, args)
                case "ide":
                    data = {
                        "pid": open_ide(
                            project,
                            args.executable,
                            args.profile,
                            arguments=tuple(args.ide_arg),
                            confirm=args.confirm,
                        )
                    }
                case _:
                    data = {"revision": project.recover(args.file).revision}
        print(json.dumps(data))
        return 0
    except RunError as error:
        print(json.dumps({"error": error.code.value, "message": str(error)}), file=sys.stderr)
    except ValueError, OSError:
        print(
            json.dumps(
                {"error": "invalid_project", "message": "Project data or files are unavailable"}
            ),
            file=sys.stderr,
        )
    return 1

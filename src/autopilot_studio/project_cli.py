"""Project commands for the headless AutoPilot Studio CLI."""

import argparse
import json
import sys
from pathlib import Path
from uuid import UUID

from ._project_environment import ProjectEnvironment
from .contracts import RunError
from .dispatcher import RuntimeClient
from .projects import Project


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="autopilot project")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("new", "open", "files", "env", "lock", "install", "run", "recover"):
        command = commands.add_parser(name)
        command.add_argument("root", type=Path)
        match name:
            case "new":
                command.add_argument("--template", choices=("python", "blank"), default="python")
                command.add_argument("--name")
            case "run":
                command.add_argument("--profile", default="default")
                command.add_argument("--trust", action="store_true", required=True)
                command.add_argument("--capture-output", action="store_true")
                command.add_argument("--namespace", default="runtime", help=argparse.SUPPRESS)
            case "lock":
                command.add_argument("wheel", type=Path, nargs="*")
            case "install":
                command.add_argument("wheelhouse", type=Path)
                command.add_argument("--confirm", action="store_true", required=True)
            case "recover":
                command.add_argument("file")
    args = parser.parse_args(argv)
    try:
        if args.command == "new":
            project = Project.create(args.root, template=args.template, name=args.name)
            data: object = project.manifest.wire()
        elif args.command == "run":
            with RuntimeClient(namespace=args.namespace) as client:
                operation = client.call(
                    "start_project",
                    {
                        "root": str(args.root.resolve()),
                        "profile": args.profile,
                        "trusted": args.trust,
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

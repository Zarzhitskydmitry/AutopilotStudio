"""Windows dispatcher process, framed IPC client and small command-line entry point."""

import argparse
import json
import subprocess
import sys
from pathlib import Path
from threading import Event, Lock, RLock, Thread, current_thread
from time import monotonic, sleep
from types import TracebackType
from typing import Self
from uuid import UUID, uuid4

from . import ipc
from ._project_state import parse_grants
from .contracts import ErrorCode, InstanceId, InstanceState, OperationError, OperationId, ProjectId
from .runtime import RunError, RunManager, RunSpec, _timeout, status_fields

if sys.platform == "win32":
    from . import _run_pipe

_ROOT = str(Path(__file__).resolve().parents[1])
_BOOTSTRAP = "import sys; sys.path.insert(0,sys.argv.pop(1)); from autopilot_studio.dispatcher import main; sys.exit(main())"
_LONG = {"start", "pause", "resume", "stop", "restart"}
_FINISHED = (InstanceState.STOPPED, InstanceState.FAILED)


def _launch(namespace: str, *, idle: float = 30) -> None:
    process = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            _BOOTSTRAP,
            _ROOT,
            "--namespace",
            namespace,
            "_serve",
            "--idle",
            str(idle),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    Thread(target=process.wait, name="dispatcher-reaper", daemon=True).start()


class RuntimeClient:
    """Connect to the per-logon dispatcher and never retry a sent command."""

    def __init__(
        self,
        *,
        namespace: str = "runtime",
        timeout: float = 5,
        autostart: bool = True,
    ) -> None:
        _windows()
        _timeout(timeout)
        self._lock = RLock()
        endpoint = _run_pipe.address(namespace)
        deadline = monotonic() + timeout
        launched = False
        while True:
            try:
                self._link = _run_pipe.connect(endpoint)
                break
            except OSError as error:
                if getattr(error, "winerror", None) not in (2, 231):
                    raise
                if getattr(error, "winerror", None) == 2 and not launched and autostart:
                    _launch(namespace)
                    launched = True
                elif not autostart and getattr(error, "winerror", None) == 2:
                    raise
                if monotonic() >= deadline:
                    raise TimeoutError("Local dispatcher did not become ready") from error
                sleep(0.025)
        try:
            self._link.deadline = deadline
            ipc.write(self._link, ipc.Hello(ipc.VERSION))
            answer = ipc.read(self._link)
            if not isinstance(answer, ipc.HelloResult):
                raise ipc.ProtocolError("Dispatcher did not negotiate the IPC version")
            if answer.error is not None:
                raise RunError(answer.error.code, answer.error.message)
            if answer.version != ipc.VERSION:
                raise RunError(ErrorCode.VERSION_MISMATCH, "Unsupported dispatcher IPC version")
        except BaseException:
            self._link.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._link.close()

    def call(
        self,
        name: str,
        arguments: ipc.JsonObject | None = None,
        *,
        timeout: float = 5,
    ) -> ipc.JsonObject | OperationId:
        _timeout(timeout)
        with self._lock:
            return self._call(name, arguments, timeout)

    def _call(
        self, name: str, arguments: ipc.JsonObject | None, timeout: float
    ) -> ipc.JsonObject | OperationId:
        request = ipc.Request(uuid4(), name, {} if arguments is None else arguments)
        self._link.deadline = monotonic() + timeout
        try:
            ipc.write(self._link, request)
            reply = ipc.read(self._link)
            if (
                not isinstance(reply, (ipc.Success, ipc.Accepted, ipc.Failure))
                or reply.request_id != request.request_id
            ):
                raise ipc.ProtocolError("Reply did not match the request")
        except (OSError, ipc.ProtocolError) as error:
            self.close()
            raise RunError(
                ErrorCode.TARGET_UNAVAILABLE, "Connection lost; command outcome is unknown"
            ) from error
        if isinstance(reply, ipc.Failure):
            raise RunError(reply.error.code, reply.error.message)
        return reply.operation_id if isinstance(reply, ipc.Accepted) else reply.result


def serve(namespace: str = "runtime", *, idle: float = 30, shutdown: Event | None = None) -> None:
    _windows()
    _timeout(idle)
    closed = Event() if shutdown is None else shutdown
    listener = _run_pipe.Listener(_run_pipe.address(namespace), closed)
    lock = Lock()
    clients: set[Thread] = set()

    # Keep one unclaimed listening instance open while active clients use their instances.
    def run_client(manager: RunManager, connection: _run_pipe.PipeLink) -> None:
        try:
            _session(manager, connection)
        finally:
            connection.close()
            with lock:
                clients.discard(current_thread())

    with RunManager() as manager:
        vacant_since = monotonic()
        try:
            while not closed.is_set():
                with lock:
                    connection = listener.accept() if len(clients) < 32 else None
                    if connection is not None:
                        thread = Thread(target=run_client, args=(manager, connection), daemon=True)
                        clients.add(thread)
                        thread.start()
                    connected = bool(clients)
                if connected or any(
                    item.state not in _FINISHED for item in manager.snapshot().instances
                ):
                    vacant_since = monotonic()
                elif monotonic() - vacant_since >= idle:
                    break
                closed.wait(0.02)
        finally:
            closed.set()
            listener.close()
            with lock:
                remaining = tuple(clients)
            for thread in remaining:
                thread.join(1)


def _session(manager: RunManager, link: _run_pipe.PipeLink) -> None:
    gate = ipc.ServerSession()
    pending: set[OperationId] = set()
    try:
        while (message := ipc.read(link)) is not None:
            accepted = gate.receive(message)
            if isinstance(accepted, ipc.HelloResult):
                _reply(link, accepted)
                if accepted.error is not None:
                    return
                continue
            reply: ipc.Success | ipc.Accepted | ipc.Failure
            try:
                if accepted.name in _LONG:
                    pending = {key for key in pending if _is_pending(manager, key)}
                    if len(pending) >= 32:
                        raise RunError(ErrorCode.QUEUE_FULL, "Client operation limit reached")
                reply = _dispatch(manager, accepted)
                if isinstance(reply, ipc.Accepted):
                    pending.add(reply.operation_id)
            except RunError as error:
                reply = ipc.Failure(accepted.request_id, OperationError(error.code, str(error)))
            except TypeError, ValueError, KeyError:
                reply = ipc.Failure(
                    accepted.request_id,
                    OperationError(ErrorCode.INVALID_REQUEST, "Invalid command fields"),
                )
            _reply(link, reply)
    except OSError, ipc.ProtocolError:
        return


def _reply(link: _run_pipe.PipeLink, reply: ipc.Message) -> None:
    link.deadline = monotonic() + 5
    try:
        ipc.write(link, reply)
    finally:
        link.deadline = None


def _is_pending(manager: RunManager, key: OperationId) -> bool:
    try:
        return not manager.operation(key).done
    except RunError:
        return False


def _dispatch(manager: RunManager, request: ipc.Request) -> ipc.Success | ipc.Accepted:
    name, data, request_id = request.name, request.arguments, request.request_id
    match name:
        case "start":
            _fields(data, {"script", "project_id"}, {"args", "trusted", "capture_output", "grants"})
            argv = data.get("args", [])
            if not isinstance(argv, list):
                raise ValueError("Script arguments must be a list")
            operation = manager.start(
                RunSpec(
                    ProjectId(UUID(_text(data["project_id"]))),
                    Path(_text(data["script"])),
                    tuple(_text(value, empty=True) for value in argv),
                    _flag(data.get("trusted", False)),
                    _flag(data.get("capture_output", False)),
                    parse_grants(data.get("grants", {})),
                )
            )
            return ipc.Accepted(request_id, operation)
        case "pause" | "resume" | "stop" | "restart" | "info" | "journal":
            _fields(data, {"instance_id"}, {"force"} if name == "stop" else set())
            instance = InstanceId(UUID(_text(data["instance_id"])))
            if name == "pause":
                return ipc.Accepted(request_id, manager.pause(instance))
            if name == "resume":
                return ipc.Accepted(request_id, manager.resume(instance))
            if name == "stop":
                return ipc.Accepted(
                    request_id, manager.stop(instance, force=_flag(data.get("force", False)))
                )
            if name == "restart":
                return ipc.Accepted(request_id, manager.restart(instance))
            if name == "journal":
                entries: list[ipc.JsonValue] = [
                    {"at": entry.at.isoformat(), "kind": entry.kind, "text": entry.text}
                    for entry in manager.journal(instance)
                ]
                return ipc.Success(request_id, {"entries": entries})
            run = manager.info(instance)
            return ipc.Success(
                request_id,
                {
                    **status_fields(run.status),
                    "pid": run.pid,
                    "elapsed": run.elapsed,
                    "exit_code": run.exit_code,
                    "forced": run.forced,
                    "cleanup_confirmed": run.cleanup_confirmed,
                    "error": (
                        {"code": run.error.code.value, "message": run.error.message}
                        if run.error is not None
                        else None
                    ),
                },
            )
        case "snapshot":
            _fields(data, set())
            snapshot = manager.snapshot()
            instances: list[ipc.JsonValue] = [status_fields(item) for item in snapshot.instances]
            return ipc.Success(
                request_id,
                {
                    "dispatcher_id": str(snapshot.dispatcher_id),
                    "sequence": snapshot.sequence,
                    "instances": instances,
                },
            )
        case "events":
            _fields(data, {"dispatcher_id", "after"})
            after = data["after"]
            if not isinstance(after, int) or isinstance(after, bool) or after < 0:
                raise ValueError("Invalid event cursor")
            messages: list[ipc.JsonValue] = [
                {
                    "dispatcher_id": str(item.dispatcher_id),
                    "sequence": item.sequence,
                    "name": item.name,
                    "data": item.data,
                    "operation_id": str(item.operation_id) if item.operation_id else None,
                }
                for item in manager.events(UUID(_text(data["dispatcher_id"])), after)
            ]
            return ipc.Success(request_id, {"events": messages})
        case "get_operation" | "cancel_operation":
            _fields(data, {"operation_id"})
            operation = OperationId(UUID(_text(data["operation_id"])))
            if name == "cancel_operation":
                manager.cancel_operation(operation)
                return ipc.Success(request_id, {})
            result = manager.operation(operation)
            error: ipc.JsonObject | None = (
                {"code": result.error.code.value, "message": result.error.message}
                if result.error
                else None
            )
            return ipc.Success(
                request_id,
                {
                    "operation_id": str(operation),
                    "instance_id": str(result.instance_id),
                    "done": result.done,
                    "error": error,
                },
            )
    raise RunError(ErrorCode.UNSUPPORTED, "Unknown dispatcher command")


def _fields(
    data: ipc.JsonObject, required: set[str], optional: set[str] | frozenset[str] = frozenset()
) -> None:
    if not required <= data.keys() <= required | optional:
        raise ValueError("Invalid command fields")


def _text(value: ipc.JsonValue, *, empty: bool = False) -> str:
    if not isinstance(value, str) or (not value and not empty) or "\0" in value:
        raise ValueError("Invalid string")
    return value


def _flag(value: ipc.JsonValue) -> bool:
    if not isinstance(value, bool):
        raise ValueError("Expected boolean")
    return value


def _windows() -> None:
    if sys.platform != "win32":
        raise RunError(ErrorCode.UNSUPPORTED, "The dispatcher requires Windows")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AutoPilot Studio local script dispatcher")
    parser.add_argument("--namespace", default="runtime", help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)
    server = commands.add_parser("_serve", help=argparse.SUPPRESS)
    server.add_argument("--idle", type=float, default=30)
    start = commands.add_parser("start")
    start.add_argument("script", type=Path)
    start.add_argument("--project", type=UUID, required=True)
    start.add_argument(
        "--trust",
        action="store_true",
        required=True,
        help="execute user code with current Windows rights",
    )
    start.add_argument(
        "--capture-output", action="store_true", help="keep script output in its in-memory journal"
    )
    start.add_argument("--arg", action="append", default=[])
    start.add_argument("--grant", action="append", default=[], metavar="NAMESPACE=RIGHT,RIGHT")
    commands.add_parser("snapshot")
    for name in ("pause", "resume", "stop", "restart", "info", "journal"):
        command = commands.add_parser(name)
        command.add_argument("instance_id", type=UUID)
        if name == "stop":
            command.add_argument("--force", action="store_true")
    for name in ("get_operation", "cancel_operation"):
        commands.add_parser(name).add_argument("operation_id", type=UUID)
    events = commands.add_parser("events")
    events.add_argument("dispatcher_id", type=UUID)
    events.add_argument("after", type=int)
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "_serve":
            serve(arguments.namespace, idle=arguments.idle)
            return 0
        data: ipc.JsonObject = {}
        if arguments.command == "start":
            grants: ipc.JsonObject = {}
            for grant in arguments.grant:
                namespace, separator, rights = grant.partition("=")
                if not separator or namespace in grants:
                    raise ValueError(
                        "Expected one grant per namespace in NAMESPACE=RIGHT,RIGHT form"
                    )
                grants[namespace] = rights.split(",")
            data = {
                "script": str(arguments.script.resolve()),
                "project_id": str(arguments.project),
                "trusted": arguments.trust,
                "capture_output": arguments.capture_output,
                "args": arguments.arg,
            }
            if grants:
                parse_grants(grants)
                data["grants"] = grants
        elif arguments.command in ("get_operation", "cancel_operation"):
            data["operation_id"] = str(arguments.operation_id)
        elif arguments.command == "events":
            data = {"dispatcher_id": str(arguments.dispatcher_id), "after": arguments.after}
        elif arguments.command != "snapshot":
            data["instance_id"] = str(arguments.instance_id)
            if arguments.command == "stop":
                data["force"] = arguments.force
        with RuntimeClient(namespace=arguments.namespace) as client:
            result = client.call(arguments.command, data)
        print(json.dumps({"operation_id": str(result)} if isinstance(result, UUID) else result))
        return 0
    except (OSError, ValueError, RunError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

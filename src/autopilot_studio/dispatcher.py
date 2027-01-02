"""Windows dispatcher process, framed IPC client and small command-line entry point."""

import argparse
import json
import os
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from threading import Event, Lock, RLock, Thread, current_thread
from time import monotonic, sleep
from types import TracebackType
from typing import TYPE_CHECKING, Self
from uuid import UUID, uuid4

from . import ipc
from ._desktop_broker import DesktopGrant, parse_capture_area
from ._diagnostics import diagnostic_options
from ._permissions import TrustMode, authorize_launch, grant_lifetime
from ._project_state import parse_grants
from .contracts import ErrorCode, InstanceId, InstanceState, OperationError, OperationId, ProjectId
from .performance import LIMITS, PROFILES, ResourceLimits, adaptive_profile, resource_limits
from .runtime import RunError, RunManager, RunSpec, _timeout, status_fields
from .windows import WindowError

if sys.platform == "win32":
    from . import _run_pipe

if TYPE_CHECKING:
    from ._desktop_watchdog import DesktopWatchdog
    from ._hotkey_win32 import EmergencyHotkey

_ROOT = str(Path(__file__).resolve().parents[1])
_BOOTSTRAP = "import sys; sys.path.insert(0,sys.argv.pop(1)); from autopilot_studio.dispatcher import main; sys.exit(main())"
_LONG = {"start", "start_project", "pause", "resume", "stop", "restart"}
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
        emergency: bool = False,
    ) -> None:
        _windows()
        _timeout(timeout)
        self._lock = RLock()
        endpoint = _run_pipe.address(namespace)
        if emergency:
            endpoint = endpoint[0] + ".emergency", endpoint[1]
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


def serve(
    namespace: str = "runtime",
    *,
    idle: float = 30,
    shutdown: Event | None = None,
    independent: bool = False,
) -> None:
    _windows()
    _timeout(idle)
    closed = Event() if shutdown is None else shutdown
    with ExitStack() as stack:
        endpoint, sid = _run_pipe.address(namespace)
        listener = _run_pipe.Listener((endpoint, sid), closed)
        stack.callback(listener.close)
        emergency = _run_pipe.Listener((endpoint + ".emergency", sid), closed)
        stack.callback(emergency.close)
        state = _safety_path(namespace, sid) if independent else None
        watchdog = None
        if state is not None:
            from ._desktop_watchdog import DesktopWatchdog

            watchdog = DesktopWatchdog(state, namespace)
        clean = False
        try:
            with RunManager(desktop_adapter=watchdog, safety_path=state) as manager:
                configured = os.getenv(
                    "AUTOPILOT_EMERGENCY_HOTKEY",
                    "ctrl+alt+pause" if namespace == "runtime" else "off",
                )
                hotkey = _hotkey(configured, manager)
                try:
                    _serve_connections(manager, listener, emergency, closed, idle, watchdog)
                finally:
                    if hotkey is not None:
                        hotkey.close()
            clean = True
        finally:
            if watchdog is not None:
                watchdog.close(clean=clean)


def _safety_path(namespace: str, sid: str) -> Path:
    root = os.getenv("AUTOPILOT_STUDIO_STATE_DIR") or str(
        Path(os.environ["LOCALAPPDATA"]) / "AutoPilotStudio"
    )
    return Path(root) / "safety" / f"{sid}.{namespace}.state"


def _hotkey(configured: str, manager: RunManager) -> EmergencyHotkey | None:
    if configured.casefold() == "off":
        return None
    from ._hotkey_win32 import EmergencyHotkey, HotkeyModifiers

    *keys, key = configured.casefold().split("+")
    modifiers = {
        "ctrl": HotkeyModifiers.CTRL,
        "alt": HotkeyModifiers.ALT,
        "shift": HotkeyModifiers.SHIFT,
    }
    available = {"pause": 0x13, **{f"f{index}": 111 + index for index in range(1, 25)}}
    if (
        not keys
        or len(set(keys)) != len(keys)
        or set(keys) - modifiers.keys()
        or key not in available
    ):
        raise ValueError("Invalid emergency hotkey")
    chosen = HotkeyModifiers(0)
    for modifier in keys:
        chosen |= modifiers[modifier]
    return EmergencyHotkey(None, chosen, available[key], on_stop=manager.emergency_stop)


def _serve_connections(
    manager: RunManager,
    listener: _run_pipe.Listener,
    emergency: _run_pipe.Listener,
    closed: Event,
    idle: float,
    watchdog: DesktopWatchdog | None,
) -> None:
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

    def emergency_listener() -> None:
        try:
            while not closed.is_set():
                connection = emergency.accept()
                if connection is None:
                    closed.wait(0.02)
                    continue
                try:
                    _session(manager, connection, emergency_only=True)
                finally:
                    connection.close()
        except OSError:
            if not closed.is_set():
                manager.emergency_stop()
                closed.set()

    priority = Thread(target=emergency_listener, name="emergency-ipc", daemon=True)
    priority.start()
    try:
        vacant_since = monotonic()
        while not closed.is_set():
            if watchdog is not None:
                watchdog.pulse()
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
        priority.join(1)
        with lock:
            remaining = tuple(clients)
        for thread in remaining:
            thread.join(1)


def _session(
    manager: RunManager, link: _run_pipe.PipeLink, *, emergency_only: bool = False
) -> None:
    gate = ipc.ServerSession()
    pending: set[OperationId] = set()
    try:
        while True:
            if emergency_only:
                link.deadline = monotonic() + 1
            message = ipc.read(link)
            if message is None:
                return
            accepted = gate.receive(message)
            if isinstance(accepted, ipc.HelloResult):
                _reply(link, accepted)
                if accepted.error is not None:
                    return
                continue
            reply: ipc.Success | ipc.Accepted | ipc.Failure
            try:
                if emergency_only:
                    if accepted.name != "emergency-stop" or accepted.arguments:
                        raise RunError(ErrorCode.INVALID_REQUEST, "Expected emergency-stop")
                    _reply(link, ipc.Accepted(accepted.request_id, manager.emergency_stop()))
                    return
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
        case "performance":
            _fields(data, set())
            return ipc.Success(request_id, manager.performance())
        case "performance.configure":
            return ipc.Success(
                request_id, manager.set_performance(resource_limits(ResourceLimits(), data))
            )
        case "start_project":
            from .projects import Project

            _fields(
                data,
                {"root", "profile"},
                {
                    "capture_output",
                    "diagnostic",
                    "breakpoints",
                    "trusted",
                    "trust_mode",
                    "confirm_user",
                    "grants",
                    "desktop",
                    "grant_ttl",
                    "run_timeout",
                    "cpu_percent",
                    "ram_mib",
                },
            )
            trust, trusted, user = _launch_trust(data)
            root, profile = Path(_text(data["root"])), _text(data["profile"])
            capture_output = _flag(data.get("capture_output", False))
            mode, lines = diagnostic_options(
                data.get("diagnostic", "run"), data.get("breakpoints", [])
            )
            try:
                project = Project.open(root)
                spec = project.run_spec(
                    profile,
                    trusted=trusted,
                    trust_mode=trust,
                    confirm_user=user,
                    capture_output=capture_output and mode == "run",
                )
            except OSError:
                raise RunError(
                    ErrorCode.TARGET_UNAVAILABLE, "Project files are unavailable"
                ) from None
            return ipc.Accepted(
                request_id,
                manager.start(
                    replace(
                        spec,
                        diagnostic=mode,
                        breakpoints=lines,
                        grants=parse_grants(data.get("grants", {})),
                        desktop=_desktop_grant(data.get("desktop", {})),
                        grant_ttl=_permission_ttl(data.get("grant_ttl")),
                        run_timeout=_run_timeout(data.get("run_timeout")),
                        cpu_percent=_resource_cap(data, "cpu_percent"),
                        ram_mib=_resource_cap(data, "ram_mib"),
                    )
                ),
            )
        case "start":
            _fields(
                data,
                {"script", "project_id"},
                {
                    "args",
                    "trusted",
                    "capture_output",
                    "grants",
                    "desktop",
                    "run_timeout",
                    "cpu_percent",
                    "ram_mib",
                    "diagnostic",
                    "breakpoints",
                    "trust_mode",
                    "confirm_user",
                    "grant_ttl",
                },
            )
            argv = data.get("args", [])
            if not isinstance(argv, list):
                raise ValueError("Script arguments must be a list")
            trust, trusted, user = _launch_trust(data)
            mode, lines = diagnostic_options(
                data.get("diagnostic", "run"), data.get("breakpoints", [])
            )
            operation = manager.start(
                RunSpec(
                    ProjectId(UUID(_text(data["project_id"]))),
                    Path(_text(data["script"])),
                    tuple(_text(value, empty=True) for value in argv),
                    trusted,
                    _flag(data.get("capture_output", False)),
                    parse_grants(data.get("grants", {})),
                    _desktop_grant(data.get("desktop", {})),
                    _run_timeout(data.get("run_timeout")),
                    diagnostic=mode,
                    breakpoints=lines,
                    trust_mode=trust,
                    confirm_user=user,
                    grant_ttl=_permission_ttl(data.get("grant_ttl")),
                    cpu_percent=_resource_cap(data, "cpu_percent"),
                    ram_mib=_resource_cap(data, "ram_mib"),
                )
            )
            return ipc.Accepted(request_id, operation)
        case "allow-launch":
            _fields(data, {"confirm"})
            if not _flag(data["confirm"]):
                raise RunError(ErrorCode.ACCESS_DENIED, "Explicit launch permission is required")
            manager.allow_launch()
            return ipc.Success(request_id, {"allowed": True})
        case "permissions" | "revoke-permissions":
            _fields(data, {"instance_id"})
            instance = InstanceId(UUID(_text(data["instance_id"])))
            if name == "permissions":
                return ipc.Success(request_id, manager.permission_status(instance))
            return ipc.Success(request_id, {"revoked": manager.revoke_permissions(instance)})
        case "pause" | "resume" | "stop" | "restart" | "info" | "journal" | "diagnostics":
            _fields(
                data,
                {"instance_id"},
                {"force"} if name == "stop" else {"step"} if name == "resume" else set(),
            )
            instance = InstanceId(UUID(_text(data["instance_id"])))
            if name == "pause":
                return ipc.Accepted(request_id, manager.pause(instance))
            if name == "resume":
                if "step" in data:
                    return ipc.Accepted(
                        request_id, manager.resume(instance, step=_text(data["step"]))
                    )
                return ipc.Accepted(request_id, manager.resume(instance))
            if name == "diagnostics":
                return ipc.Success(request_id, manager.diagnostics(instance))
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
                    "script": str(run.script) if run.script is not None else None,
                    "diagnostics": run.diagnostic_data,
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


def _desktop_grant(data: ipc.JsonValue) -> DesktopGrant:
    if not isinstance(data, dict):
        raise ValueError("Invalid desktop grant")
    _fields(data, set(), {"titles", "input", "capture", "regions", "exports"})
    titles = data.get("titles", [])
    regions = data.get("regions", {})
    exports = data.get("exports", [])
    if (
        not isinstance(titles, list)
        or not isinstance(regions, dict)
        or not isinstance(exports, list)
    ):
        raise ValueError("Invalid desktop permission resources")
    return DesktopGrant(
        tuple(_text(title) for title in titles),
        _flag(data.get("input", False)),
        _flag(data.get("capture", False)),
        tuple((_text(title), parse_capture_area(area)) for title, area in regions.items()),
        tuple(Path(_text(path)) for path in exports),
    )


def _run_timeout(value: ipc.JsonValue) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Invalid script watchdog timeout")
    _timeout(value)
    return value


def _resource_cap(data: ipc.JsonObject, key: str) -> int:
    value = data.get(key, 0)
    if type(value) is not int:
        raise ValueError(f"Invalid resource limit: {key}")
    return value


def _permission_ttl(value: ipc.JsonValue) -> float | None:
    if value is not None and type(value) not in (int, float):
        raise ValueError("Invalid permission lifetime")
    return grant_lifetime(value if isinstance(value, (int, float)) else None)


def _launch_trust(data: ipc.JsonObject) -> tuple[TrustMode, bool, bool]:
    mode = TrustMode(_text(data["trust_mode"])) if "trust_mode" in data else None
    trusted = _flag(data.get("trusted", False))
    user = _flag(data.get("confirm_user", False))
    if (user and mode is not TrustMode.USER) or (
        trusted and mode in (TrustMode.USER, TrustMode.RESTRICTED)
    ):
        raise ValueError("Conflicting launch authorization")
    return (
        authorize_launch(mode, user if mode is TrustMode.USER else trusted, allow_restricted=True),
        trusted,
        user,
    )


def add_permission_arguments(parser: argparse.ArgumentParser) -> None:
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument(
        "--trust", action="store_true", help="explicitly authorize trusted execution"
    )
    modes.add_argument(
        "--user",
        action="store_true",
        help="apply API grants and acknowledge that direct code uses current Windows rights",
    )
    modes.add_argument("--restricted", action="store_true", help="requires verified OS isolation")
    parser.add_argument("--grant-ttl", type=float, metavar="SECONDS")
    parser.add_argument("--grant", action="append", default=[], metavar="NAMESPACE=RIGHT,RIGHT")
    parser.add_argument("--allow-window", action="append", default=[], metavar="TITLE")
    parser.add_argument("--allow-input", action="store_true")
    parser.add_argument("--allow-capture", action="store_true")
    parser.add_argument("--capture-region", action="append", default=[], metavar="TITLE=X,Y,W,H")
    parser.add_argument("--allow-export", action="append", type=Path, default=[], metavar="PATH")


def permission_arguments(args: argparse.Namespace) -> ipc.JsonObject:
    result: ipc.JsonObject = {"trusted": args.trust}
    if args.user:
        result.update(trust_mode=TrustMode.USER.value, confirm_user=True)
    if args.restricted:
        result["trust_mode"] = TrustMode.RESTRICTED.value
    if args.grant_ttl is not None:
        result["grant_ttl"] = grant_lifetime(args.grant_ttl)
    grants: ipc.JsonObject = {}
    for grant in args.grant:
        namespace, separator, rights = grant.partition("=")
        if not separator or namespace in grants:
            raise ValueError("Expected one grant per namespace in NAMESPACE=RIGHT,RIGHT form")
        grants[namespace] = rights.split(",")
    if grants:
        parse_grants(grants)
        result["grants"] = grants
    if (
        args.allow_window
        or args.allow_input
        or args.allow_capture
        or args.capture_region
        or args.allow_export
    ):
        regions: ipc.JsonObject = {}
        for region in args.capture_region:
            title, separator, coordinates = region.rpartition("=")
            if not separator or title in regions:
                raise ValueError("Expected one capture region per title in TITLE=X,Y,W,H form")
            regions[title] = [int(coordinate) for coordinate in coordinates.split(",")]
        desktop: ipc.JsonObject = {
            "titles": args.allow_window,
            "input": args.allow_input,
            "capture": args.allow_capture,
        }
        if regions:
            desktop["regions"] = regions
        if args.allow_export:
            desktop["exports"] = [str(path.absolute()) for path in args.allow_export]
        _desktop_grant(desktop)
        result["desktop"] = desktop
    return result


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
    add_permission_arguments(start)
    start.add_argument(
        "--capture-output", action="store_true", help="keep script output in its in-memory journal"
    )
    start.add_argument("--arg", action="append", default=[])
    start.add_argument("--run-timeout", type=float)
    start.add_argument("--cpu-percent", type=int)
    start.add_argument("--ram-mib", type=int)
    commands.add_parser("snapshot")
    commands.add_parser("performance")
    configure = commands.add_parser("performance-configure")
    configure.add_argument("--profile", default="balanced", choices=(*PROFILES, "adaptive"))
    for name in LIMITS:
        configure.add_argument(f"--{name.replace('_', '-')}", type=int)
    configure.add_argument("--gpu", action=argparse.BooleanOptionalAction)
    commands.add_parser("emergency-stop")
    commands.add_parser("allow-launch").add_argument(
        "--confirm", action="store_true", required=True
    )
    for name in (
        "pause",
        "resume",
        "stop",
        "restart",
        "info",
        "journal",
        "permissions",
        "revoke-permissions",
    ):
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
            serve(arguments.namespace, idle=arguments.idle, independent=True)
            return 0
        data: ipc.JsonObject = {}
        if arguments.command == "start":
            data = {
                **permission_arguments(arguments),
                "script": str(arguments.script.resolve()),
                "project_id": str(arguments.project),
                "capture_output": arguments.capture_output,
                "args": arguments.arg,
            }
            if arguments.run_timeout is not None:
                data["run_timeout"] = arguments.run_timeout
            data.update(
                {
                    name: getattr(arguments, name)
                    for name in ("cpu_percent", "ram_mib")
                    if getattr(arguments, name) is not None
                }
            )
        elif arguments.command == "allow-launch":
            data["confirm"] = arguments.confirm
        elif arguments.command in ("get_operation", "cancel_operation"):
            data["operation_id"] = str(arguments.operation_id)
        elif arguments.command == "events":
            data = {"dispatcher_id": str(arguments.dispatcher_id), "after": arguments.after}
        elif arguments.command not in (
            "snapshot",
            "emergency-stop",
            "performance",
            "performance-configure",
        ):
            data["instance_id"] = str(arguments.instance_id)
            if arguments.command == "stop":
                data["force"] = arguments.force
        with RuntimeClient(
            namespace=arguments.namespace, emergency=arguments.command == "emergency-stop"
        ) as client:
            if arguments.command == "performance-configure":
                base = PROFILES.get(arguments.profile)
                if base is None:
                    status = client.call("performance")
                    hardware = status.get("hardware") if isinstance(status, dict) else None
                    hardware = hardware if isinstance(hardware, dict) else {}
                    cores, memory, gpus = (
                        hardware.get(key) for key in ("cores", "available", "adapters")
                    )
                    base = adaptive_profile(
                        cores if type(cores) is int else None,
                        memory if type(memory) is int else None,
                        bool(gpus) if isinstance(gpus, list) else None,
                    )
                overrides = {
                    name: getattr(arguments, name)
                    for name in (*LIMITS, "gpu")
                    if getattr(arguments, name) is not None
                }
                data = resource_limits(base, overrides).wire()
            operation = (
                "performance.configure"
                if arguments.command == "performance-configure"
                else arguments.command
            )
            result = client.call(operation, data)
        print(json.dumps({"operation_id": str(result)} if isinstance(result, UUID) else result))
        return 0
    except (OSError, ValueError, RunError, WindowError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

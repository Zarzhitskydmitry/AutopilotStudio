"""Local dispatcher state and supervision of isolated script processes."""

import json
import math
import os
import re
import subprocess
import sys
from collections import OrderedDict, deque
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Full, Queue
from threading import TIMEOUT_MAX, Condition, Event, Thread
from time import monotonic
from types import TracebackType
from typing import TYPE_CHECKING, Self
from uuid import UUID, uuid4

from . import ipc
from ._desktop_broker import DesktopBroker, DesktopGrant, DesktopOwner
from ._diagnostics import STEPS, diagnostic_options, failure_fields, output_secrets, redact_output
from ._permissions import (
    PermissionBroker,
    PermissionLease,
    TrustMode,
    authorize_launch,
    grant_lifetime,
)
from ._project_state import Grants, ProjectState
from ._restricted_runtime import RestrictedRuntime, check_platform
from ._secrets import SecretAddress
from .contracts import (
    ErrorCode,
    InstanceId,
    InstanceSnapshot,
    InstanceState,
    InstanceStatus,
    OperationError,
    OperationId,
    ProjectId,
)
from .contracts import RunError as RunError
from .input import ActiveInputAdapter
from .input_queue import InputTicket
from .performance import MIB, ResourceLimits, resource_limits
from .windows import WindowError

if TYPE_CHECKING:
    from ._appcontainer_win32 import Container, RestrictedProcess
    from ._performance_win32 import HardwareMonitor

_TERMINAL = (InstanceState.STOPPED, InstanceState.FAILED)
_ROOT = str(Path(__file__).resolve().parents[1])
_BOOTSTRAP = "import sys; sys.path.insert(0,sys.argv[1]); from autopilot_studio._script_worker import main; sys.exit(main())"
_CANCELLED = OperationError(ErrorCode.CANCELLED, "Worker command was superseded")


@dataclass(frozen=True, slots=True)
class RunSpec:
    project_id: ProjectId
    script: Path
    args: tuple[str, ...] = ()
    trusted: bool = False
    capture_output: bool = False
    grants: Grants = ()
    desktop: DesktopGrant = DesktopGrant()
    run_timeout: float | None = None
    interpreter: Path | None = None
    working_directory: Path | None = None
    environment: tuple[tuple[str, str], ...] | None = field(default=None, repr=False)
    diagnostic: str = "run"
    breakpoints: tuple[int, ...] = ()
    trust_mode: TrustMode | None = None
    confirm_user: bool = False
    grant_ttl: float | None = None
    credentials: tuple[SecretAddress, ...] = ()
    cpu_percent: int = 0
    ram_mib: int = 0


@dataclass(frozen=True, slots=True)
class OperationStatus:
    operation_id: OperationId
    instance_id: InstanceId
    done: bool = False
    error: OperationError | None = None


@dataclass(frozen=True, slots=True)
class RunInfo:
    status: InstanceStatus
    pid: int | None
    elapsed: float
    exit_code: int | None
    forced: bool
    cleanup_confirmed: bool
    error: OperationError | None = None
    script: Path | None = None
    diagnostic_data: ipc.JsonObject | None = None


@dataclass(frozen=True, slots=True)
class JournalEntry:
    at: datetime
    kind: str
    text: str


@dataclass(slots=True)
class _Run:
    spec: RunSpec
    status: InstanceStatus
    startup: OperationId
    deadline: float
    permissions: PermissionLease
    started: float = field(default_factory=monotonic)
    finished: float | None = None
    process: subprocess.Popen[bytes] | RestrictedProcess | None = None
    worker_entry: Path | None = None
    thread: Thread | None = None
    log: deque[JournalEntry] = field(default_factory=lambda: deque(maxlen=128))
    control: tuple[str, OperationId, float] | None = None
    pause_tag: OperationId | None = None
    stop: OperationId | None = None
    replacement: OperationId | None = None
    failure: OperationError | None = None
    exit_code: int | None = None
    forced: bool = False
    cleanup: bool = False
    desktop: DesktopOwner | None = None
    desktop_request: UUID | None = None
    emergency: bool = False
    debug_request: UUID | None = None
    recovery_pause: tuple[UUID, float] | None = None
    diagnostic_data: ipc.JsonObject = field(default_factory=dict)
    error_diagnostics: ipc.JsonObject = field(default_factory=dict)


def checkpoint() -> None:
    """Cooperate with pause and stop from script code."""
    from ._script_worker import checkpoint as worker_checkpoint

    worker_checkpoint()


class RunManager:
    def __init__(
        self,
        *,
        start_timeout: float = 10,
        control_timeout: float = 5,
        stop_grace: float = 2,
        cleanup_timeout: float = 5,
        max_active: int = 32,
        desktop_adapter: ActiveInputAdapter | None = None,
        safety_path: Path | None = None,
    ) -> None:
        if sys.platform != "win32":
            raise RunError(ErrorCode.UNSUPPORTED, "Managed script processes require Windows")
        for timeout in (start_timeout, control_timeout, stop_grace, cleanup_timeout):
            _timeout(timeout)
        if not 1 <= max_active <= 32:
            raise ValueError("Expected 1–32 active runs")
        self.dispatcher_id = uuid4()
        self._start_timeout = start_timeout
        self._control_timeout = control_timeout
        self._stop_grace = stop_grace
        self._cleanup_timeout = cleanup_timeout
        self._performance_path = (
            safety_path.with_suffix(".performance.json") if safety_path else None
        )
        self._limits = self._load_performance(ResourceLimits(runs=max_active))
        self._max_active = self._limits.runs
        self._monitor: HardwareMonitor | None = None
        self._last_sample: tuple[float, ipc.JsonObject] = (0, {})
        self._condition = Condition()
        self._runs: dict[InstanceId, _Run] = {}
        self._history: deque[InstanceId] = deque()
        self._operations: dict[OperationId, OperationStatus] = {}
        self._completed: OrderedDict[OperationId, float] = OrderedDict()
        self._events: deque[ipc.Event] = deque(maxlen=1024)
        self._project_state = ProjectState()
        self._permissions = PermissionBroker()
        self._restricted_runtime = RestrictedRuntime.configured()
        self._sequence = 0
        self._closed = False
        self._desktop_adapter = desktop_adapter
        self._broker: DesktopBroker | None = None
        self._safety_path = safety_path
        self._blocked, self._blocked_confirmed = self._load_safety()
        self._emergency: OperationId | None = None
        self._emergency_input: InputTicket | None = None
        self._cleanup_failed = False

    def _load_performance(self, default: ResourceLimits) -> ResourceLimits:
        if self._performance_path is None:
            return default
        try:
            with self._performance_path.open("rb") as stream:
                overrides = json.loads(stream.read(4096))
            return resource_limits(default, overrides) if isinstance(overrides, dict) else default
        except OSError, ValueError:
            return default

    def _load_safety(self) -> tuple[bool, bool]:
        if self._safety_path is None:
            return False, False
        try:
            with self._safety_path.open("rb") as state:
                marker = state.read(64)
        except FileNotFoundError:
            return False, False
        except OSError:
            return True, False
        return marker != b"allowed\n", marker == b"blocked\n"

    def _persist_safety(self, state: bytes) -> None:
        if self._safety_path is not None:
            from ._safety_state import write_state

            write_state(self._safety_path, state)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.close()

    def start(self, spec: RunSpec) -> OperationId:
        resource_limits(self._limits, {"cpu_percent": spec.cpu_percent, "ram_mib": spec.ram_mib})
        trust = authorize_launch(
            spec.trust_mode,
            spec.confirm_user if spec.trust_mode == TrustMode.USER else spec.trusted,
            allow_restricted=self._restricted_runtime is not None,
        )
        if trust is TrustMode.RESTRICTED:
            check_platform()
            if (
                spec.trusted
                or spec.confirm_user
                or spec.interpreter is not None
                or spec.environment is not None
                or spec.working_directory is not None
                or spec.credentials
                or spec.capture_output
            ):
                raise RunError(
                    ErrorCode.UNSUPPORTED, "Restricted runs use the provisioned environment"
                )
        lifetime = grant_lifetime(spec.grant_ttl)
        if len(spec.credentials) > 16 or any(
            key.project != spec.project_id for key in spec.credentials
        ):
            raise ValueError("Credential permissions must belong to this project")
        if (
            len(spec.args) > 32
            or any(not isinstance(value, str) or "\0" in value for value in spec.args)
            or sum(len(value) for value in spec.args) > 1024
        ):
            raise RunError(ErrorCode.INVALID_REQUEST, "Invalid script arguments")
        mode, lines = diagnostic_options(spec.diagnostic, list(spec.breakpoints))
        if mode != "run":
            spec = replace(spec, capture_output=False, breakpoints=lines)
        if spec.run_timeout is not None:
            _timeout(spec.run_timeout)
        try:
            path = spec.script.resolve(strict=True)
            if not path.is_file() or path.suffix.lower() != ".py" or len(str(path)) > 1024:
                raise RunError(ErrorCode.INVALID_REQUEST, "Expected a local Python file")
        except (OSError, ValueError) as error:
            raise RunError(ErrorCode.TARGET_UNAVAILABLE, "Script path is unavailable") from error
        with self._condition:
            if self._blocked:
                raise RunError(ErrorCode.ACCESS_DENIED, "Emergency stop blocks new launches")
            if self._closed:
                raise RunError(ErrorCode.CANCELLED, "Dispatcher is closing")
            if self._active() >= self._max_active:
                raise RunError(ErrorCode.QUEUE_FULL, "Active script limit reached")
            operation = self._accept(InstanceId(uuid4()))
            self._spawn(
                replace(spec, script=path),
                operation,
                trust,
                monotonic() + lifetime if lifetime is not None else None,
            )
            return operation

    def emergency_stop(self) -> OperationId:
        with self._condition:
            if self._emergency is not None:
                return self._emergency
            operation = OperationId(uuid4())
            self._emergency = operation
            self._operations[operation] = OperationStatus(operation, InstanceId(self.dispatcher_id))
            blocked_before = self._blocked and not self._blocked_confirmed
            self._blocked = True
            self._blocked_confirmed = False
            if self._broker is not None:
                self._emergency_input = self._broker.emergency_stop()
            try:
                self._persist_safety(b"pending\n")
            except OSError:
                self._cleanup_failed = True
            self._cleanup_failed |= blocked_before
            for run in self._runs.values():
                if run.status.state in _TERMINAL:
                    continue
                run.emergency = True
                if run.replacement is not None:
                    self._finish(run.replacement, _CANCELLED)
                    run.replacement = None
                self._begin_stop(run, True)
            if self._emergency_input is not None:
                Thread(
                    target=self._wait_emergency_input,
                    args=(self._emergency_input,),
                    name="emergency-input-cleanup",
                    daemon=True,
                ).start()
            self._complete_emergency()
            return operation

    def _wait_emergency_input(self, ticket: InputTicket) -> None:
        try:
            ticket.result(timeout=self._cleanup_timeout)
        except WindowError, OSError, TimeoutError:
            with self._condition:
                self._cleanup_failed = True
        with self._condition:
            self._emergency_input = None
            self._complete_emergency()

    def _complete_emergency(self) -> None:
        operation = self._operations.get(self._emergency) if self._emergency is not None else None
        if (
            operation is None
            or operation.done
            or self._active()
            or self._emergency_input is not None
        ):
            return
        error = None
        if not self._cleanup_failed:
            try:
                self._persist_safety(b"blocked\n")
                self._blocked_confirmed = True
            except OSError:
                self._cleanup_failed = True
        if self._cleanup_failed:
            error = OperationError(
                ErrorCode.TARGET_UNAVAILABLE, "Emergency cleanup was not confirmed"
            )
        self._finish(operation.operation_id, error)

    def allow_launch(self) -> None:
        with self._condition:
            if not self._blocked or not self._blocked_confirmed:
                raise RunError(ErrorCode.ACCESS_DENIED, "Emergency cleanup has not been confirmed")
            try:
                if self._broker is not None:
                    self._broker.allow_launch()
                self._persist_safety(b"allowed\n")
            except (OSError, WindowError) as error:
                raise RunError(
                    ErrorCode.TARGET_UNAVAILABLE, "Cannot persist launch permission"
                ) from error
            self._blocked = False
            self._blocked_confirmed = False
            self._emergency = None

    def pause(self, instance: InstanceId) -> OperationId:
        with self._condition:
            run = self._lookup(instance)
            if run.status.state != InstanceState.RUNNING or run.control is not None:
                raise RunError(ErrorCode.INVALID_REQUEST, "Run is not ready to pause")
            operation = self._accept(instance)
            run.pause_tag = operation
            self._state(run, InstanceState.PAUSING)
            self._control(run, "pause", operation)
            return operation

    def resume(self, instance: InstanceId, *, step: str = "continue") -> OperationId:
        with self._condition:
            run = self._lookup(instance)
            if step not in STEPS or (step != "continue" and run.debug_request is None):
                raise RunError(ErrorCode.INVALID_REQUEST, "Step requires a debugger stop")
            if run.recovery_pause is not None:
                operation = self._accept(instance)
                request_id, _ = run.recovery_pause
                self._end_recovery_pause(run, ipc.Success(request_id, {}))
                self._finish(operation, run.failure)
                return operation
            if run.debug_request is not None:
                operation = self._accept(instance)
                self._send_command(run, ipc.Success(run.debug_request, {"step": step}))
                run.debug_request = None
                run.diagnostic_data = {}
                if run.status.state != InstanceState.STOPPING:
                    self._state(run, InstanceState.RUNNING)
                    self._finish(operation)
                else:
                    self._finish(operation, run.failure)
                return operation
            if run.status.state not in (InstanceState.PAUSED, InstanceState.PAUSING) or (
                run.control is not None and run.control[0] == "resume"
            ):
                raise RunError(ErrorCode.INVALID_REQUEST, "Run is not ready to resume")
            operation = self._accept(instance)
            run.pause_tag = None
            if run.control is not None:
                self._finish(run.control[1], _CANCELLED)
            self._control(run, "resume", operation)
            return operation

    def stop(self, instance: InstanceId, *, force: bool = False) -> OperationId:
        with self._condition:
            run = self._lookup(instance)
            if run.status.state in _TERMINAL:
                raise RunError(ErrorCode.INVALID_REQUEST, "Run is already finished")
            if run.stop is None:
                run.stop = self._accept(instance)
            self._begin_stop(run, force)
            return run.stop

    def restart(self, instance: InstanceId) -> OperationId:
        with self._condition:
            if self._blocked:
                raise RunError(ErrorCode.ACCESS_DENIED, "Emergency stop blocks new launches")
            run = self._lookup(instance)
            run.permissions.check("restart")
            if (
                self._closed
                or run.replacement is not None
                or (run.status.state in _TERMINAL and not run.cleanup)
            ):
                raise RunError(ErrorCode.INVALID_REQUEST, "Run is not ready to restart")
            if run.status.state in _TERMINAL and self._active() >= self._max_active:
                raise RunError(ErrorCode.QUEUE_FULL, "Active script limit reached")
            operation = self._accept(InstanceId(uuid4()))
            if run.status.state in _TERMINAL:
                self._spawn(run.spec, operation, run.permissions.mode, run.permissions.deadline)
            else:
                run.replacement = operation
                self._begin_stop(run, False)
            return operation

    def cancel_operation(self, operation: OperationId) -> None:
        with self._condition:
            current = self.operation(operation)
            run = self._runs.get(current.instance_id)
            if (
                current.done
                or run is None
                or run.startup != operation
                or run.status.state != InstanceState.STARTING
            ):
                raise RunError(
                    ErrorCode.UNSUPPORTED, "Operation cannot be safely cancelled at this stage"
                )
            self._begin_stop(run, True)

    def snapshot(self) -> InstanceSnapshot:
        with self._condition:
            return InstanceSnapshot(
                self.dispatcher_id, self._sequence, tuple(run.status for run in self._runs.values())
            )

    def events(self, dispatcher: UUID, after: int) -> tuple[ipc.Event, ...]:
        with self._condition:
            earliest = self._events[0].sequence - 1 if self._events else 0
            if dispatcher != self.dispatcher_id or not earliest <= after <= self._sequence:
                raise RunError(
                    ErrorCode.TARGET_UNAVAILABLE, "Event cursor expired; request a fresh snapshot"
                )
            return tuple(event for event in self._events if event.sequence > after)[:32]

    def info(self, instance: InstanceId) -> RunInfo:
        with self._condition:
            run = self._lookup(instance)
            return RunInfo(
                run.status,
                run.process.pid if run.process else None,
                (run.finished if run.finished is not None else monotonic()) - run.started,
                run.exit_code,
                run.forced,
                run.cleanup,
                run.failure,
                run.spec.script,
                self.diagnostics(instance)
                if run.spec.diagnostic != "run" or run.error_diagnostics
                else None,
            )

    def journal(self, instance: InstanceId) -> tuple[JournalEntry, ...]:
        with self._condition:
            return tuple(self._lookup(instance).log)

    def permission_status(self, instance: InstanceId) -> ipc.JsonObject:
        with self._condition:
            run = self._lookup(instance)
            status = run.permissions.status()
            if run.status.state in _TERMINAL and status["state"] == "active":
                status["state"] = "closed"
            namespaces: ipc.JsonObject = {}
            for namespace, actions in run.spec.grants:
                namespaces[namespace] = [*sorted(actions)]
            status["namespaces"] = namespaces
            regions: ipc.JsonObject = {title: [*area] for title, area in run.spec.desktop.regions}
            status["desktop"] = {
                "titles": list(run.spec.desktop.titles),
                "input": run.spec.desktop.input,
                "capture": run.spec.desktop.capture,
                "regions": regions,
                "exports": [str(path) for path in run.spec.desktop.exports],
            }
            return status

    def revoke_permissions(self, instance: InstanceId) -> bool:
        with self._condition:
            run = self._lookup(instance)
            revoked = run.permissions.revoke()
            self._revoke_desktop(run)
            return revoked

    def _use_credential(
        self, instance: InstanceId, address: SecretAddress, adapter: Callable[[memoryview], object]
    ) -> None:
        with self._condition:
            run = self._lookup(instance)
            run.permissions.check("secret", allowed=run.status.state == InstanceState.RUNNING)

        def while_running(value: memoryview) -> object:
            with self._condition:
                run.permissions.check("secret", allowed=run.status.state == InstanceState.RUNNING)
            return adapter(value)

        self._permissions.use_secret(run.permissions, address, while_running)

    def diagnostics(self, instance: InstanceId) -> ipc.JsonObject:
        with self._condition:
            run = self._lookup(instance)
            return {
                **run.diagnostic_data,
                **(
                    {"frames": run.error_diagnostics["frames"]}
                    if run.spec.diagnostic == "debug" and run.error_diagnostics
                    else {}
                ),
                **({"failure": run.error_diagnostics} if run.error_diagnostics else {}),
                "mode": run.spec.diagnostic,
                "waiting": run.debug_request is not None,
            }

    def operation(self, operation: OperationId) -> OperationStatus:
        with self._condition:
            self._purge()
            result = self._operations.get(operation)
            if result is None:
                raise RunError(ErrorCode.TARGET_UNAVAILABLE, "Operation result is unavailable")
            return result

    def wait_operation(self, operation: OperationId, *, timeout: float) -> OperationStatus:
        _timeout(timeout)
        deadline = monotonic() + timeout
        with self._condition:
            while not (result := self.operation(operation)).done:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("Client stopped waiting; operation may still be running")
                self._condition.wait(min(remaining, TIMEOUT_MAX))
            return result

    def close(self) -> None:
        with self._condition:
            self._closed = True
            threads = []
            for run in tuple(self._runs.values()):
                if run.status.state not in _TERMINAL:
                    self._begin_stop(run, True)
                if run.thread is not None:
                    threads.append(run.thread)
        deadline = monotonic() + self._cleanup_timeout + self._start_timeout + 1
        for thread in threads:
            thread.join(max(0, deadline - monotonic()))
        if any(thread.is_alive() for thread in threads):
            raise RunError(
                ErrorCode.EXECUTION_TIMEOUT, "Dispatcher shutdown could not confirm worker cleanup"
            )
        if self._broker is not None:
            self._broker.close()
        if self._monitor is not None:
            self._monitor.close()

    def set_performance(self, limits: ResourceLimits) -> ipc.JsonObject:
        with self._condition:
            if self._closed or self._active() or self._blocked or self._cleanup_failed:
                raise RunError(
                    ErrorCode.INVALID_REQUEST, "Resource settings require an idle dispatcher"
                )
            if limits != self._limits and self._broker is not None:
                broker, self._broker = self._broker, None
                broker.close()
            if self._performance_path is not None:
                from ._safety_state import write_state

                write_state(self._performance_path, json.dumps(limits.wire()).encode("utf-8"))
            self._limits = limits
            self._max_active = limits.runs
            self._last_sample = (0, {})
            return limits.wire()

    def performance(self) -> ipc.JsonObject:
        from ._performance_win32 import HardwareMonitor

        with self._condition:
            if self._closed:
                raise RunError(ErrorCode.CANCELLED, "Dispatcher is closing")
            sampled, metrics = self._last_sample
            if monotonic() - sampled >= self._limits.monitor_ms / 1000 or not metrics:
                if self._monitor is None:
                    self._monitor = HardwareMonitor()
                pids = {
                    str(instance): run.process.pid
                    for instance, run in self._runs.items()
                    if run.process is not None and run.status.state not in _TERMINAL
                }
                metrics = self._monitor.read(pids)
                self._last_sample = monotonic(), metrics
            return {"limits": self._limits.wire(), "hardware": metrics, "active": self._active()}

    def _active(self) -> int:
        return sum(run.status.state not in _TERMINAL for run in self._runs.values())

    def _lookup(self, instance: InstanceId) -> _Run:
        run = self._runs.get(instance)
        if run is None:
            raise RunError(ErrorCode.TARGET_UNAVAILABLE, "Run is unavailable")
        return run

    def _accept(self, instance: InstanceId) -> OperationId:
        if self._closed or len(self._operations) - len(self._completed) >= 128:
            code = ErrorCode.CANCELLED if self._closed else ErrorCode.QUEUE_FULL
            raise RunError(code, "Dispatcher cannot accept another operation")
        self._purge()
        key = OperationId(uuid4())
        self._operations[key] = OperationStatus(key, instance)
        return key

    def _purge(self) -> None:
        while self._completed and (
            len(self._completed) > 1000 or next(iter(self._completed.values())) <= monotonic() - 900
        ):
            key, _ = self._completed.popitem(last=False)
            del self._operations[key]

    def _finish(self, operation: OperationId, error: OperationError | None = None) -> None:
        current = self._operations.get(operation)
        if current is None or current.done:
            return
        self._operations[operation] = replace(current, done=True, error=error)
        self._completed[operation] = monotonic()
        data: ipc.JsonObject = {"instance_id": str(current.instance_id)}
        if error is not None:
            data["error"] = {"code": error.code.value, "message": error.message}
        self._emit("operation_finished", data, operation)
        self._purge()

    def _emit(self, name: str, data: ipc.JsonObject, operation: OperationId | None = None) -> None:
        self._sequence += 1
        self._events.append(ipc.Event(self.dispatcher_id, self._sequence, name, data, operation))
        self._condition.notify_all()

    def _state(self, run: _Run, state: InstanceState) -> None:
        run.status = replace(run.status, state=state)
        run.log.append(JournalEntry(datetime.now(timezone.utc), "state", state.value))
        self._emit("instance_state", status_fields(run.status))

    def _spawn(
        self, spec: RunSpec, operation: OperationId, mode: TrustMode, deadline: float | None
    ) -> None:
        instance = self._operations[operation].instance_id
        run = _Run(
            spec,
            InstanceStatus(instance, spec.project_id, InstanceState.STARTING),
            operation,
            monotonic() + self._start_timeout,
            self._permissions.issue(
                instance, spec.project_id, mode, deadline=deadline, secrets=spec.credentials
            ),
        )
        if spec.desktop.titles:
            run.desktop = DesktopOwner(spec.desktop, lease=run.permissions)
        self._runs[instance] = run
        self._state(run, InstanceState.STARTING)
        thread = Thread(
            target=self._supervise, args=(run,), name=f"run-{str(instance)[:8]}", daemon=True
        )
        run.thread = thread
        thread.start()

    def _control(self, run: _Run, name: str, operation: OperationId) -> None:
        run.control = name, operation, monotonic() + self._control_timeout
        self._send_command(run, ipc.Request(operation, name, {}))

    def _send_command(self, run: _Run, message: ipc.Message) -> None:
        try:
            if run.process is not None and run.process.stdin is not None:
                ipc.write(run.process.stdin, message)
        except OSError, ValueError:
            run.failure = OperationError(ErrorCode.TARGET_UNAVAILABLE, "Worker connection was lost")
            if run.control is not None:
                self._finish(run.control[1], run.failure)
            self._begin_stop(run, True)

    def _begin_stop(self, run: _Run, force: bool, *, notify: bool = True) -> None:
        run.forced |= force
        run.recovery_pause = None
        if run.debug_request is not None:
            run.debug_request = None
            run.diagnostic_data = {}
        if run.status.state != InstanceState.STOPPING:
            starting = run.status.state == InstanceState.STARTING
            self._state(run, InstanceState.STOPPING)
            self._revoke_desktop(run)
            run.deadline = monotonic() + self._stop_grace
            if run.control is not None:
                self._finish(run.control[1], _CANCELLED)
                run.control = None
            if starting:
                run.forced = True
            elif not force and notify:
                self._send_command(run, ipc.Request(uuid4(), "stop", {}))

    def _revoke_desktop(self, run: _Run) -> None:
        if self._broker is not None and run.desktop is not None and not run.desktop.cancel.is_set():
            self._broker.revoke(run.status.instance_id, run.desktop)

    def _receive(self, run: _Run, session: ipc.ServerSession, message: ipc.Message) -> None:
        if isinstance(message, ipc.Success):
            if run.status.state == InstanceState.PAUSING and message.request_id == run.pause_tag:
                self._state(run, InstanceState.PAUSED)
                self._finish(OperationId(message.request_id))
                run.control = None
            elif run.control is not None and run.control[:2] == ("resume", message.request_id):
                self._state(run, InstanceState.RUNNING)
                self._finish(OperationId(message.request_id))
                run.control = None
            return
        accepted = session.receive(message)
        if isinstance(accepted, ipc.HelloResult):
            self._send_command(run, accepted)
            if accepted.error is not None:
                run.failure = accepted.error
                self._begin_stop(run, True)
        elif accepted.name == "ready" and run.status.state == InstanceState.STARTING:
            arguments: ipc.JsonObject = {
                "script": str(run.worker_entry or run.spec.script),
                "args": list(run.spec.args),
            }
            if run.spec.working_directory is not None:
                arguments["cwd"] = str(run.spec.working_directory)
            if run.spec.diagnostic != "run":
                arguments["diagnostic"] = run.spec.diagnostic
                arguments["breakpoints"] = list(run.spec.breakpoints)
            self._send_command(
                run,
                ipc.Request(uuid4(), "begin", arguments),
            )
            if run.status.state == InstanceState.STARTING:
                self._state(run, InstanceState.RUNNING)
                self._finish(run.startup)
        elif accepted.name.startswith("project.") and run.status.state not in (
            InstanceState.STARTING,
            InstanceState.STOPPING,
        ):
            request_id = accepted.request_id
            try:
                run.permissions.check("project")
                result = self._project_state.call(
                    run.permissions.project, run.spec.grants, accepted.name[8:], accepted.arguments
                )
                run.permissions.record("project", ok=True)
                reply: ipc.Message = ipc.Success(request_id, result)
            except RunError as denied:
                run.permissions.record("project", ok=False)
                reply = ipc.Failure(request_id, OperationError(denied.code, str(denied)))
            except ValueError, ipc.ProtocolError:
                reply = ipc.Failure(
                    request_id, OperationError(ErrorCode.INVALID_REQUEST, "Invalid project request")
                )
            self._send_command(run, reply)
        elif accepted.name.startswith("desktop.") and run.status.state != InstanceState.STOPPING:
            try:
                run.permissions.check("desktop")
                if run.desktop is None:
                    raise RunError(ErrorCode.ACCESS_DENIED, "No desktop permissions for this run")
                if run.status.state != InstanceState.RUNNING:
                    raise RunError(ErrorCode.CANCELLED, "Run is not accepting desktop operations")
                if run.desktop_request is not None:
                    raise RunError(
                        ErrorCode.QUEUE_FULL, "One desktop request per script is allowed"
                    )
                if self._broker is None:
                    self._broker = DesktopBroker(self._desktop_adapter, limits=self._limits)
                self._broker.submit(
                    run.status.instance_id, run.desktop, accepted.name[8:], accepted.arguments
                )
                run.desktop_request = accepted.request_id
            except (RunError, WindowError) as denied:
                run.permissions.record("desktop", ok=False)
                self._send_command(
                    run, ipc.Failure(accepted.request_id, OperationError(denied.code, str(denied)))
                )
        elif accepted.name == "recovery.pause":
            duration = accepted.arguments.get("timeout")
            if (
                run.status.state != InstanceState.RUNNING
                or isinstance(duration, bool)
                or not isinstance(duration, (int, float))
                or not 0 < duration <= TIMEOUT_MAX
            ):
                self._send_command(
                    run,
                    ipc.Failure(
                        accepted.request_id,
                        OperationError(ErrorCode.INVALID_REQUEST, "Recovery pause unavailable"),
                    ),
                )
            else:
                run.recovery_pause = accepted.request_id, monotonic() + duration
                self._state(run, InstanceState.PAUSED)
        elif accepted.name == "recovery.cancel-pause":
            if run.recovery_pause is not None and run.recovery_pause[0] == accepted.request_id:
                self._end_recovery_pause(run, ipc.Failure(accepted.request_id, _CANCELLED))
        elif accepted.name == "debug.hit" and run.spec.diagnostic == "debug":
            if run.status.state == InstanceState.RUNNING:
                run.debug_request = accepted.request_id
                run.diagnostic_data = accepted.arguments
                self._state(run, InstanceState.PAUSED)
            elif run.status.state != InstanceState.STOPPING:
                self._send_command(run, ipc.Success(accepted.request_id, {"step": "continue"}))
        elif accepted.name == "profile.report" and run.spec.diagnostic == "profile":
            run.diagnostic_data = accepted.arguments
        elif accepted.name == "finished":
            error = accepted.arguments.get("exception")
            if not isinstance(error, str):
                raise ipc.ProtocolError("Invalid worker completion")
            if error:
                name = (
                    error if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", error) else "ScriptError"
                )
                if run.status.state != InstanceState.STOPPING:
                    run.error_diagnostics = failure_fields(accepted.arguments.get("failure"))
                    reported = run.error_diagnostics.get("code")
                    code = (
                        ErrorCode(reported)
                        if isinstance(reported, str)
                        else ErrorCode.TARGET_UNAVAILABLE
                    )
                    run.failure = OperationError(code, f"Script raised {name}")
            self._begin_stop(run, False, notify=False)
        elif run.status.state != InstanceState.STOPPING:
            raise ipc.ProtocolError("Unexpected worker command")

    def _end_recovery_pause(self, run: _Run, reply: ipc.Success | ipc.Failure) -> None:
        run.recovery_pause = None
        self._state(run, InstanceState.RUNNING)
        self._send_command(run, reply)

    def _desktop_reply(self, run: _Run) -> None:
        if (
            run.desktop is None
            or run.desktop_request is None
            or run.status.state == InstanceState.STOPPING
        ):
            return
        pending = run.desktop.pending
        if pending is None or not pending.done():
            return
        request_id, run.desktop_request = run.desktop_request, None
        try:
            run.permissions.check("desktop")
            reply: ipc.Message = ipc.Success(request_id, pending.result())
            run.permissions.record("desktop", ok=True)
        except (RunError, WindowError) as error:
            run.permissions.record("desktop", ok=False)
            reply = ipc.Failure(request_id, OperationError(error.code, str(error)))
        except ValueError, KeyError, OSError:
            reply = ipc.Failure(
                request_id, OperationError(ErrorCode.INVALID_REQUEST, "Invalid desktop request")
            )
        self._send_command(run, reply)

    def _supervise(self, run: _Run) -> None:
        from ._run_job import ProcessJob

        process: subprocess.Popen[bytes] | RestrictedProcess | None = None
        restricted: RestrictedProcess | None = None
        container: Container | None = None
        job: ProcessJob | None = None
        readers: list[Thread] = []
        stop_reading = Event()
        drained = Event()
        inbox: Queue[ipc.Message | Exception] = Queue(maxsize=32)
        try:
            with self._condition:
                cancelled_at_launch = run.status.state == InstanceState.STOPPING
                if cancelled_at_launch:
                    return
            bootstrap = ["-I", "-S", "-B", "-u", "-c", _BOOTSTRAP]
            if run.permissions.mode is TrustMode.RESTRICTED:
                from ._appcontainer_win32 import Container

                assert self._restricted_runtime is not None
                container = Container()
                entry = self._restricted_runtime.stage(container.root, run.spec.script)
                with self._condition:
                    if run.status.state == InstanceState.STOPPING:
                        return
                    if monotonic() >= run.deadline:
                        raise RunError(
                            ErrorCode.EXECUTION_TIMEOUT, "Restricted worker readiness expired"
                        )
                    run.worker_entry = entry
                    restricted, job = container.launch(
                        container.root / "python.exe", [*bootstrap, str(container.root / "app")]
                    )
                    process = restricted
            else:
                environment = (
                    dict(run.spec.environment) if run.spec.environment is not None else None
                )
                if self._limits.ocr_threads:
                    if environment is None:
                        environment = dict(os.environ)
                    environment["OMP_THREAD_LIMIT"] = str(self._limits.ocr_threads)
                process = subprocess.Popen(
                    [str(run.spec.interpreter or sys.executable), *bootstrap, _ROOT],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE if run.spec.capture_output else subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    env=environment,
                )
                job = ProcessJob(process.pid)
            cpu = min(filter(None, (self._limits.cpu_percent, run.spec.cpu_percent)), default=0)
            memory = min(filter(None, (self._limits.ram_mib, run.spec.ram_mib)), default=0)
            try:
                if cpu or memory:
                    job.limit(cpu, memory * MIB)
            except OSError as error:
                raise RunError(
                    ErrorCode.UNSUPPORTED, "Windows could not apply the requested job limits"
                ) from error
            with self._condition:
                run.process = process
            reader = Thread(
                target=_read_worker, args=(process, inbox, drained, stop_reading), daemon=True
            )
            readers.append(reader)
            reader.start()
            if process.stderr is not None:
                env = (
                    run.spec.environment if run.spec.environment is not None else os.environ.items()
                )
                logger = Thread(
                    target=self._read_output, args=(run, process, output_secrets(env)), daemon=True
                )
                readers.append(logger)
                logger.start()
            session = ipc.ServerSession()
            while True:
                try:
                    message = inbox.get(timeout=0.02)
                except Empty:
                    message = None
                with self._condition:
                    now = monotonic()
                    if run.permissions.expire():
                        self._revoke_desktop(run)
                    if run.status.state == InstanceState.STARTING and now >= run.deadline:
                        run.failure = OperationError(
                            ErrorCode.EXECUTION_TIMEOUT, "Worker readiness expired"
                        )
                        self._begin_stop(run, True)
                    if (
                        run.spec.run_timeout is not None
                        and run.status.state not in (InstanceState.STARTING, InstanceState.STOPPING)
                        and now - run.started >= run.spec.run_timeout
                    ):
                        run.failure = OperationError(
                            ErrorCode.EXECUTION_TIMEOUT, "Script watchdog deadline expired"
                        )
                        self._begin_stop(run, True)
                    if run.status.state == InstanceState.STOPPING and (
                        run.forced or now >= run.deadline
                    ):
                        run.forced |= process.poll() is None
                        break
                    if isinstance(message, Exception):
                        raise message
                    if message is not None:
                        self._receive(run, session, message)
                    self._desktop_reply(run)
                    if run.recovery_pause is not None and now >= run.recovery_pause[1]:
                        request_id, _ = run.recovery_pause
                        self._end_recovery_pause(
                            run,
                            ipc.Failure(
                                request_id,
                                OperationError(
                                    ErrorCode.EXECUTION_TIMEOUT, "Recovery pause expired"
                                ),
                            ),
                        )
                    if run.control is not None and now >= run.control[2]:
                        self._finish(
                            run.control[1],
                            OperationError(
                                ErrorCode.EXECUTION_TIMEOUT,
                                "Worker has not acknowledged the change",
                            ),
                        )
                        # Keep the correlation so a late acknowledgement can update the state.
                        run.control = run.control[0], run.control[1], math.inf
                    if drained.is_set() and inbox.empty():
                        if process.poll() is not None:
                            break
                        if run.status.state != InstanceState.STOPPING:
                            run.failure = OperationError(
                                ErrorCode.TARGET_UNAVAILABLE, "Worker closed its connection"
                            )
                            self._begin_stop(run, False, notify=False)
        except RunError as error:
            with self._condition:
                run.failure = OperationError(error.code, str(error))
        except (OSError, ipc.ProtocolError, ValueError) as error:
            code = (
                ErrorCode.UNSUPPORTED
                if isinstance(error, OSError) and job is None
                else ErrorCode.TARGET_UNAVAILABLE
            )
            with self._condition:
                run.failure = OperationError(code, "Worker launch or IPC failed")
        finally:
            stop_reading.set()
            with self._condition:
                self._begin_stop(run, False, notify=False)
            try:
                if process is not None:
                    if job is not None:
                        job.cleanup(process, self._cleanup_timeout)
                    else:
                        process.kill()
                confirmed = True
            except OSError, TimeoutError, subprocess.TimeoutExpired:
                confirmed = False
            finally:
                if job is not None:
                    job.close()
            if process is not None:
                try:
                    self._reap(process, readers)
                except OSError, TimeoutError, subprocess.TimeoutExpired:
                    confirmed = False
            if self._broker is not None and run.desktop is not None:
                try:
                    self._broker.finish(run.status.instance_id, run.desktop, self._cleanup_timeout)
                except OSError, WindowError, RunError, TimeoutError:
                    confirmed = False
            exit_code = None
            if process is not None:
                try:
                    exit_code = process.poll()
                except OSError:
                    confirmed = False
            if restricted is not None:
                restricted.close()
            if container is not None:
                try:
                    container.close()
                except OSError:
                    confirmed = False
            self._terminated(run, exit_code, confirmed)

    def _reap(
        self, process: subprocess.Popen[bytes] | RestrictedProcess, readers: list[Thread]
    ) -> None:
        deadline = monotonic() + self._cleanup_timeout
        with ExitStack() as cleanup:
            if process.stdin is not None:
                cleanup.callback(process.stdin.close)
            process.wait(timeout=self._cleanup_timeout)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    cleanup.callback(stream.close)
            for reader in readers:
                reader.join(max(0, deadline - monotonic()))
            if any(reader.is_alive() for reader in readers):
                raise TimeoutError("Worker pipe readers did not finish")

    def _terminated(self, run: _Run, exit_code: int | None, confirmed: bool) -> None:
        with self._condition:
            run.cleanup = confirmed
            if run.debug_request is not None:
                run.debug_request = None
                run.diagnostic_data = {}
            run.finished = monotonic()
            run.exit_code = exit_code
            if not confirmed:
                self._cleanup_failed = True
                run.failure = OperationError(
                    ErrorCode.EXECUTION_TIMEOUT, "Worker cleanup was not confirmed"
                )
            startup = self._operations.get(run.startup)
            if startup is not None and not startup.done:
                self._finish(run.startup, run.failure or _CANCELLED)
            if (
                run.failure is None
                and run.exit_code not in (None, 0)
                and run.stop is None
                and run.replacement is None
                and not run.emergency
            ):
                run.failure = OperationError(
                    ErrorCode.TARGET_UNAVAILABLE, "Script exited unsuccessfully"
                )
            if run.failure is not None:
                run.log.append(
                    JournalEntry(datetime.now(timezone.utc), "error", run.failure.message)
                )
            self._state(run, InstanceState.FAILED if run.failure else InstanceState.STOPPED)
            if run.stop is not None:
                self._finish(run.stop, run.failure)
            if run.replacement is not None:
                if confirmed and not self._closed and not self._blocked:
                    try:
                        run.permissions.check("restart")
                    except RunError as error:
                        self._finish(run.replacement, OperationError(error.code, str(error)))
                    else:
                        self._spawn(
                            run.spec,
                            run.replacement,
                            run.permissions.mode,
                            run.permissions.deadline,
                        )
                else:
                    self._finish(run.replacement, run.failure or _CANCELLED)
            self._history.append(run.status.instance_id)
            if len(self._history) > 128:
                self._runs.pop(self._history.popleft(), None)
            self._complete_emergency()

    def _read_output(
        self,
        run: _Run,
        process: subprocess.Popen[bytes] | RestrictedProcess,
        secrets: tuple[str, ...],
    ) -> None:
        assert process.stderr is not None
        try:
            while chunk := process.stderr.readline(1024):
                if len(chunk) == 1024 and not chunk.endswith(b"\n"):
                    while chunk and not chunk.endswith(b"\n"):
                        chunk = process.stderr.readline(1024)
                    continue
                text = chunk.decode("utf-8", "replace").rstrip("\r\n")
                text = "".join(char for char in text if char.isprintable() or char == "\t")
                with self._condition:
                    run.log.append(
                        JournalEntry(
                            datetime.now(timezone.utc), "output", redact_output(text, secrets)
                        )
                    )
        except OSError:
            return


def _read_worker(
    process: subprocess.Popen[bytes] | RestrictedProcess,
    inbox: Queue[ipc.Message | Exception],
    drained: Event,
    stop: Event,
) -> None:
    assert process.stdout is not None
    try:
        while not stop.is_set() and (message := ipc.read(process.stdout)) is not None:
            inbox.put_nowait(message)
    except Full:
        stop.set()
    except (OSError, ipc.ProtocolError) as error:
        try:
            inbox.put_nowait(error)
        except Full:
            stop.set()
    finally:
        drained.set()


def status_fields(status: InstanceStatus) -> ipc.JsonObject:
    return {
        "instance_id": str(status.instance_id),
        "project_id": str(status.project_id),
        "state": status.state.value,
    }


def _timeout(value: float) -> None:
    if not math.isfinite(value) or value <= 0:
        raise ValueError("Timeout must be finite and positive")

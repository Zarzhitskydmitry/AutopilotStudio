"""Bootstrap a single script after the dispatcher grants permission to run it."""

import cProfile
import os
import runpy
import site
import sys
from io import BytesIO, TextIOWrapper
from pathlib import Path
from threading import Condition, Event, Lock, Thread, current_thread, main_thread
from typing import BinaryIO
from uuid import UUID, uuid4

from . import ipc
from ._diagnostics import ScriptDebugger, diagnostic_options, failure_snapshot, profile_report
from .contracts import ErrorCode, RunError

_condition = Condition()
_send_lock = Lock()
_writer: BinaryIO | None = None
_pause: UUID | None = None
_acknowledged: UUID | None = None
_stopped = False
_responses: dict[UUID, ipc.Success | ipc.Failure | None] = {}


class _StopScript(SystemExit):
    pass


def is_managed() -> bool:
    return _writer is not None


def _send(message: ipc.Message) -> None:
    assert _writer is not None
    with _send_lock:
        ipc.write(_writer, message)


def checkpoint(*, managed_only: bool = True) -> None:
    with _condition:
        if _writer is None:
            if managed_only:
                raise RuntimeError("Checkpoint is only available in a managed script")
            return
        global _acknowledged
        while not _stopped and _pause is not None:
            if current_thread() is main_thread() and _acknowledged != _pause:
                _send(ipc.Success(_pause, {}))
                _acknowledged = _pause
            _condition.wait()
        if _stopped:
            raise _StopScript()


def project_request(name: str, data: ipc.JsonObject) -> ipc.JsonObject:
    return request(f"project.{name}", data)


def request(
    name: str, data: ipc.JsonObject, *, pause_cancel: Event | None = None
) -> ipc.JsonObject:
    checkpoint()
    request_id = uuid4()
    with _condition:
        if len(_responses) >= 16:
            raise RunError(ErrorCode.QUEUE_FULL, "Too many concurrent project requests")
        _responses[request_id] = None
    try:
        try:
            _send(ipc.Request(request_id, name, data))
        except OSError as error:
            raise RunError(ErrorCode.TARGET_UNAVAILABLE, "Project connection was lost") from error

        def replied() -> bool:
            return _stopped or _responses[request_id] is not None

        if pause_cancel is not None:
            with _condition:
                while not replied() and not pause_cancel.is_set():
                    _condition.wait(0.05)
                cancel_pause = not replied()
            if cancel_pause:
                try:
                    _send(ipc.Request(request_id, "recovery.cancel-pause", {}))
                except OSError as error:
                    raise RunError(ErrorCode.CANCELLED, "Recovery pause cancelled") from error
        with _condition:
            _condition.wait_for(replied)
            reply = _responses[request_id]
            if reply is None:
                raise _StopScript()
        if isinstance(reply, ipc.Failure):
            raise RunError(reply.error.code, reply.error.message)
        assert isinstance(reply, ipc.Success)
        return reply.result
    finally:
        with _condition:
            del _responses[request_id]


def _control(reader: BinaryIO) -> None:
    global _pause, _stopped
    try:
        while (message := ipc.read(reader)) is not None:
            with _condition:
                if isinstance(message, (ipc.Success, ipc.Failure)):
                    if message.request_id not in _responses:
                        return
                    _responses[message.request_id] = message
                    _condition.notify_all()
                elif not isinstance(message, ipc.Request):
                    return
                elif message.name == "pause":
                    _pause = message.request_id
                elif message.name == "resume":
                    _pause = None
                    _send(ipc.Success(message.request_id, {}))
                elif message.name == "stop":
                    return
                else:
                    return
    except OSError, ipc.ProtocolError:
        pass
    finally:
        with _condition:
            _stopped = True
            _condition.notify_all()


def main() -> int:
    global _writer
    reader = os.fdopen(os.dup(0), "rb", buffering=0)
    _writer = os.fdopen(os.dup(1), "wb", buffering=0)
    try:
        with open(os.devnull, "rb") as null:
            os.dup2(null.fileno(), 0)
    except PermissionError:
        # LPAC on Windows 10 denies opening NUL. Keep the broker's duplicate private.
        os.close(0)
        sys.stdin = sys.__stdin__ = TextIOWrapper(BytesIO(), encoding="utf-8")  # type: ignore[misc]
    os.dup2(2, 1)

    _send(ipc.Hello(ipc.VERSION))
    if ipc.read(reader) != ipc.HelloResult(ipc.VERSION):
        return 2
    _send(ipc.Request(uuid4(), "ready", {}))
    message = ipc.read(reader)
    if not isinstance(message, ipc.Request) or message.name != "begin":
        return 2
    name, argv = message.arguments.get("script"), message.arguments.get("args")
    cwd = message.arguments.get("cwd")
    if (
        not isinstance(name, str)
        or not isinstance(argv, list)
        or not all(isinstance(arg, str) for arg in argv)
        or (cwd is not None and not isinstance(cwd, str))
    ):
        return 2
    script = Path(name)
    mode, lines = diagnostic_options(
        message.arguments.get("diagnostic", "run"), message.arguments.get("breakpoints", [])
    )
    Thread(target=_control, args=(reader,), daemon=True, name="script-control").start()
    exception = ""
    failure: ipc.JsonObject = {}
    secrets = tuple(os.environ.values())
    debugger = None
    profiler = None
    try:
        checkpoint()
        # The bootstrap interpreter uses -S so site startup runs only after authorization.
        site.main()
        os.chdir(cwd if cwd is not None else script.parent)
        sys.path.insert(0, str(script.parent))
        sys.argv = [str(script), *(arg for arg in argv if isinstance(arg, str))]

        def execute() -> object:
            return runpy.run_path(str(script), run_name="__main__")

        if mode == "debug":

            def pause(snapshot: ipc.JsonObject) -> ipc.JsonObject:
                return request("debug.hit", snapshot)

            debugger = ScriptDebugger(str(script), lines, secrets, pause)
            debugger.run(execute)
        elif mode == "profile":
            profiler = cProfile.Profile()
            profiler.runcall(execute)
        else:
            execute()
        checkpoint()
    except _StopScript:
        pass
    except SystemExit as error:
        if error.code not in (0, None):
            exception = "SystemExit"
            failure = failure_snapshot(str(script), error, secrets)
    except BaseException as error:
        failure = failure_snapshot(str(script), error, secrets)
        exception = str(failure["exception"]) if mode == "run" else "ScriptError"
    try:
        if profiler is not None:
            _send(
                ipc.Request(
                    uuid4(),
                    "profile.report",
                    profile_report(profiler, str(script), os.environ.values()),
                )
            )
        _send(ipc.Request(uuid4(), "finished", {"exception": exception, "failure": failure}))
    except OSError:
        return 2
    return int(bool(exception))

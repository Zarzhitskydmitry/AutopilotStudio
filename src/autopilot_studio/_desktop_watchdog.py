"""Independent Windows guard. Only this process injects managed physical input."""

import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from typing import BinaryIO, cast
from uuid import uuid4

from . import _run_pipe, ipc
from ._input_win32 import Win32Input
from ._run_job import ProcessJob
from ._safety_state import write_state
from .contracts import CoordinateOrigin, CoordinateSpace, ErrorCode, Input, OperationError, Point
from .input import EventKind, InputEvent
from .windows import WindowError

_SCREEN = CoordinateSpace(CoordinateOrigin.SCREEN)
_HEARTBEAT = 5.0
_ROOT = str(Path(__file__).resolve().parents[1])
_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv.pop(1)); "
    "from autopilot_studio._desktop_watchdog import main; sys.exit(main())"
)


class WatchdogInput:
    """Keep accepted holds outside the dispatcher and release them on connection loss."""

    def __init__(self, native: Win32Input) -> None:
        self._native = native
        self._held: dict[tuple[EventKind, int], InputEvent] = {}

    def send(self, events: tuple[InputEvent, ...]) -> int:
        accepted = self._native.send(events)
        for event in events[:accepted]:
            if event.kind in (EventKind.KEY, EventKind.BUTTON, EventKind.UNICODE):
                key = event.kind, event.value
                if event.up:
                    self._held.pop(key, None)
                else:
                    self._held[key] = replace(event, up=True)
        return accepted

    def cleanup(self) -> bool:
        for _ in range(3):
            if not self._held:
                return True
            self.send(tuple(reversed(self._held.values())))
        return not self._held


def _event_data(event: InputEvent) -> ipc.JsonValue:
    if event.point is None:
        point: ipc.JsonValue = None
    else:
        point = [event.point.x, event.point.y]
    return [event.kind.value, event.value, event.up, point]


def _event(data: ipc.JsonValue) -> InputEvent:
    match data:
        case [str(kind), int(value), bool(up), None]:
            return InputEvent(EventKind(kind), value, up)
        case [str(kind), int(value), bool(up), [int(x), int(y)]]:
            return InputEvent(EventKind(kind), value, up, Point(x, y, _SCREEN))
    raise ValueError("Invalid guarded input packet")


class DesktopWatchdog:
    """Adapter and heartbeat client for a dispatcher that owns its own process."""

    def __init__(self, path: Path, namespace: str) -> None:
        self._native = Win32Input()
        self._lock = Lock()
        self._process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-u",
                "-c",
                _BOOTSTRAP,
                _ROOT,
                str(os.getpid()),
                str(path),
                namespace,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self._last = 0.0
        try:
            self.pulse()
        except BaseException:
            self.close()
            raise

    def _call(self, name: str, data: ipc.JsonObject) -> ipc.JsonObject:
        request = ipc.Request(uuid4(), name, data)
        with self._lock:
            writer, reader = self._process.stdin, self._process.stdout
            assert writer is not None and reader is not None
            try:
                ipc.write(writer, request)
                reply = ipc.read(reader)
            except (OSError, ipc.ProtocolError) as error:
                raise WindowError(
                    ErrorCode.TARGET_UNAVAILABLE, "Desktop watchdog disconnected"
                ) from error
            if isinstance(reply, ipc.Failure) and reply.request_id == request.request_id:
                raise WindowError(reply.error.code, reply.error.message)
            if not isinstance(reply, ipc.Success) or reply.request_id != request.request_id:
                raise WindowError(
                    ErrorCode.TARGET_UNAVAILABLE, "Desktop watchdog did not confirm the command"
                )
            return reply.result

    def pulse(self) -> None:
        now = monotonic()
        if now - self._last >= 0.25:
            self._call("heartbeat", {})
            self._last = now

    def foreground(self) -> int | None:
        return self._native.foreground()

    def hit(self, point: Point) -> int | None:
        return self._native.hit(point)

    def cursor(self) -> Point:
        return self._native.cursor()

    def is_down(self, event: InputEvent) -> bool:
        return self._native.is_down(event)

    def send(self, events: tuple[InputEvent, ...]) -> int:
        return cast(
            int, self._call("send", {"events": [_event_data(event) for event in events]})["count"]
        )

    def send_checked(self, command: Input, events: tuple[InputEvent, ...]) -> int:
        return cast(
            int,
            self._call(
                "send",
                {
                    "events": [_event_data(event) for event in events],
                    "target": command.window.handle,
                },
            )["count"],
        )

    def close(self, *, clean: bool = False) -> None:
        try:
            if clean:
                self._call("shutdown", {})
        finally:
            if self._process.stdin is not None:
                self._process.stdin.close()
            if self._process.stdout is not None:
                self._process.stdout.close()
            Thread(target=self._process.wait, name="desktop-guard-reaper", daemon=True).start()


def _serve_guard(
    job: ProcessJob, path: Path, reader: BinaryIO, writer: BinaryIO, native: Win32Input
) -> None:
    last = monotonic()
    complete = Event()
    crashed = Event()
    input_guard = WatchdogInput(native)
    clean = False
    lease = None

    def watch() -> None:
        while not complete.wait(0.1):
            if monotonic() - last >= _HEARTBEAT:
                crashed.set()
                try:
                    write_state(path, b"pending\n")
                finally:
                    job.terminate()
                return

    monitor = Thread(target=watch, name="dispatcher-heartbeat", daemon=True)
    monitor.start()
    try:
        while isinstance(message := ipc.read(reader), ipc.Request):
            result: ipc.JsonObject = {}
            match message.name:
                case "heartbeat":
                    last = monotonic()
                case "send":
                    if crashed.is_set():
                        break
                    if lease is None:
                        try:
                            lease = _run_pipe.Listener(
                                _run_pipe.address("standalone-input"), complete
                            )
                        except OSError:
                            ipc.write(
                                writer,
                                ipc.Failure(
                                    message.request_id,
                                    OperationError(
                                        ErrorCode.TARGET_UNAVAILABLE,
                                        "Exclusive input queue unavailable",
                                    ),
                                ),
                            )
                            continue
                    payload = message.arguments["events"]
                    if not isinstance(payload, list) or len(payload) > 16384:
                        raise ValueError("Invalid guarded input packet")
                    events = tuple(_event(event) for event in payload)
                    target = message.arguments.get("target")
                    if target is not None and (
                        target != native.foreground()
                        or any(
                            event.point is not None and native.hit(event.point) != target
                            for event in events
                        )
                    ):
                        ipc.write(
                            writer,
                            ipc.Failure(
                                message.request_id,
                                OperationError(
                                    ErrorCode.TARGET_UNAVAILABLE,
                                    "Target focus changed before guarded input",
                                ),
                            ),
                        )
                        continue
                    result["count"] = input_guard.send(events)
                case "shutdown":
                    clean = input_guard.cleanup()
                    if not clean:
                        break
                case _:
                    raise ValueError("Unknown desktop watchdog command")
            ipc.write(writer, ipc.Success(message.request_id, result))
    finally:
        complete.set()
        monitor.join()
        try:
            if not clean or crashed.is_set():
                try:
                    write_state(path, b"pending\n")
                finally:
                    try:
                        job.terminate()
                        job.wait_empty(monotonic() + 5)
                    finally:
                        if not input_guard.cleanup():
                            raise RuntimeError("Physical input cleanup was not confirmed")
                write_state(path, b"blocked\n")
            else:
                job.wait_empty(monotonic() + 5)
        finally:
            if lease is not None:
                lease.close()


def main() -> int:
    pid, raw_path, namespace = sys.argv[1:]
    path = Path(raw_path)
    armed = path.with_suffix(".armed")
    endpoint, sid = _run_pipe.address(namespace)
    lease = _run_pipe.Listener((endpoint + ".guard", sid), Event())
    job = None
    try:
        if armed.exists():
            write_state(path, b"pending\n")
        write_state(armed, b"armed\n")
        job = ProcessJob(int(pid))
        _serve_guard(job, path, sys.stdin.buffer, sys.stdout.buffer, Win32Input())
        armed.unlink(missing_ok=True)
    finally:
        if job is not None:
            job.close()
        lease.close()
    return 0

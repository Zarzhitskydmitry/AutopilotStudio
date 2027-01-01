"""Single-dispatcher queue for shared physical input."""

import math
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from threading import Condition, Event, Thread
from time import monotonic

from .contracts import ErrorCode, Input, InputMode, InstanceId, Window
from .input import EventKind, InputController, InputEvent
from .windows import WindowError

_HOLDABLE = (EventKind.KEY, EventKind.BUTTON, EventKind.UNICODE)


class InputTicket:
    """Wait for an operation. Expiry of the caller's wait leaves it running."""

    def __init__(self) -> None:
        self._completion: Future[None] = Future()

    def result(self, timeout: float | None = None) -> None:
        self._completion.result(timeout)

    def done(self) -> bool:
        return self._completion.done()


@dataclass(slots=True)
class _Command:
    input: Input
    timeout: float | None
    authorize: Callable[[], None] | None = None
    ticket: InputTicket = field(default_factory=InputTicket)
    interrupted: Event = field(default_factory=Event)


@dataclass(frozen=True, slots=True)
class _Hold:
    owner: InstanceId
    window: Window
    release: InputEvent


class InputQueue:
    """Owns the active input adapter for one dispatcher and desktop."""

    def __init__(
        self,
        controller: InputController,
        *,
        capacity: int = 128,
        guarded_send: Callable[[Input, tuple[InputEvent, ...]], int] | None = None,
    ) -> None:
        if capacity < 1:
            raise ValueError("Input queue capacity must be positive")
        self._controller = controller
        self._guarded_send = guarded_send
        self._native = controller._active
        self._capacity = capacity
        self._condition = Condition()
        self._pending: deque[_Command] = deque()
        self._working: _Command | None = None
        self._owners: set[InstanceId] = set()
        self._stopped: set[InstanceId] = set()
        self._cleanup: deque[tuple[InstanceId | None, InputTicket]] = deque()
        self._owner_stops: dict[InstanceId, InputTicket] = {}
        self._emergency: InputTicket | None = None
        self._holds: dict[tuple[EventKind, int], _Hold] = {}
        self._closing = False
        self._shutdown = False
        self._thread = Thread(target=self._run, name="physical-input", daemon=True)
        self._thread.start()

    def submit(
        self,
        command: Input,
        *,
        timeout: float | None = None,
        authorize: Callable[[], None] | None = None,
    ) -> InputTicket:
        if command.mode is not InputMode.ACTIVE:
            raise WindowError(ErrorCode.UNSUPPORTED, "Queue accepts physical input only")
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Execution timeout must be finite and positive")
        with self._condition:
            if self._closing or self._emergency is not None or command.owner in self._stopped:
                raise _cancelled()
            if len(self._pending) >= self._capacity:
                raise WindowError(ErrorCode.QUEUE_FULL, "Physical input queue is full")
            if authorize is not None:
                authorize()
            work = _Command(command, timeout, authorize)
            self._owners.add(command.owner)
            self._pending.append(work)
            self._condition.notify()
            return work.ticket

    def stop_owner(self, owner: InstanceId) -> InputTicket:
        with self._condition:
            if self._closing:
                raise _cancelled()
            previous = self._owner_stops.get(owner)
            if previous is not None:
                return previous
            self._stopped.add(owner)
            self._interrupt(owner)
            ticket = InputTicket()
            self._owner_stops[owner] = ticket
            self._cleanup.append((owner, ticket))
            self._condition.notify()
            return ticket

    def emergency_stop(self) -> InputTicket:
        with self._condition:
            if self._emergency is not None:
                result = self._emergency._completion
                if not result.done() or result.exception() is None:
                    return self._emergency
            self._stopped.update(self._owners)
            self._interrupt(None)
            self._emergency = InputTicket()
            self._cleanup.appendleft((None, self._emergency))
            self._condition.notify()
            return self._emergency

    def forget_owner(self, owner: InstanceId) -> None:
        """Forget a retired owner after its cleanup ticket has completed."""
        with self._condition:
            self._owners.discard(owner)
            self._stopped.discard(owner)

    def resume(self) -> None:
        """Explicitly allow new owners after successful emergency cleanup."""
        with self._condition:
            if self._closing or self._emergency is None:
                raise _cancelled()
            result = self._emergency._completion
            if not result.done() or result.exception() is not None:
                raise _cancelled()
            self._emergency = None

    def close(self) -> None:
        with self._condition:
            self._closing = True
        try:
            self.emergency_stop().result()
        finally:
            with self._condition:
                self._shutdown = True
                self._condition.notify()
            self._thread.join()

    def _interrupt(self, owner: InstanceId | None) -> None:
        if self._working and (owner is None or self._working.input.owner == owner):
            self._working.interrupted.set()
        remaining: deque[_Command] = deque()
        for work in self._pending:
            if owner is None or work.input.owner == owner:
                work.ticket._completion.set_exception(_cancelled())
            else:
                remaining.append(work)
        self._pending = remaining

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._shutdown or self._cleanup or self._pending)
                work = None
                if self._cleanup:
                    owner, ticket = self._cleanup.popleft()
                elif self._shutdown:
                    return
                else:
                    work = self._pending.popleft()
                    self._working = work
                    owner, ticket = work.input.owner, work.ticket
            if work is None:
                self._finish_cleanup(owner, ticket)
            else:
                self._execute(work)

    def _finish_cleanup(self, owner: InstanceId | None, ticket: InputTicket) -> None:
        error = None
        try:
            self._release(owner)
        except Exception as failure:
            error = failure
        with self._condition:
            if owner is not None:
                self._owner_stops.pop(owner)
            if error is None:
                ticket._completion.set_result(None)
            else:
                ticket._completion.set_exception(error)

    def _execute(self, work: _Command) -> None:
        deadline = math.inf if work.timeout is None else monotonic() + work.timeout

        def wait(delay: float) -> None:
            until = monotonic() + delay
            while True:
                if work.interrupted.is_set():
                    raise _cancelled()
                if work.authorize is not None:
                    work.authorize()
                now = monotonic()
                if now >= deadline:
                    raise WindowError(
                        ErrorCode.EXECUTION_TIMEOUT, "Physical input deadline expired"
                    )
                if now >= until:
                    return
                work.interrupted.wait(min(until, deadline) - now)

        def send(events: tuple[InputEvent, ...], verify: Callable[[], None]) -> int:
            return self._send(work.input, events, verify, wait)

        error = None
        try:
            wait(0)
            self._controller._execute_active(work.input, send, wait)
            wait(0)
        except Exception as failure:
            error = failure
            with self._condition:
                owner = work.input.owner
                stopping = work.interrupted.is_set()
                self._stopped.add(owner)
                self._interrupt(owner)
            if not stopping:
                try:
                    self._release(owner)
                except Exception as cleanup_failure:
                    cleanup_failure.__cause__ = failure
                    error = cleanup_failure
        with self._condition:
            self._working = None
            if error is None:
                work.ticket._completion.set_result(None)
            else:
                work.ticket._completion.set_exception(error)

    def _send(
        self,
        command: Input,
        events: tuple[InputEvent, ...],
        verify: Callable[[], None],
        wait: Callable[[float], None],
    ) -> int:
        held = self._holds.copy()
        for hold in held.values():
            event = hold.release
            reserves_input = event.kind is EventKind.BUTTON or (
                event.kind is EventKind.KEY and event.value in (16, 17, 18)
            )
            if hold.window.window_id != command.window.window_id or (
                reserves_input and hold.owner != command.owner
            ):
                raise WindowError(ErrorCode.ACCESS_DENIED, "Another target owns shared input")
        changes: list[tuple[tuple[EventKind, int], _Hold | None] | None] = []
        for event in events:
            if event.kind not in _HOLDABLE:
                changes.append(None)
                continue
            key = (event.kind, event.value)
            existing = held.get(key)
            if event.up:
                if existing is None or not _owns(existing, command):
                    raise WindowError(ErrorCode.ACCESS_DENIED, "Input release has no matching hold")
                del held[key]
                changes.append((key, None))
            else:
                if existing is not None or self._native.is_down(event):
                    raise WindowError(ErrorCode.ACCESS_DENIED, "Input is already held")
                held[key] = _Hold(command.owner, command.window, replace(event, up=True))
                changes.append((key, held[key]))
        verify()
        wait(0)
        accepted = (
            self._native.send(events)
            if self._guarded_send is None
            else self._guarded_send(command, events)
        )
        for change in changes[:accepted]:
            if change is not None:
                key, updated = change
                if updated is None:
                    del self._holds[key]
                else:
                    self._holds[key] = updated
        return accepted

    def _release(self, owner: InstanceId | None) -> None:
        owned = [
            (key, hold.release)
            for key, hold in reversed(self._holds.items())
            if owner is None or hold.owner == owner
        ]
        if owned:
            accepted = self._native.send(tuple(event for _, event in owned))
            for key, _ in owned[:accepted]:
                del self._holds[key]
            if accepted != len(owned):
                raise WindowError(ErrorCode.TARGET_UNAVAILABLE, "Windows rejected input cleanup")


def _owns(hold: _Hold, command: Input) -> bool:
    return hold.owner == command.owner and hold.window.window_id == command.window.window_id


def _cancelled() -> WindowError:
    return WindowError(ErrorCode.CANCELLED, "Physical input has been stopped")

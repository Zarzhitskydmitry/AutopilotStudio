"""Cooperative timers and project-scoped data for managed Python scripts."""

import math
import time
from collections.abc import Iterator
from dataclasses import dataclass
from threading import TIMEOUT_MAX, Event
from typing import cast

from . import ipc
from ._script_worker import checkpoint, project_request
from .contracts import ErrorCode, RunError

_POLL = 0.05


@dataclass(frozen=True, slots=True)
class Entry:
    revision: int
    value: ipc.JsonValue


@dataclass(frozen=True, slots=True)
class ProjectEvent:
    sequence: int
    topic: str
    value: ipc.JsonValue


def _deadline(seconds: float) -> float:
    if isinstance(seconds, bool) or not 0 <= seconds <= TIMEOUT_MAX or not math.isfinite(seconds):
        raise ValueError("Expected finite nonnegative seconds within the platform limit")
    return time.monotonic() + seconds


def _check(cancel: Event | None) -> None:
    checkpoint(managed_only=False)
    if cancel is not None and cancel.is_set():
        raise RunError(ErrorCode.CANCELLED, "Project wait cancelled")


def _intervals(deadline: float, cancel: Event | None) -> Iterator[float]:
    while True:
        _check(cancel)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        yield min(remaining, _POLL)


def _delay(interval: float, cancel: Event | None) -> None:
    if cancel is None:
        time.sleep(interval)
    else:
        cancel.wait(interval)


def sleep(seconds: float, *, cancel: Event | None = None) -> None:
    """Wait for a monotonic timer, cooperating with stop and explicit cancellation."""
    for interval in _intervals(_deadline(seconds), cancel):
        _delay(interval, cancel)


async def sleep_async(seconds: float, *, cancel: Event | None = None) -> None:
    """Wait for a timer without blocking the asyncio loop between checks."""
    from asyncio import sleep as async_delay

    for interval in _intervals(_deadline(seconds), cancel):
        await async_delay(interval)


@dataclass(frozen=True, slots=True)
class ProjectChannel:
    """An explicitly granted namespace of the current script's project."""

    namespace: str

    def _call(self, command: str, **fields: ipc.JsonValue) -> ipc.JsonObject:
        return project_request(command, {"namespace": self.namespace, **fields})

    def read(self, key: str) -> Entry | None:
        result = self._call("read", key=key)
        return Entry(cast(int, result["revision"]), result["value"]) if result else None

    def compare_exchange(self, key: str, revision: int | None, value: ipc.JsonValue) -> int | None:
        """Replace an observed revision (or create if absent). Return None on conflict."""
        result = self._call("write", key=key, revision=revision, value=value)
        return cast(int | None, result.get("revision"))

    def delete(self, key: str, revision: int) -> bool:
        return cast(bool, self._call("delete", key=key, revision=revision)["deleted"])

    def publish(self, topic: str, value: ipc.JsonValue) -> int:
        return cast(int, self._call("publish", topic=topic, value=value)["sequence"])

    def cursor(self) -> int:
        """Return the latest event sequence so a subscriber can wait for future events."""
        return cast(int, self._call("cursor")["sequence"])

    def _event(self, after: int) -> ProjectEvent | None:
        result = self._call("event", after=after)
        if not result:
            return None
        return ProjectEvent(
            cast(int, result["sequence"]), cast(str, result["topic"]), result["value"]
        )

    def wait_event(
        self, after: int, *, timeout: float, cancel: Event | None = None
    ) -> ProjectEvent | None:
        """Return the next retained event, or None when the deadline expires."""
        deadline = _deadline(timeout)
        _check(cancel)
        if (event := self._event(after)) is not None:
            return event
        for interval in _intervals(deadline, cancel):
            _delay(interval, cancel)
            _check(cancel)
            if (event := self._event(after)) is not None:
                return event
        return None

    async def wait_event_async(
        self, after: int, *, timeout: float, cancel: Event | None = None
    ) -> ProjectEvent | None:
        """Wait for events with asyncio cancellation and cooperative script control."""
        from asyncio import sleep as async_delay

        deadline = _deadline(timeout)
        _check(cancel)
        if (event := self._event(after)) is not None:
            return event
        for interval in _intervals(deadline, cancel):
            await async_delay(interval)
            _check(cancel)
            if (event := self._event(after)) is not None:
                return event
        return None

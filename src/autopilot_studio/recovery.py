"""Bounded recovery for explicit, synchronous automation steps."""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from threading import Event
from time import monotonic

from ._script_worker import request
from .contracts import ErrorCode, RunError
from .ipc import JsonObject
from .project import _check, _deadline, sleep


class ErrorPolicy(StrEnum):
    STOP = "stop"
    PAUSE = "pause"
    RETRY = "retry"
    SKIP = "skip"
    RESTART = "restart"
    FALLBACK = "fallback"
    CUSTOM = "custom"


@dataclass(frozen=True, slots=True)
class StepContext:
    state: JsonObject
    _deadline: float
    _cancel: Event | None

    def remaining(self) -> float:
        """Check cancellation and return the time available for a blocking operation."""
        _check(self._cancel)
        remaining = self._deadline - monotonic()
        if remaining <= 0:
            raise RunError(ErrorCode.EXECUTION_TIMEOUT, "Recovery deadline expired")
        return remaining

    def sleep(self, seconds: float) -> None:
        """Wait within the step's deadline, checking runner stop and explicit cancellation."""
        delay = _deadline(seconds) - monotonic()
        sleep(min(max(0, delay), self.remaining()), cancel=self._cancel)
        self.remaining()


@dataclass(frozen=True, slots=True)
class RecoveryStep:
    action: Callable[[StepContext], None]
    policy: ErrorPolicy = ErrorPolicy.STOP
    timeout: float = 5
    checkpoint: bool = False
    replay_safe: bool = False
    verify_repeat: Callable[[StepContext], bool] | None = None
    fallback: Callable[[StepContext], None] | None = None
    custom: Callable[[StepContext, Exception], ErrorPolicy] | None = None

    def __post_init__(self) -> None:
        _deadline(self.timeout)
        if self.timeout == 0:
            raise ValueError("Step timeout must be positive")
        if not isinstance(self.policy, ErrorPolicy):
            raise ValueError("Expected an ErrorPolicy")
        if type(self.replay_safe) is not bool:
            raise ValueError("Replay safety must be explicit")
        if self.policy is ErrorPolicy.FALLBACK and self.fallback is None:
            raise ValueError("Fallback requires a callback")
        if self.policy is ErrorPolicy.CUSTOM and self.custom is None:
            raise ValueError("Custom requires a policy callback")


def _snapshot(state: JsonObject) -> JsonObject:
    # Round-trip JSON to detach nested values from callbacks and reject nonportable state.
    restored: JsonObject = json.loads(json.dumps(state, allow_nan=False))
    return restored


def run_steps(
    steps: Sequence[RecoveryStep],
    *,
    state: JsonObject | None = None,
    timeout: float = 30,
    max_recoveries: int = 3,
    cancel: Event | None = None,
) -> JsonObject:
    """Run steps and restore the latest explicit checkpoint on Restart."""
    deadline = _deadline(timeout)
    if timeout == 0 or type(max_recoveries) is not int or max_recoveries < 0:
        raise ValueError("Expected a positive timeout and nonnegative recovery limit")
    steps = tuple(steps)
    saved = _snapshot({} if state is None else state)
    current = _snapshot(saved)
    index = resume_at = recoveries = 0
    attempted: set[int] = set()
    while index < len(steps):
        step = steps[index]
        before = _snapshot(current)
        context = StepContext(current, min(deadline, monotonic() + step.timeout), cancel)
        context.remaining()
        if index in attempted:
            _verify_repeat(step, context)
        attempted.add(index)
        try:
            step.action(context)
            context.remaining()
        except Exception as error:
            if isinstance(error, RunError) and error.code is ErrorCode.CANCELLED:
                raise
            current = before
            handling = StepContext(current, min(deadline, monotonic() + step.timeout), cancel)
            handling.remaining()
            policy = step.policy
            if policy is ErrorPolicy.STOP or recoveries >= max_recoveries:
                raise
            if policy is ErrorPolicy.CUSTOM:
                assert step.custom is not None
                policy = step.custom(handling, error)
                handling.remaining()
                if not isinstance(policy, ErrorPolicy) or policy is ErrorPolicy.CUSTOM:
                    raise ValueError("Custom must return a concrete ErrorPolicy") from error
            if policy is ErrorPolicy.STOP:
                raise
            recoveries += 1
            if policy is ErrorPolicy.RESTART:
                current, index = _snapshot(saved), resume_at
                continue
            if policy is ErrorPolicy.PAUSE:
                request(
                    "recovery.pause",
                    {"timeout": StepContext(current, deadline, cancel).remaining()},
                    pause_cancel=cancel,
                )
                continue
            if policy is ErrorPolicy.RETRY:
                continue
            if policy is ErrorPolicy.SKIP:
                index += 1
                continue
            if step.fallback is None:
                raise ValueError("Fallback requires a callback") from error
            _verify_repeat(step, handling)
            step.fallback(handling)
            handling.remaining()
        if step.checkpoint:
            saved, resume_at = _snapshot(current), index + 1
        index += 1
    StepContext(current, deadline, cancel).remaining()
    return _snapshot(current)


def _verify_repeat(step: RecoveryStep, context: StepContext) -> None:
    permitted = step.replay_safe
    if step.verify_repeat is not None:
        permitted = step.verify_repeat(context) is True
    context.remaining()
    if not permitted:
        raise RunError(ErrorCode.ACCESS_DENIED, "Step replay requires a safe state check")

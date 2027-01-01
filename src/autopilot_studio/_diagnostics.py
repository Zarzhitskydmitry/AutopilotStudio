"""Bounded debugger snapshots and function timings inside a script worker."""

import cProfile
import math
import re
import sys
from collections.abc import Callable, Iterable
from itertools import islice
from types import CodeType, FrameType, TracebackType
from typing import TYPE_CHECKING

from .contracts import ErrorCode, RunError
from .ipc import JsonObject, JsonValue

if TYPE_CHECKING:
    from _typeshed import TraceFunction

STEPS = ("continue", "into", "over", "out")
_MASK = "•••"
_SENSITIVE = re.compile(r"password|passwd|secret|token|key|credential|auth|cookie|pin|otp", re.I)


def diagnostic_options(mode: JsonValue, lines: JsonValue) -> tuple[str, tuple[int, ...]]:
    if (
        not isinstance(mode, str)
        or mode not in ("run", "debug", "profile")
        or not isinstance(lines, list)
        or len(lines) > 256
        or (mode != "debug" and lines)
        or any(type(line) is not int or not 1 <= line <= 1_000_000 for line in lines)
    ):
        raise RunError(ErrorCode.INVALID_REQUEST, "Invalid diagnostic options")
    return mode, tuple(sorted({line for line in lines if type(line) is int}))


def preview_value(name: str, value: object, secrets: frozenset[str] = frozenset()) -> str:
    if _SENSITIVE.search(name):
        return _MASK
    if (
        value is None
        or type(value) is bool
        or (type(value) is int and value.bit_length() <= 64)
        or (type(value) is float and math.isfinite(value))
    ):
        preview = str(value)
        if preview not in secrets:
            return preview
    return _MASK


def _label(name: str, secrets: frozenset[str]) -> str:
    return (
        name
        if (name.isidentifier() or name == "<module>") and len(name) <= 64 and name not in secrets
        else _MASK
    )


class ScriptDebugger:
    def __init__(
        self,
        filename: str,
        lines: tuple[int, ...],
        secrets: Iterable[str],
        pause: Callable[[JsonObject], JsonObject],
    ) -> None:
        self.filename = filename
        self.lines = frozenset(lines)
        self.secrets = frozenset(secret for secret in secrets if secret)
        self.pause = pause
        self.step = "continue"
        self.depth = 0

    def _frame(self, frame: FrameType, line: int) -> JsonObject:
        variables: list[JsonValue] = [
            {"name": _label(name, self.secrets), "value": preview_value(name, value, self.secrets)}
            for name, value in islice(frame.f_locals.items(), 48)
            if type(name) is str and not name.startswith("__")
        ]
        return {
            "function": _label(frame.f_code.co_name, self.secrets),
            "line": line,
            "variables": variables,
        }

    def failure(self, trace: TracebackType | None) -> JsonObject:
        frames: list[JsonValue] = []
        while trace is not None:
            if trace.tb_frame.f_code.co_filename == self.filename:
                frames.append(self._frame(trace.tb_frame, trace.tb_lineno))
                if len(frames) > 16:
                    frames.pop(0)
            trace = trace.tb_next
        return {"frames": list(reversed(frames))}

    def trace(self, frame: FrameType, event: str, arg: object) -> TraceFunction | None:
        if frame.f_code.co_filename != self.filename:
            return None
        if event != "line":
            return self.trace
        if self.step == "continue" and frame.f_lineno not in self.lines:
            return self.trace
        stack: list[FrameType] = []
        cursor: FrameType | None = frame
        while cursor is not None:
            if cursor.f_code.co_filename == self.filename:
                stack.append(cursor)
            cursor = cursor.f_back
        depth = len(stack)
        stepping = (
            self.step == "into"
            or (self.step == "over" and depth <= self.depth)
            or (self.step == "out" and depth < self.depth)
        )
        if stepping or frame.f_lineno in self.lines:
            reply = self.pause(
                {"frames": [self._frame(item, item.f_lineno) for item in stack[:16]]}
            )
            step = reply.get("step")
            self.step = step if isinstance(step, str) and step in STEPS else "continue"
            self.depth = depth
        return self.trace

    def run(self, execute: Callable[[], object]) -> None:
        previous = sys.gettrace()
        sys.settrace(self.trace)
        try:
            execute()
        finally:
            sys.settrace(previous)


def profile_report(profile: cProfile.Profile, filename: str, secrets: Iterable[str]) -> JsonObject:
    hidden = frozenset(secret for secret in secrets if secret)
    rows: list[JsonValue] = []
    for row in sorted(profile.getstats(), key=lambda entry: entry.totaltime, reverse=True):
        code = row.code
        if isinstance(code, CodeType) and code.co_filename == filename:
            rows.append(
                {
                    "function": _label(code.co_name, hidden),
                    "line": code.co_firstlineno,
                    "calls": row.callcount,
                    "self_ms": round(row.inlinetime * 1000, 3),
                    "total_ms": round(row.totaltime * 1000, 3),
                }
            )
            if len(rows) == 128:
                break
    return {"functions": rows}

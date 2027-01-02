"""Bounded debugger snapshots and function timings inside a script worker."""

import cProfile
import math
import re
import sys
from collections.abc import Callable, Iterable
from itertools import islice
from pathlib import Path
from types import CodeType, FrameType
from typing import TYPE_CHECKING

from .contracts import ErrorCode, RunError
from .ipc import JsonObject, JsonValue
from .windows import WindowError

if TYPE_CHECKING:
    from _typeshed import TraceFunction

STEPS = ("continue", "into", "over", "out")
_MASK = "•••"
_SENSITIVE = re.compile(r"password|passwd|secret|token|key|credential|auth|cookie|pin|otp", re.I)
_ERROR_SOURCES = {
    str(Path(__file__).with_name(name)): source
    for name, source in (
        ("ocr.py", "ocr"),
        ("windows.py", "window"),
        ("desktop.py", "window"),
    )
}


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


def _frame(frame: FrameType, line: int, secrets: frozenset[str]) -> JsonObject:
    variables: list[JsonValue] = [
        {"name": _label(name, secrets), "value": preview_value(name, value, secrets)}
        for name, value in islice(frame.f_locals.items(), 48)
        if type(name) is str and not name.startswith("__")
    ]
    return {"function": _label(frame.f_code.co_name, secrets), "line": line, "variables": variables}


def failure_snapshot(filename: str, error: BaseException, secrets: Iterable[str]) -> JsonObject:
    hidden = frozenset(secret for secret in secrets if secret)
    frames: list[JsonValue] = []
    source = "script"
    trace = error.__traceback__
    while trace is not None:
        path = trace.tb_frame.f_code.co_filename
        if path == filename:
            frames.append(_frame(trace.tb_frame, trace.tb_lineno, hidden))
            if len(frames) > 16:
                frames.pop(0)
        elif path in _ERROR_SOURCES:
            source = _ERROR_SOURCES[path]
        trace = trace.tb_next
    name = _label(type(error).__name__, hidden)
    code = error.code if isinstance(error, (RunError, WindowError)) else None
    return {
        "frames": list(reversed(frames)),
        "source": source,
        "exception": "ScriptError" if name == _MASK else name,
        "code": code.value if isinstance(code, ErrorCode) else None,
    }


def redact_output(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret in text:
            text = text.replace(secret, _MASK)
    return text


def output_secrets(environment: Iterable[tuple[str, str]]) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                part
                for name, value in environment
                if _SENSITIVE.search(name)
                for part in value.splitlines()
                if part
            },
            key=len,
            reverse=True,
        )
    )


def failure_fields(value: JsonValue) -> JsonObject:
    if not isinstance(value, dict):
        return {}
    name, source, code = value.get("exception"), value.get("source"), value.get("code")
    frames: list[JsonValue] = []
    rows = value.get("frames")
    if isinstance(rows, list):
        for row in rows[:16]:
            if not isinstance(row, dict):
                continue
            function, line, entries = row.get("function"), row.get("line"), row.get("variables")
            if not isinstance(function, str) or type(line) is not int or not 1 <= line <= 1_000_000:
                continue
            variables: list[JsonValue] = []
            if isinstance(entries, list):
                for entry in entries[:48]:
                    if not isinstance(entry, dict) or not isinstance(key := entry.get("name"), str):
                        continue
                    preview = entry.get("value")
                    allowed = (
                        isinstance(preview, str)
                        and len(preview) <= 32
                        and (
                            preview in ("None", "True", "False")
                            or re.fullmatch(r"[-+0-9.e]+", preview)
                        )
                    )
                    variables.append(
                        {
                            "name": _label(key, frozenset()),
                            "value": preview if allowed and not _SENSITIVE.search(key) else _MASK,
                        }
                    )
            frames.append(
                {"function": _label(function, frozenset()), "line": line, "variables": variables}
            )
    return {
        "frames": frames,
        "exception": _label(name, frozenset()) if isinstance(name, str) else _MASK,
        "source": source if source in ("ocr", "window") else "script",
        "code": code if isinstance(code, str) and code in ErrorCode else None,
    }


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
                {"frames": [_frame(item, item.f_lineno, self.secrets) for item in stack[:16]]}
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

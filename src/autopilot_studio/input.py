"""Window-checked keyboard and mouse input."""

import math
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import partial
from time import sleep
from typing import Protocol

from .contracts import (
    CoordinateOrigin,
    CoordinateSpace,
    Drag,
    ErrorCode,
    Input,
    InputAction,
    InputMode,
    KeyChord,
    KeyPress,
    KeySequence,
    MouseButton,
    MouseMove,
    Point,
    Press,
    Scroll,
    TextInput,
    Window,
)
from .windows import WindowError, WindowManager, WindowState

_SCREEN = CoordinateSpace(CoordinateOrigin.SCREEN)
_KEYS = {
    "BACKSPACE": 8,
    "TAB": 9,
    "ENTER": 13,
    "SHIFT": 16,
    "CTRL": 17,
    "ALT": 18,
    "ESC": 27,
    "SPACE": 32,
    "PAGEUP": 33,
    "PAGEDOWN": 34,
    "END": 35,
    "HOME": 36,
    "LEFT": 37,
    "UP": 38,
    "RIGHT": 39,
    "DOWN": 40,
    "INSERT": 45,
    "DELETE": 46,
    **{f"F{index}": 111 + index for index in range(1, 25)},
}


class EventKind(StrEnum):
    KEY = "key"
    UNICODE = "unicode"
    BUTTON = "button"
    MOVE = "move"
    WHEEL = "wheel"
    HWHEEL = "hwheel"


@dataclass(frozen=True, slots=True)
class InputEvent:
    kind: EventKind
    value: int = 0
    up: bool = False
    point: Point | None = None


@dataclass(frozen=True, slots=True)
class _Step:
    events: tuple[InputEvent, ...]
    point: Point | None = None
    delay: float = 0.0


class ActiveInputAdapter(Protocol):
    def foreground(self) -> int | None: ...
    def hit(self, point: Point) -> int | None: ...
    def cursor(self) -> Point: ...
    def send(self, events: tuple[InputEvent, ...]) -> int: ...
    def is_down(self, event: InputEvent) -> bool: ...


class BackgroundInputAdapter(Protocol):
    """An application-specific adapter with an explicit target capability check."""

    def supports(self, command: Input) -> bool: ...
    def execute(self, command: Input) -> None: ...


class InputController:
    def __init__(
        self,
        windows: WindowManager,
        active: ActiveInputAdapter | None = None,
        background: BackgroundInputAdapter | None = None,
    ) -> None:
        if active is None:
            if sys.platform != "win32":
                raise WindowError(ErrorCode.UNSUPPORTED, "Physical input requires Windows")
            from ._input_win32 import Win32Input

            active = Win32Input()
        self._windows = windows
        self._active = active
        self._background = background

    def execute(self, command: Input) -> None:
        if command.mode is InputMode.BACKGROUND:
            self._check_frame(command)
            self._windows.inspect(command.window, refresh_title=False)
            if self._background is None or not self._background.supports(command):
                raise WindowError(ErrorCode.UNSUPPORTED, "Background input unsupported for target")
            self._background.execute(command)
            return
        pending: dict[tuple[EventKind, int], InputEvent] = {}

        def send(events: tuple[InputEvent, ...], verify: Callable[[], None]) -> int:
            verify()
            sent = self._active.send(events)
            for event in events[:sent]:
                if event.kind in (EventKind.KEY, EventKind.BUTTON, EventKind.UNICODE):
                    key = (event.kind, event.value)
                    if event.up:
                        pending.pop(key, None)
                    else:
                        pending[key] = replace(event, up=True)
            return sent

        try:
            self._execute_active(command, send, sleep)
        except BaseException:
            releases = tuple(reversed(tuple(pending.values())))
            if releases and self._active.send(releases) != len(releases):
                raise WindowError(ErrorCode.TARGET_UNAVAILABLE, "Windows rejected input cleanup")
            raise

    @staticmethod
    def _check_frame(command: Input) -> None:
        if command.frame is not None:
            raise WindowError(ErrorCode.STALE_FRAME, "Frame geometry cannot be verified yet")

    def _execute_active(
        self,
        command: Input,
        send: Callable[[tuple[InputEvent, ...], Callable[[], None]], int],
        wait: Callable[[float], None],
    ) -> None:
        self._check_frame(command)
        if command.mode is not InputMode.ACTIVE:
            raise _invalid("Unknown input mode")
        window = command.window
        baseline = self._windows.inspect(window, refresh_title=False)

        def verify(point: Point | None) -> None:
            details = self._windows.inspect(window, refresh_title=False)
            if (
                details.state in (WindowState.HIDDEN, WindowState.MINIMIZED)
                or self._active.foreground() != window.handle
                or details.bounds != baseline.bounds
                or details.client_screen_bounds != baseline.client_screen_bounds
                or details.window.dpi != baseline.window.dpi
                or (point is not None and self._active.hit(point) != window.handle)
            ):
                raise WindowError(ErrorCode.TARGET_UNAVAILABLE, "Target focus or geometry changed")

        for step in self._plan(window, command.action):
            if send(step.events, partial(verify, step.point)) != len(step.events):
                raise WindowError(
                    ErrorCode.TARGET_UNAVAILABLE, "Windows rejected some input events"
                )
            if step.delay:
                wait(step.delay)

    def _plan(self, window: Window, action: InputAction) -> tuple[_Step, ...]:
        if isinstance(action, (KeyPress, KeyChord, KeySequence)):
            return _keyboard(action)
        if isinstance(action, TextInput):
            try:
                data = action.text.encode("utf-16-le")
            except UnicodeEncodeError as error:
                raise _invalid("Invalid Unicode text") from error
            if not 0 < len(data) <= 8192:
                raise _invalid("Expected 1 to 4096 UTF-16 code units")
            return (
                _Step(
                    tuple(
                        InputEvent(EventKind.UNICODE, int.from_bytes(data[i : i + 2], "little"), up)
                        for i in range(0, len(data), 2)
                        for up in (False, True)
                    )
                ),
            )
        if isinstance(action, Drag):
            start = self._windows.convert_point(window, action.start, _SCREEN)
            end = self._windows.convert_point(window, action.end, _SCREEN)
            button = _button(action.button)
            return (
                _Step((_move(start), button), start),
                *_movement(start, end, action.duration),
                _Step((replace(button, up=True),), end),
            )
        point = self._windows.convert_point(window, action.point, _SCREEN)
        if isinstance(action, MouseMove):
            start = self._active.cursor() if action.duration else point
            return _movement(start, point, action.duration)
        if isinstance(action, Scroll):
            if not -(1 << 31) <= action.delta < (1 << 31) or not action.delta:
                raise _invalid("Expected nonzero signed wheel delta")
            kind = EventKind.HWHEEL if action.horizontal else EventKind.WHEEL
            return (_Step((_move(point), InputEvent(kind, action.delta)), point),)

        button = _button(action.button)
        if action.count not in (1, 2) or (action.count == 2 and action.press is not Press.TAP):
            raise _invalid("Expected a single or double click")
        _duration(action.interval)
        steps = _press((button,), action.press, action.hold, point)
        if action.count == 1:
            return steps
        return (*steps[:-1], replace(steps[-1], delay=action.interval), *steps)


def _keyboard(action: KeyPress | KeyChord | KeySequence) -> tuple[_Step, ...]:
    if isinstance(action, KeySequence):
        _duration(action.interval)
        if not 0 < len(action.keys) <= 256:
            raise _invalid("Expected 1 to 256 keyboard actions")
        steps: list[_Step] = []
        for index, key in enumerate(action.keys):
            current = _keyboard(key)
            steps.extend(current[:-1])
            steps.append(
                replace(current[-1], delay=action.interval if index + 1 < len(action.keys) else 0)
            )
        return tuple(steps)
    if isinstance(action, KeyPress):
        return _press((_key(action.key),), action.press, action.hold)
    keys = tuple(_key(name) for name in action.keys)
    if not 0 < len(keys) <= 16 or len(set(keys)) != len(keys):
        raise _invalid("Expected 1 to 16 distinct chord keys")
    return _press(keys, Press.TAP, action.hold)


def _key(name: str) -> InputEvent:
    name = name.upper()
    value = ord(name) if len(name) == 1 and name.isascii() and name.isalnum() else _KEYS.get(name)
    if value is None:
        raise _invalid(f"Unknown key {name!r}")
    return InputEvent(EventKind.KEY, value)


def _button(button: MouseButton) -> InputEvent:
    return InputEvent(
        EventKind.BUTTON,
        {
            MouseButton.LEFT: 1,
            MouseButton.RIGHT: 2,
            MouseButton.MIDDLE: 4,
        }[button],
    )


def _press(
    downs: tuple[InputEvent, ...],
    press: Press,
    hold: float,
    point: Point | None = None,
) -> tuple[_Step, ...]:
    _duration(hold)
    start = () if point is None else (_move(point),)
    ups = tuple(replace(event, up=True) for event in reversed(downs))
    if press is Press.TAP:
        if hold:
            return (_Step(start + downs, point, hold), _Step(start + ups, point))
        return (_Step(start + downs + ups, point),)
    if press not in (Press.DOWN, Press.UP) or hold:
        raise _invalid("A timed hold requires TAP")
    return (_Step(start + (downs if press is Press.DOWN else ups), point),)


def _movement(start: Point, end: Point, duration: float) -> tuple[_Step, ...]:
    _duration(duration)
    intervals = max(1, math.ceil(duration * 60))
    steps = []
    for step in range(1, intervals + 1):
        point = Point(
            round(start.x + (end.x - start.x) * step / intervals),
            round(start.y + (end.y - start.y) * step / intervals),
            _SCREEN,
        )
        steps.append(_Step((_move(point),), point, duration / intervals))
    return tuple(steps)


def _move(point: Point) -> InputEvent:
    return InputEvent(EventKind.MOVE, point=point)


def _duration(value: float) -> None:
    if not 0 <= value <= 30:
        raise _invalid("Expected a delay between 0 and 30 seconds")


def _invalid(message: str) -> WindowError:
    return WindowError(ErrorCode.INVALID_REQUEST, message)

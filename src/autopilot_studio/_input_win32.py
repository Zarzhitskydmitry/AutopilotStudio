"""Physical Win32 input. Callers verify the window before submitting each batch."""

import ctypes as c
from ctypes import wintypes as w

from ._win32 import _ancestor, _api, _cursor, _failure, _from_point, _user
from .contracts import CoordinateOrigin, CoordinateSpace, ErrorCode, Point
from .input import EventKind, InputEvent
from .windows import WindowError

_SCREEN = CoordinateSpace(CoordinateOrigin.SCREEN)
_MOUSE_BUTTONS = {1: (0x0002, 0x0004), 2: (0x0008, 0x0010), 4: (0x0020, 0x0040)}


class _Mouse(c.Structure):
    _fields_ = [
        ("dx", w.LONG),
        ("dy", w.LONG),
        ("mouseData", w.DWORD),
        ("dwFlags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", w.WPARAM),
    ]


class _Keyboard(c.Structure):
    _fields_ = [
        ("wVk", w.WORD),
        ("wScan", w.WORD),
        ("dwFlags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", w.WPARAM),
    ]


class _Payload(c.Union):
    _fields_ = [("mouse", _Mouse), ("keyboard", _Keyboard)]


class _Input(c.Structure):
    _fields_ = [("type", w.DWORD), ("payload", _Payload)]


_foreground = _api(_user, "GetForegroundWindow", w.HWND)
_key_state = _api(_user, "GetAsyncKeyState", c.c_short, c.c_int)
_metrics = _api(_user, "GetSystemMetrics", c.c_int, c.c_int)
_send = _api(_user, "SendInput", w.UINT, w.UINT, c.POINTER(_Input), c.c_int)


class Win32Input:
    def foreground(self) -> int | None:
        handle = _foreground()
        return int(handle) if handle else None

    def hit(self, point: Point) -> int | None:
        handle = _from_point(w.POINT(point.x, point.y))
        root = _ancestor(handle, 2) if handle else None  # GA_ROOT
        return int(root) if root else None

    def cursor(self) -> Point:
        point = w.POINT()
        if not _cursor(c.byref(point)):
            raise _failure("Reading the cursor position")
        return Point(point.x, point.y, _SCREEN)

    def send(self, events: tuple[InputEvent, ...]) -> int:
        native = (_Input * len(events))(*(_encode(event) for event in events))
        return int(_send(len(events), native, c.sizeof(_Input)))

    def is_down(self, event: InputEvent) -> bool:
        return event.kind is not EventKind.UNICODE and bool(_key_state(event.value) & 0x8000)


def _encode(event: InputEvent) -> _Input:
    if event.kind in (EventKind.KEY, EventKind.UNICODE):
        flags = 0x0002 if event.up else 0
        if event.kind is EventKind.UNICODE:
            keyboard = _Keyboard(0, event.value, flags | 0x0004)
        else:
            extended = 33 <= event.value <= 40 or event.value in (45, 46)
            keyboard = _Keyboard(event.value, 0, flags | int(extended))
        return _Input(1, _Payload(keyboard=keyboard))
    if event.kind is EventKind.MOVE:
        point = event.point
        assert point is not None
        x, y, width, height = (int(_metrics(index)) for index in (76, 77, 78, 79))
        if not (x <= point.x < x + width and y <= point.y < y + height):
            raise WindowError(ErrorCode.INVALID_REQUEST, "Point outside the virtual desktop")
        dx = ((point.x - x) * 65536 + 32768) // width
        dy = ((point.y - y) * 65536 + 32768) // height
        mouse = _Mouse(dx, dy, 0, 0xC001)  # MOVE | ABSOLUTE | VIRTUALDESK
    elif event.kind is EventKind.BUTTON:
        mouse = _Mouse(0, 0, 0, _MOUSE_BUTTONS[event.value][event.up])
    else:
        flag = 0x1000 if event.kind is EventKind.HWHEEL else 0x0800
        mouse = _Mouse(0, 0, event.value, flag)
    return _Input(0, _Payload(mouse=mouse))

"""Typed client for the dispatcher-owned desktop resources of a managed run."""

from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import UUID

from . import ipc
from ._script_worker import request
from .contracts import (
    Click,
    CoordinateOrigin,
    CoordinateSpace,
    Drag,
    InputAction,
    KeyChord,
    KeyPress,
    KeySequence,
    MouseButton,
    MouseMove,
    Point,
    Press,
    Scroll,
    TextInput,
)


@dataclass(frozen=True, slots=True)
class DesktopWindow:
    id: UUID


@dataclass(frozen=True, slots=True)
class DesktopFrame:
    id: UUID
    width: int
    height: int
    source: str


def _point_data(point: Point, target: UUID | None) -> ipc.JsonValue:
    if (
        target is not None
        and point.space.origin is not CoordinateOrigin.SCREEN
        and point.space.reference != target
    ):
        raise ValueError("Coordinates belong to another desktop capability")
    return [point.x, point.y, point.space.origin.value]


def _action_data(action: InputAction, target: UUID | None = None) -> ipc.JsonValue:
    match action:
        case KeyPress(key, press, hold):
            return ["key", key, press.value, hold]
        case KeyChord(keys, hold):
            return ["chord", list(keys), hold]
        case KeySequence(keys, interval):
            return ["sequence", [_action_data(key, target) for key in keys], interval]
        case TextInput(text):
            return ["text", text]
        case Click(point, button, press, count, hold, interval):
            return [
                "click",
                _point_data(point, target),
                button.value,
                press.value,
                count,
                hold,
                interval,
            ]
        case MouseMove(point, duration):
            return ["move", _point_data(point, target), duration]
        case Drag(start, end, button, duration):
            return [
                "drag",
                _point_data(start, target),
                _point_data(end, target),
                button.value,
                duration,
            ]
        case Scroll(point, delta, horizontal):
            return ["scroll", _point_data(point, target), delta, horizontal]
    raise ValueError("Invalid input action")


def _number(value: ipc.JsonValue) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 60:
        raise ValueError("Expected a time between 0 and 60 seconds")
    return value


def _decode_action(data: ipc.JsonValue, window: UUID, *, sequence: bool = True) -> InputAction:
    def point(value: ipc.JsonValue) -> Point:
        match value:
            case [int(x), int(y), str(origin)] if (
                type(x) is int and type(y) is int and abs(x) < 2**31 and abs(y) < 2**31
            ):
                system = CoordinateOrigin(origin)
                if system is CoordinateOrigin.FRAME:
                    raise ValueError("Expected desktop, window or client coordinates")
                return Point(
                    x,
                    y,
                    CoordinateSpace(system, None if system is CoordinateOrigin.SCREEN else window),
                )
        raise ValueError("Invalid coordinates")

    match data:
        case ["key", str(key), str(press), hold]:
            return KeyPress(key, Press(press), _number(hold))
        case ["chord", list(names), hold] if all(isinstance(key, str) for key in names):
            return KeyChord(tuple(cast(list[str], names)), _number(hold))
        case ["sequence", list(items), interval] if sequence and len(items) <= 128:
            keys = tuple(_decode_action(item, window, sequence=False) for item in items)
            if all(isinstance(key, (KeyPress, KeyChord)) for key in keys):
                return KeySequence(cast(tuple[KeyPress | KeyChord, ...], keys), _number(interval))
        case ["text", str(value)]:
            return TextInput(value)
        case ["click", at, str(button), str(press), int(count), hold, interval] if (
            type(count) is int
        ):
            return Click(
                point(at),
                MouseButton(button),
                Press(press),
                count,
                _number(hold),
                _number(interval),
            )
        case ["move", at, duration]:
            return MouseMove(point(at), _number(duration))
        case ["drag", start, end, str(button), duration]:
            return Drag(point(start), point(end), MouseButton(button), _number(duration))
        case ["scroll", at, int(delta), bool(horizontal)] if type(delta) is int:
            return Scroll(point(at), delta, horizontal)
    raise ValueError("Invalid input action")


class ManagedDesktop:
    """Use only the explicitly granted windows of the current managed run."""

    def select(self, title: str, *, pid: int | None = None) -> DesktopWindow:
        result = request("desktop.select", {"title": title, "pid": pid})
        return DesktopWindow(UUID(cast(str, result["id"])))

    def send(self, window: DesktopWindow, action: InputAction, *, timeout: float = 5) -> None:
        request(
            "desktop.input",
            {"id": str(window.id), "action": _action_data(action, window.id), "timeout": timeout},
        )

    def capture(
        self,
        window: DesktopWindow,
        *,
        timeout: float = 5,
        area: tuple[int, int, int, int] | None = None,
    ) -> DesktopFrame:
        data: ipc.JsonObject = {"id": str(window.id), "timeout": timeout}
        if area is not None:
            data["area"] = [*area]
        result = request("desktop.capture", data)
        return DesktopFrame(
            UUID(cast(str, result["id"])),
            cast(int, result["width"]),
            cast(int, result["height"]),
            cast(str, result["source"]),
        )

    def release(self, frame: DesktopFrame) -> None:
        request("desktop.release", {"id": str(frame.id)})

    def export(self, frame: DesktopFrame, destination: Path) -> None:
        request("desktop.export", {"id": str(frame.id), "path": str(destination)})

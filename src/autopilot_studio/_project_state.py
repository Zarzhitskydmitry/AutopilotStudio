"""Project data owned by the dispatcher and accessed under the manager lock."""

import re
from collections import deque
from dataclasses import dataclass, field
from uuid import UUID

from . import ipc
from .contracts import ErrorCode, ProjectId, RunError

Grants = tuple[tuple[str, frozenset[str]], ...]

_ACTIONS = {
    "read": ("read", {"key"}),
    "write": ("write", {"key", "revision", "value"}),
    "delete": ("write", {"key", "revision"}),
    "publish": ("publish", {"topic", "value"}),
    "cursor": ("subscribe", set()),
    "event": ("subscribe", {"after"}),
}
_PERMISSIONS = {"read", "write", "publish", "subscribe"}


def _name(value: ipc.JsonValue) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[\w.-]{1,64}", value) is None:
        raise ValueError("Invalid project namespace, key or topic")
    return value


def parse_grants(value: ipc.JsonValue) -> Grants:
    if not isinstance(value, dict) or len(value) > 16:
        raise ValueError("Expected up to 16 project namespaces")
    grants = []
    for namespace, permissions in value.items():
        if (
            not isinstance(permissions, list)
            or not permissions
            or len(permissions) > len(_PERMISSIONS)
            or any(not isinstance(p, str) or p not in _PERMISSIONS for p in permissions)
        ):
            raise ValueError("Invalid project permissions")
        grants.append((_name(namespace), frozenset(str(p) for p in permissions)))
    return tuple(grants)


def _index(value: ipc.JsonValue, minimum: int) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError("Invalid version or event cursor")
    return value


def _check_value(value: ipc.JsonValue) -> None:
    if len(ipc.encode(ipc.Success(UUID(int=0), {"value": value}))) > 8192:
        raise RunError(ErrorCode.INVALID_REQUEST, "Project value exceeds the 8 KiB frame limit")


@dataclass(slots=True)
class _Space:
    values: dict[str, ipc.JsonObject] = field(default_factory=dict)
    events: deque[ipc.JsonObject] = field(default_factory=lambda: deque(maxlen=128))
    revision: int = 0
    sequence: int = 0


class ProjectState:
    def __init__(self) -> None:
        self._spaces: dict[tuple[ProjectId, str], _Space] = {}

    def call(
        self, project: ProjectId, grants: Grants, command: str, data: ipc.JsonObject
    ) -> ipc.JsonObject:
        if command not in _ACTIONS:
            raise ValueError("Unknown project command")
        action, fields = _ACTIONS[command]
        if data.keys() != fields | {"namespace"}:
            raise ValueError("Invalid project command fields")
        namespace = _name(data["namespace"])
        if action not in dict(grants).get(namespace, frozenset()):
            raise RunError(ErrorCode.ACCESS_DENIED, "Project namespace permission denied")
        address = project, namespace
        space = self._spaces.get(address)
        if command in ("read", "write", "delete"):
            key = _name(data["key"])
            entry = space.values.get(key) if space is not None else None
            if command == "read":
                return entry or {}
            expected = data["revision"]
            if expected is not None or command == "delete":
                _index(expected, 1)
            if command == "delete":
                if space is not None and entry is not None and entry["revision"] == expected:
                    del space.values[key]
                    return {"deleted": True}
                return {"deleted": False}
            if (entry["revision"] if entry is not None else None) != expected:
                return {}
            value = data["value"]
            _check_value(value)
            space = self._space(address)
            if entry is None and len(space.values) >= 128:
                raise RunError(ErrorCode.QUEUE_FULL, "Project namespace key limit reached")
            space.revision += 1
            space.values[key] = {"revision": space.revision, "value": value}
            return {"revision": space.revision}
        if command == "publish":
            topic, value = _name(data["topic"]), data["value"]
            _check_value(value)
            space = self._space(address)
            space.sequence += 1
            space.events.append({"sequence": space.sequence, "topic": topic, "value": value})
            return {"sequence": space.sequence}
        sequence = space.sequence if space is not None else 0
        if command == "cursor":
            return {"sequence": sequence}
        after = _index(data["after"], 0)
        if after == sequence:
            return {}
        if space is None or not sequence - len(space.events) <= after < sequence:
            raise RunError(ErrorCode.INVALID_REQUEST, "Event cursor is outside retained history")
        return space.events[after - sequence + len(space.events)]

    def _space(self, address: tuple[ProjectId, str]) -> _Space:
        if address not in self._spaces:
            if len(self._spaces) >= 64:
                raise RunError(ErrorCode.QUEUE_FULL, "Dispatcher project namespace limit reached")
            self._spaces[address] = _Space()
        return self._spaces[address]

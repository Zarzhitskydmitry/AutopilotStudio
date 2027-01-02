"""Versioned declarative plugin metadata and the JSON adapter contract."""

import json
import re
from collections.abc import Set
from dataclasses import dataclass
from enum import StrEnum
from ntpath import isreserved
from pathlib import Path
from typing import Protocol

from .contracts import ErrorCode, RunError
from .ipc import JsonObject, _finite_float, _invalid_constant, _unique_fields

PLUGIN_API_VERSION = "1.0.0"
NATIVE_ABI_VERSION = 1
MAX_JSON_BYTES = 256 * 1024
_PLUGIN_ID = re.compile(r"[a-z][a-z0-9._-]{0,63}")
_ENTRY_ID = re.compile(r"[a-z][a-z0-9_]{0,63}")
_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")


class ExtensionKind(StrEnum):
    FUNCTION = "function"
    CAPTURE = "capture"
    INPUT = "input"
    VISION = "vision"
    OCR = "ocr"
    AI = "ai"


class PluginAdapter(Protocol):
    def __call__(self, payload: JsonObject, /) -> JsonObject: ...


@dataclass(frozen=True, slots=True)
class PluginOperation:
    id: str
    kind: ExtensionKind
    title: str
    help: str


@dataclass(frozen=True, slots=True)
class PluginPanel:
    id: str
    title: str
    help: str
    operations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PluginManifest:
    id: str
    version: str
    runtime: str
    entry: str
    operations: tuple[PluginOperation, ...]
    panels: tuple[PluginPanel, ...]
    dependencies: tuple[tuple[str, str], ...] = ()

    def documentation(self) -> tuple[tuple[str, str], ...]:
        return (
            *(
                (f"{self.id}.{item.id}", f"{item.title}\n{item.kind}\n\n{item.help}")
                for item in self.operations
            ),
            *(
                (
                    f"{self.id} · {panel.title}",
                    f"{panel.help}\n\n"
                    + "\n".join(f"{self.id}.{operation}" for operation in panel.operations),
                )
                for panel in self.panels
            ),
        )


def json_bytes(data: JsonObject) -> bytes:
    if not isinstance(data, dict):
        raise ValueError("Plugin JSON must be an object")
    encoded = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(encoded) > MAX_JSON_BYTES:
        raise ValueError("Plugin JSON exceeds the message limit")
    return encoded


def json_object(encoded: bytes) -> JsonObject:
    if len(encoded) > MAX_JSON_BYTES:
        raise ValueError("Plugin JSON exceeds the message limit")
    value = json.loads(
        encoded.decode("utf-8"),
        object_pairs_hook=_unique_fields,
        parse_constant=_invalid_constant,
        parse_float=_finite_float,
    )
    if not isinstance(value, dict):
        raise ValueError("Plugin JSON must be an object")
    return value


def _record(
    value: object, required: Set[str], optional: Set[str] = frozenset()
) -> dict[str, object]:
    if not isinstance(value, dict) or not required <= value.keys() <= required | optional:
        raise ValueError("Invalid plugin metadata fields")
    return value


def _text(value: object, limit: int = 1024) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > limit
        or any(not char.isprintable() and char not in "\r\n\t" for char in value)
    ):
        raise ValueError("Invalid plugin metadata text")
    return value


def _identifier(value: object, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError("Invalid plugin identifier or version")
    return value


def _rows(value: object) -> list[object]:
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError("Invalid plugin metadata list")
    return value


def read_manifest(path: Path) -> PluginManifest:
    """Validate local metadata without importing the plugin or opening its binary."""
    with path.open("rb") as stream:
        raw = stream.read(65537)
    return parse_manifest(raw)


def parse_manifest(raw: bytes) -> PluginManifest:
    if len(raw) > 65536:
        raise ValueError("Plugin manifest exceeds 64 KiB")
    data = _record(
        json_object(raw),
        {"id", "version", "api", "runtime", "entry", "operations"},
        {"abi", "panels", "permissions", "dependencies"},
    )
    runtime = data["runtime"]
    if data["api"] != PLUGIN_API_VERSION or runtime not in ("python", "rust"):
        raise RunError(ErrorCode.UNSUPPORTED, "Incompatible plugin API or runtime")
    if runtime == "rust" and (
        type(data.get("abi")) is not int or data["abi"] != NATIVE_ABI_VERSION
    ):
        raise RunError(ErrorCode.UNSUPPORTED, "Incompatible native plugin ABI")
    if runtime == "python" and "abi" in data:
        raise ValueError("Python plugins do not declare a native ABI")
    if data.get("permissions", []) != []:
        raise RunError(
            ErrorCode.ACCESS_DENIED, "This plugin SDK only accepts empty permission requests"
        )
    entry = _text(data["entry"], 96)
    suffix = ".py" if runtime == "python" else ".dll"
    if (
        not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", entry)
        or isreserved(entry)
        or not entry.endswith(suffix)
    ):
        raise ValueError("Plugin entry must be an adjacent Python file or Rust DLL")
    operations = []
    for row in _rows(data["operations"]):
        record = _record(row, {"id", "kind", "title", "help"})
        kind = ExtensionKind(_text(record["kind"], 16))
        operations.append(
            PluginOperation(
                _identifier(record["id"], _ENTRY_ID),
                kind,
                _text(record["title"], 80),
                _text(record["help"]),
            )
        )
    ids = {operation.id for operation in operations}
    if not ids or len(ids) != len(operations):
        raise ValueError("Plugin operations must have unique identifiers")
    panels = []
    for row in _rows(data.get("panels", [])):
        record = _record(row, {"id", "title", "help", "operations"})
        references = tuple(_identifier(value, _ENTRY_ID) for value in _rows(record["operations"]))
        if not references or set(references) - ids or len(set(references)) != len(references):
            raise ValueError("Plugin panel must reference declared operations")
        panels.append(
            PluginPanel(
                _identifier(record["id"], _ENTRY_ID),
                _text(record["title"], 80),
                _text(record["help"]),
                references,
            )
        )
    if len({panel.id for panel in panels}) != len(panels):
        raise ValueError("Plugin panels must have unique identifiers")
    assert isinstance(runtime, str)
    plugin_id = _identifier(data["id"], _PLUGIN_ID)
    dependencies = []
    for row in _rows(data.get("dependencies", [])):
        record = _record(row, {"id", "version"})
        dependencies.append(
            (_identifier(record["id"], _PLUGIN_ID), _identifier(record["version"], _VERSION))
        )
    targets = {identifier for identifier, _ in dependencies}
    if plugin_id in targets or len(targets) != len(dependencies):
        raise ValueError("Plugin dependencies must have unique IDs and exclude the plugin itself")
    return PluginManifest(
        plugin_id,
        _identifier(data["version"], _VERSION),
        runtime,
        entry,
        tuple(operations),
        tuple(panels),
        tuple(dependencies),
    )

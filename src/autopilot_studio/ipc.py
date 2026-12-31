"""Version 1 of the local control protocol, independent of its transport."""

import json
import math
from dataclasses import dataclass
from typing import Protocol, TypeAlias
from uuid import UUID

from .contracts import ErrorCode, OperationError, OperationId

VERSION = 1
MAX_PAYLOAD = 1_048_576
JsonValue: TypeAlias = "None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]"
JsonObject: TypeAlias = dict[str, JsonValue]


class ProtocolError(ValueError):
    """The peer did not follow the control protocol."""


@dataclass(frozen=True, slots=True)
class Hello:
    version: int


@dataclass(frozen=True, slots=True)
class HelloResult:
    version: int
    error: OperationError | None = None


@dataclass(frozen=True, slots=True)
class Request:
    request_id: UUID
    name: str
    arguments: JsonObject


@dataclass(frozen=True, slots=True)
class Success:
    request_id: UUID
    result: JsonObject


@dataclass(frozen=True, slots=True)
class Accepted:
    request_id: UUID
    operation_id: OperationId


@dataclass(frozen=True, slots=True)
class Failure:
    request_id: UUID
    error: OperationError


@dataclass(frozen=True, slots=True)
class Event:
    dispatcher_id: UUID
    sequence: int
    name: str
    data: JsonObject
    operation_id: OperationId | None = None


Message = Hello | HelloResult | Request | Success | Accepted | Failure | Event


class Reader(Protocol):
    def read(self, size: int, /) -> bytes: ...


class Writer(Protocol):
    def write(self, data: bytes, /) -> int: ...
    def flush(self) -> None: ...


def write(stream: Writer, message: Message) -> None:
    data = encode(message)
    while data:
        written = stream.write(data)
        if not written:
            raise OSError("IPC stream did not accept the frame")
        data = data[written:]
    stream.flush()


def operation_status_request(request_id: UUID, operation_id: OperationId) -> Request:
    return Request(request_id, "get_operation", {"operation_id": str(operation_id)})


def cancel_operation_request(request_id: UUID, operation_id: OperationId) -> Request:
    return Request(request_id, "cancel_operation", {"operation_id": str(operation_id)})


def _error_fields(error: OperationError) -> JsonObject:
    return {"code": error.code.value, "message": error.message}


def _fields(message: Message) -> tuple[str, JsonObject]:
    match message:
        case Hello(version):
            return "hello", {"version": version}
        case HelloResult(version, error):
            return "hello_result", {
                "version": version,
                "error": _error_fields(error) if error else None,
            }
        case Request(request_id, name, arguments):
            return "request", {"request_id": str(request_id), "name": name, "arguments": arguments}
        case Success(request_id, result):
            return "response", {"request_id": str(request_id), "result": result}
        case Accepted(request_id, operation_id):
            return "response", {"request_id": str(request_id), "operation_id": str(operation_id)}
        case Failure(request_id, error):
            return "response", {"request_id": str(request_id), "error": _error_fields(error)}
        case Event(dispatcher_id, sequence, name, data, operation_id):
            return "event", {
                "dispatcher_id": str(dispatcher_id),
                "sequence": sequence,
                "name": name,
                "data": data,
                "operation_id": str(operation_id) if operation_id else None,
            }
    raise TypeError("Unsupported IPC message")


def encode(message: Message) -> bytes:
    kind, payload = _fields(message)
    try:
        body = json.dumps(
            {"kind": kind, "payload": payload},
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (ValueError, TypeError, RecursionError) as error:
        raise ProtocolError("Invalid JSON payload") from error
    if len(body) > MAX_PAYLOAD:
        raise ProtocolError("IPC message exceeds payload limit")
    return len(body).to_bytes(4, "big") + body


def _object(value: JsonValue) -> JsonObject:
    if not isinstance(value, dict):
        raise ProtocolError("Expected a JSON object")
    return value


def _text(value: JsonValue) -> str:
    if not isinstance(value, str) or not value:
        raise ProtocolError("Expected a non-empty string")
    return value


def _integer(value: JsonValue) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ProtocolError("Expected a non-negative integer")
    return value


def _error(value: JsonValue) -> OperationError:
    fields = _object(value)
    return OperationError(ErrorCode(_text(fields["code"])), _text(fields["message"]))


def _decode(envelope: JsonValue) -> Message:
    document = _object(envelope)
    payload = _object(document["payload"])
    match document["kind"]:
        case "hello":
            return Hello(_integer(payload["version"]))
        case "hello_result":
            error = payload["error"]
            return HelloResult(
                _integer(payload["version"]), _error(error) if error is not None else None
            )
        case "request":
            name = _text(payload["name"])
            arguments = _object(payload["arguments"])
            if name in {"get_operation", "cancel_operation"}:
                UUID(_text(arguments["operation_id"]))
            return Request(UUID(_text(payload["request_id"])), name, arguments)
        case "response":
            request_id = UUID(_text(payload["request_id"]))
            match set(payload) - {"request_id"}:
                case fields if fields == {"result"}:
                    return Success(request_id, _object(payload["result"]))
                case fields if fields == {"operation_id"}:
                    return Accepted(request_id, OperationId(UUID(_text(payload["operation_id"]))))
                case fields if fields == {"error"}:
                    return Failure(request_id, _error(payload["error"]))
            raise ProtocolError("Response must have exactly one outcome")
        case "event":
            operation = payload["operation_id"]
            return Event(
                UUID(_text(payload["dispatcher_id"])),
                _integer(payload["sequence"]),
                _text(payload["name"]),
                _object(payload["data"]),
                OperationId(UUID(_text(operation))) if operation is not None else None,
            )
    raise ProtocolError("Unrecognized IPC message kind")


def _unique_fields(pairs: list[tuple[str, JsonValue]]) -> JsonObject:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ProtocolError("Duplicate JSON field")
    return fields


def _invalid_constant(value: str) -> None:
    raise ProtocolError(f"Invalid JSON constant: {value}")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ProtocolError("JSON number is out of range")
    return number


def _read_exact(stream: Reader, size: int, *, allow_eof: bool = False) -> bytes:
    result = bytearray()
    while len(result) < size:
        chunk = stream.read(size - len(result))
        if not chunk:
            if allow_eof and not result:
                return b""
            raise ProtocolError("Incomplete IPC frame")
        result.extend(chunk)
    return bytes(result)


def read(stream: Reader) -> Message | None:
    """Read one frame from a blocking stream. Return None at a clean EOF."""
    header = _read_exact(stream, 4, allow_eof=True)
    if not header:
        return None
    length = int.from_bytes(header, "big")
    if not 0 < length <= MAX_PAYLOAD:
        raise ProtocolError("Invalid IPC payload length")
    body = _read_exact(stream, length)
    try:
        return _decode(
            json.loads(
                body.decode("utf-8"),
                object_pairs_hook=_unique_fields,
                parse_constant=_invalid_constant,
                parse_float=_finite_float,
            )
        )
    except ProtocolError:
        raise
    except (ValueError, KeyError, RecursionError) as error:
        raise ProtocolError("Invalid IPC message payload") from error


class ServerSession:
    """Protocol gate for one connection after transport access checks."""

    def __init__(self) -> None:
        self._negotiated = False
        self._rejected = False

    def receive(self, message: Message) -> HelloResult | Request:
        if self._rejected:
            raise ProtocolError("Connection rejected")
        if not self._negotiated and isinstance(message, Hello):
            if message.version == VERSION:
                self._negotiated = True
                return HelloResult(VERSION)
            self._rejected = True
            return HelloResult(
                VERSION,
                OperationError(
                    ErrorCode.VERSION_MISMATCH,
                    f"Client uses IPC {message.version}; server uses IPC {VERSION}",
                ),
            )
        if self._negotiated and isinstance(message, Request):
            return message
        raise ProtocolError("Message is not allowed in this session state")

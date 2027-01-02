"""One plugin invocation inside the verified restricted worker process."""

import os
import runpy
from pathlib import Path

from . import ipc
from .contracts import ErrorCode, OperationError, RunError
from .plugin_sdk import (
    MAX_JSON_BYTES,
    NATIVE_ABI_VERSION,
    PLUGIN_API_VERSION,
    json_bytes,
    json_object,
)


def _python(entry: Path, operation: str, payload: ipc.JsonObject) -> ipc.JsonObject:
    namespace = runpy.run_path(str(entry), run_name="autopilot_plugin")
    invoke = namespace.get("invoke")
    if namespace.get("PLUGIN_API_VERSION") != PLUGIN_API_VERSION or not callable(invoke):
        raise RunError(ErrorCode.UNSUPPORTED, "Incompatible Python plugin entry")
    return json_object(json_bytes(invoke(operation, payload)))


def _rust(entry: Path, operation: str, payload: ipc.JsonObject) -> ipc.JsonObject:
    import ctypes as c

    try:
        library = c.CDLL(str(entry), winmode=0x900)  # DLL directory and System32 only
        version = library.autopilot_plugin_abi
        version.argtypes, version.restype = [], c.c_uint32
        invoke = library.autopilot_plugin_call
    except (OSError, AttributeError) as error:
        raise RunError(ErrorCode.UNSUPPORTED, "Native plugin could not be loaded") from error
    if version() != NATIVE_ABI_VERSION:
        raise RunError(ErrorCode.UNSUPPORTED, "Incompatible native plugin ABI export")
    invoke.argtypes = [c.c_char_p, c.c_size_t, c.c_char_p, c.c_size_t, c.c_void_p, c.c_size_t]
    invoke.restype = c.c_int32
    name, data = operation.encode("ascii"), json_bytes(payload)
    output = c.create_string_buffer(MAX_JSON_BYTES)
    size = invoke(name, len(name), data, len(data), output, len(output))
    if not 0 < size <= len(output):
        raise ValueError("Invalid native plugin result size")
    return json_object(output.raw[:size])


def main(root: Path, native: bool) -> int:
    with (
        os.fdopen(os.dup(0), "rb", buffering=0) as reader,
        os.fdopen(os.dup(1), "wb", buffering=0) as writer,
    ):
        os.dup2(2, 1)
        request = ipc.read(reader)
        if not isinstance(request, ipc.Request):
            return 2
        try:
            handler = _rust if native else _python
            entry = root / ("extension.dll" if native else "extension.py")
            result = handler(entry, request.name, request.arguments)
            reply: ipc.Message = ipc.Success(request.request_id, result)
        except RunError as error:
            code = (
                error.code if error.code == ErrorCode.UNSUPPORTED else ErrorCode.TARGET_UNAVAILABLE
            )
            reply = ipc.Failure(
                request.request_id, OperationError(code, "Plugin invocation failed")
            )
        except Exception, SystemExit:
            reply = ipc.Failure(
                request.request_id,
                OperationError(ErrorCode.TARGET_UNAVAILABLE, "Plugin invocation failed"),
            )
        ipc.write(writer, reply)
        return 0

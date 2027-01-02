"""Load immutable plugin snapshots and invoke them through Microsoft's LPAC boundary."""

import math
from contextlib import ExitStack
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from queue import Empty, Queue
from struct import unpack_from
from threading import Event, Lock, Thread
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

from . import ipc
from ._restricted_runtime import RestrictedRuntime, check_platform
from .contracts import ErrorCode, RunError
from .plugin_sdk import (
    ExtensionKind,
    PluginAdapter,
    PluginManifest,
    json_bytes,
    json_object,
    read_manifest,
)

if TYPE_CHECKING:
    from ._appcontainer_win32 import RestrictedProcess

_BOOTSTRAP = (
    "import sys; from pathlib import Path; "
    "from autopilot_studio._plugin_worker import main; sys.exit(main(Path(sys.argv[1]), sys.argv[2] == 'rust'))"
)
_MAX_NATIVE_BYTES = 8 * 1024 * 1024
_MAX_PYTHON_BYTES = 1024 * 1024


@dataclass(slots=True)
class _Registered:
    manifest: PluginManifest
    payload: bytes = field(repr=False)
    digest: str
    enabled: bool = False
    calls: set[Event] = field(default_factory=set)


def _verify_dll(data: bytes) -> None:
    offset = int.from_bytes(data[60:64], "little")
    if len(data) >= 64 and data[:2] == b"MZ" and 64 <= offset <= len(data) - 26:
        signature, machine = unpack_from("<4sH", data, offset)
        optional, flags, magic = unpack_from("<HHH", data, offset + 20)
        if (
            signature == b"PE\0\0"
            and machine == 0x8664
            and flags & 0x2000
            and magic == 0x20B
            and 112 <= optional <= len(data) - offset - 24
        ):
            return
    raise RunError(ErrorCode.UNSUPPORTED, "Native plugin must be a Windows x64 DLL")


def artifact_limit(manifest: PluginManifest) -> int:
    return _MAX_NATIVE_BYTES if manifest.runtime == "rust" else _MAX_PYTHON_BYTES


def validate_artifact(manifest: PluginManifest, payload: bytes) -> None:
    if not 0 < len(payload) <= artifact_limit(manifest):
        raise ValueError("Invalid plugin artifact size")
    if manifest.runtime == "rust":
        _verify_dll(payload)


class PluginRegistry:
    """Explicit, in-memory registration. Plugins always execute in LPAC."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._plugins: dict[str, _Registered] = {}

    def register(self, path: Path) -> tuple[PluginManifest, str]:
        if str(path).startswith("\\\\"):
            raise ValueError("Plugin development requires local files")
        path = path.resolve(strict=True)
        if str(path).startswith("\\\\"):
            raise ValueError("Plugin development requires local files")
        manifest = read_manifest(path)
        entry = path.with_name(manifest.entry)
        if entry.resolve(strict=True) != entry or entry.is_symlink():
            raise ValueError("Plugin entry must be a local adjacent file")
        with entry.open("rb") as stream:
            payload = stream.read(artifact_limit(manifest) + 1)
        return manifest, self.register_snapshot(manifest, payload)

    def register_snapshot(self, manifest: PluginManifest, payload: bytes) -> str:
        validate_artifact(manifest, payload)
        digest = sha256(payload).hexdigest()
        with self._lock:
            if manifest.id in self._plugins or len(self._plugins) >= 8:
                raise ValueError("Duplicate plugin ID or registry capacity exceeded")
            self._plugins[manifest.id] = _Registered(manifest, payload, digest)
        return digest

    def _get(self, plugin: str) -> _Registered:
        item = self._plugins.get(plugin)
        if item is None:
            raise RunError(ErrorCode.TARGET_UNAVAILABLE, "Plugin is not registered")
        return item

    def enable(self, plugin: str, digest: str) -> None:
        with self._lock:
            item = self._get(plugin)
            if item.digest != digest:
                raise RunError(
                    ErrorCode.ACCESS_DENIED, "Plugin approval does not match the snapshot"
                )
            item.enabled = True

    def disable(self, plugin: str) -> None:
        with self._lock:
            item = self._get(plugin)
            item.enabled = False
            for running in item.calls:
                running.set()

    def adapter(self, plugin: str, kind: ExtensionKind, operation: str) -> PluginAdapter:
        with self._lock:
            if not any(
                item.id == operation and item.kind == kind
                for item in self._get(plugin).manifest.operations
            ):
                raise RunError(
                    ErrorCode.UNSUPPORTED, "Plugin operation does not match the requested adapter"
                )

        def invoke(payload: ipc.JsonObject, /) -> ipc.JsonObject:
            return self.invoke(plugin, operation, payload)

        return invoke

    def invoke(
        self, plugin: str, operation: str, payload: ipc.JsonObject, *, timeout: float = 10
    ) -> ipc.JsonObject:
        if isinstance(timeout, bool) or not math.isfinite(timeout) or not 0 < timeout <= 60:
            raise ValueError("Expected a finite plugin timeout up to 60 seconds")
        cancel = Event()
        with self._lock:
            item = self._get(plugin)
            if not item.enabled:
                raise RunError(ErrorCode.ACCESS_DENIED, "Plugin snapshot is disabled")
            if not any(entry.id == operation for entry in item.manifest.operations):
                raise RunError(ErrorCode.UNSUPPORTED, "Plugin operation is not declared")
            if item.calls:
                raise RunError(ErrorCode.QUEUE_FULL, "Plugin invocation is already running")
            item.calls.add(cancel)
        try:
            snapshot = json_object(json_bytes(payload))
            result = _isolated_call(item, operation, snapshot, cancel, monotonic() + timeout)
            with self._lock:
                if cancel.is_set():
                    raise RunError(ErrorCode.CANCELLED, "Plugin invocation was disabled")
                return result
        finally:
            with self._lock:
                item.calls.discard(cancel)


def _remaining(deadline: float, cancel: Event) -> float:
    if cancel.is_set():
        raise RunError(ErrorCode.CANCELLED, "Plugin invocation was disabled")
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise RunError(ErrorCode.EXECUTION_TIMEOUT, "Plugin invocation timed out")
    return remaining


def _exchange(
    process: RestrictedProcess, request: ipc.Request, replies: Queue[ipc.Message | None]
) -> None:
    try:
        with process.stdin:
            ipc.write(process.stdin, request)
        replies.put(ipc.read(process.stdout))
    except OSError, ValueError:
        replies.put(None)


def _isolated_call(
    item: _Registered, operation: str, payload: ipc.JsonObject, cancel: Event, deadline: float
) -> ipc.JsonObject:
    check_platform()
    runtime = RestrictedRuntime.configured()
    if runtime is None:
        raise RunError(
            ErrorCode.UNSUPPORTED, "The verified restricted CPython bundle is not configured"
        )
    from ._appcontainer_win32 import Container

    try:
        with Container() as container, ExitStack() as cleanup:
            runtime.stage_plugin(
                container.root, item.payload, native=item.manifest.runtime == "rust"
            )
            _remaining(deadline, cancel)
            process, job = container.launch(
                container.root / "python.exe",
                [
                    "-I",
                    "-S",
                    "-B",
                    "-u",
                    "-c",
                    _BOOTSTRAP,
                    str(container.root),
                    item.manifest.runtime,
                ],
            )
            cleanup.callback(process.close)
            cleanup.callback(process.stdin.close)
            cleanup.callback(process.stdout.close)
            cleanup.callback(job.close)
            worker = None
            try:
                job.limit(0, 256 * 1024 * 1024)
                _remaining(deadline, cancel)
                request = ipc.Request(uuid4(), operation, payload)
                replies: Queue[ipc.Message | None] = Queue(maxsize=1)
                worker = Thread(target=_exchange, args=(process, request, replies), daemon=True)
                worker.start()
                while True:
                    try:
                        reply = replies.get(timeout=min(0.05, _remaining(deadline, cancel)))
                        break
                    except Empty:
                        continue
            finally:
                job.cleanup(process, 5)
                if worker is not None:
                    worker.join(2)
                    if worker.is_alive():
                        raise TimeoutError("Plugin pipe cleanup could not be confirmed")
    except TimeoutError as error:
        raise RunError(ErrorCode.EXECUTION_TIMEOUT, "Plugin worker cleanup timed out") from error
    except OSError as error:
        raise RunError(
            ErrorCode.UNSUPPORTED, "Cannot confirm restricted plugin execution or cleanup"
        ) from error
    if isinstance(reply, ipc.Failure) and reply.request_id == request.request_id:
        if reply.error.code == ErrorCode.UNSUPPORTED:
            raise RunError(ErrorCode.UNSUPPORTED, "Plugin entry or ABI is incompatible")
    if not isinstance(reply, ipc.Success) or reply.request_id != request.request_id:
        raise RunError(
            ErrorCode.TARGET_UNAVAILABLE, "Plugin failed or returned an invalid response"
        )
    json_bytes(reply.result)
    return reply.result

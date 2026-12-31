"""Bootstrap a single script after the dispatcher grants permission to run it."""

import os
import runpy
import site
import sys
from pathlib import Path
from threading import Condition, Lock, Thread, current_thread, main_thread
from typing import BinaryIO
from uuid import UUID, uuid4

from . import ipc

_condition = Condition()
_send_lock = Lock()
_writer: BinaryIO | None = None
_pause: UUID | None = None
_acknowledged: UUID | None = None
_stopped = False


class _StopScript(SystemExit):
    pass


def _send(message: ipc.Message) -> None:
    assert _writer is not None
    with _send_lock:
        ipc.write(_writer, message)


def checkpoint() -> None:
    with _condition:
        if _writer is None:
            raise RuntimeError("Checkpoint is only available in a managed script")
        global _acknowledged
        while not _stopped and _pause is not None:
            if current_thread() is main_thread() and _acknowledged != _pause:
                _send(ipc.Success(_pause, {}))
                _acknowledged = _pause
            _condition.wait()
        if _stopped:
            raise _StopScript()


def _control(reader: BinaryIO) -> None:
    global _pause, _stopped
    try:
        while isinstance(message := ipc.read(reader), ipc.Request):
            with _condition:
                if message.name == "pause":
                    _pause = message.request_id
                elif message.name == "resume":
                    _pause = None
                    _send(ipc.Success(message.request_id, {}))
                elif message.name == "stop":
                    return
                else:
                    return
    except OSError, ipc.ProtocolError:
        pass
    finally:
        with _condition:
            _stopped = True
            _condition.notify_all()


def main() -> int:
    global _writer
    reader = os.fdopen(os.dup(0), "rb", buffering=0)
    _writer = os.fdopen(os.dup(1), "wb", buffering=0)
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)
    os.dup2(2, 1)

    _send(ipc.Hello(ipc.VERSION))
    if ipc.read(reader) != ipc.HelloResult(ipc.VERSION):
        return 2
    _send(ipc.Request(uuid4(), "ready", {}))
    message = ipc.read(reader)
    if not isinstance(message, ipc.Request) or message.name != "begin":
        return 2
    name, argv = message.arguments.get("script"), message.arguments.get("args")
    if (
        not isinstance(name, str)
        or not isinstance(argv, list)
        or not all(isinstance(arg, str) for arg in argv)
    ):
        return 2
    script = Path(name)
    Thread(target=_control, args=(reader,), daemon=True, name="script-control").start()
    exception = ""
    try:
        checkpoint()
        # The bootstrap interpreter uses -S so site startup runs only after authorization.
        site.main()
        os.chdir(script.parent)
        sys.path.insert(0, str(script.parent))
        sys.argv = [str(script), *(arg for arg in argv if isinstance(arg, str))]
        runpy.run_path(str(script), run_name="__main__")
        checkpoint()
    except _StopScript:
        pass
    except SystemExit as error:
        if error.code not in (0, None):
            exception = "SystemExit"
    except BaseException as error:
        exception = type(error).__name__
    try:
        _send(ipc.Request(uuid4(), "finished", {"exception": exception}))
    except OSError:
        return 2
    return int(bool(exception))

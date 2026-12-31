"""Windows global hotkey registration for emergency input stop."""

import ctypes as c
from collections.abc import Callable
from concurrent.futures import Future
from ctypes import wintypes as w
from enum import IntFlag
from threading import Event, Thread
from types import TracebackType
from typing import Self

from ._win32 import _api, _failure, _user
from .input_queue import InputQueue

_register = _api(_user, "RegisterHotKey", w.BOOL, w.HWND, c.c_int, w.UINT, w.UINT)
_unregister = _api(_user, "UnregisterHotKey", w.BOOL, w.HWND, c.c_int)
_peek = _api(_user, "PeekMessageW", w.BOOL, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
_WM_HOTKEY = 0x0312
_HOTKEY_ID = 1


class HotkeyModifiers(IntFlag):
    ALT = 0x0001
    CTRL = 0x0002
    SHIFT = 0x0004


class EmergencyHotkey:
    """Keep a configured hotkey active while the Windows input queue is in use."""

    def __init__(
        self,
        queue: InputQueue | None,
        modifiers: HotkeyModifiers,
        virtual_key: int,
        *,
        on_stop: Callable[[], object] | None = None,
    ) -> None:
        allowed = HotkeyModifiers.ALT | HotkeyModifiers.CTRL | HotkeyModifiers.SHIFT
        if not modifiers or int(modifiers) & ~int(allowed) or not 1 <= virtual_key <= 254:
            raise ValueError("Expected ALT, CTRL or SHIFT and a valid virtual key")
        if virtual_key == 0x7B:
            raise ValueError("Windows reserves F12 for the debugger")
        if on_stop is None:
            if queue is None:
                raise ValueError("Expected emergency stop handler")
            on_stop = queue.emergency_stop
        self._stop_action = on_stop
        self._modifiers = int(modifiers) | 0x4000  # MOD_NOREPEAT
        self._key = virtual_key
        self._stop = Event()
        self._ready: Future[None] = Future()
        self._finished: Future[None] = Future()
        self._thread = Thread(target=self._run, name="emergency-hotkey", daemon=True)
        self._thread.start()
        self._ready.result()

    def close(self) -> None:
        self._stop.set()
        self._thread.join()
        self._finished.result()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def _run(self) -> None:
        try:
            if not _register(None, _HOTKEY_ID, self._modifiers, self._key):
                raise _failure("Registering the emergency hotkey")
            self._ready.set_result(None)
            try:
                message = w.MSG()
                while not self._stop.is_set():
                    if _peek(c.byref(message), None, _WM_HOTKEY, _WM_HOTKEY, 1):
                        if message.wParam == _HOTKEY_ID:
                            self._stop_action()
                    self._stop.wait(0.02)
            finally:
                if not _unregister(None, _HOTKEY_ID):
                    raise _failure("Unregistering the emergency hotkey")
        except Exception as error:
            self._finished.set_exception(error)
            if not self._ready.done():
                self._ready.set_exception(error)
            else:
                self._stop_action()
        else:
            self._finished.set_result(None)

"""Bind kernel Windows APIs without loading desktop libraries."""

import ctypes as c
from typing import Any

_kernel = c.WinDLL("kernel32", use_last_error=True)


def _api(library: c.WinDLL, name: str, result: Any, *arguments: Any) -> Any:
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function

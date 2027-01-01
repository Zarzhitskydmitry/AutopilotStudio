"""Narrow ctypes binding to the generic credentials in Windows Credential Manager."""

import ctypes as c
from ctypes import wintypes as w

from ._secrets import MAX_SECRET_BYTES
from .contracts import ErrorCode, RunError

_GENERIC = 1
_LOCAL_MACHINE = 2
_NOT_FOUND = 1168
_BytePointer = c.POINTER(c.c_ubyte)


class _Credential(c.Structure):
    _fields_ = [
        ("Flags", w.DWORD),
        ("Type", w.DWORD),
        ("TargetName", w.LPWSTR),
        ("Comment", w.LPWSTR),
        ("LastWritten", w.FILETIME),
        ("CredentialBlobSize", w.DWORD),
        ("CredentialBlob", _BytePointer),
        ("Persist", w.DWORD),
        ("AttributeCount", w.DWORD),
        ("Attributes", c.c_void_p),
        ("TargetAlias", w.LPWSTR),
        ("UserName", w.LPWSTR),
    ]


_CredentialPointer = c.POINTER(_Credential)
_advapi = c.WinDLL("advapi32", use_last_error=True)
_write = _advapi.CredWriteW
_write.argtypes = [_CredentialPointer, w.DWORD]
_write.restype = w.BOOL
_read = _advapi.CredReadW
_read.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(_CredentialPointer)]
_read.restype = w.BOOL
_delete = _advapi.CredDeleteW
_delete.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD]
_delete.restype = w.BOOL
_free = _advapi.CredFree
_free.argtypes = [c.c_void_p]
_free.restype = None


def _failure(code: int) -> RunError:
    if code == _NOT_FOUND:
        return RunError(ErrorCode.TARGET_UNAVAILABLE, "Credential is unavailable")
    if code == 5:
        return RunError(ErrorCode.ACCESS_DENIED, "Credential Manager denied access")
    return RunError(ErrorCode.TARGET_UNAVAILABLE, "Credential Manager operation failed")


def write(target: str, value: bytes | bytearray) -> None:
    buffer = bytearray(value)
    blob = (c.c_ubyte * len(buffer)).from_buffer(buffer)
    try:
        credential = _Credential(
            Type=_GENERIC,
            TargetName=target,
            CredentialBlobSize=len(buffer),
            CredentialBlob=c.cast(blob, _BytePointer),
            Persist=_LOCAL_MACHINE,
        )
        if not _write(c.byref(credential), 0):
            raise _failure(c.get_last_error())
    finally:
        c.memset(blob, 0, len(buffer))


def read(target: str) -> bytearray:
    pointer = _CredentialPointer()
    if not _read(target, _GENERIC, 0, c.byref(pointer)):
        raise _failure(c.get_last_error())
    try:
        credential = pointer.contents
        size = credential.CredentialBlobSize
        if not 1 <= size <= MAX_SECRET_BYTES or not credential.CredentialBlob:
            raise RunError(ErrorCode.TARGET_UNAVAILABLE, "Invalid stored credential")
        buffer = bytearray(size)
        try:
            c.memmove((c.c_ubyte * size).from_buffer(buffer), credential.CredentialBlob, size)
        finally:
            c.memset(credential.CredentialBlob, 0, size)
        return buffer
    finally:
        _free(pointer)


def delete(target: str) -> bool:
    if _delete(target, _GENERIC, 0):
        return True
    code = c.get_last_error()
    if code == _NOT_FOUND:
        return False
    raise _failure(code)

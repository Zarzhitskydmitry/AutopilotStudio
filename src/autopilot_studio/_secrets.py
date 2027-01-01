"""Project- and provider-scoped addresses for the dispatcher's credential store."""

import re
import sys
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from .contracts import ErrorCode, ProjectId, RunError

MAX_SECRET_BYTES = 2560


@dataclass(frozen=True, slots=True)
class SecretAddress:
    project: ProjectId
    provider: str
    name: str

    def __post_init__(self) -> None:
        if not isinstance(self.project, UUID) or any(
            not isinstance(part, str) or re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", part) is None
            for part in (self.provider, self.name)
        ):
            raise ValueError("Invalid project, provider or credential name")

    @property
    def target(self) -> str:
        return f"AutoPilotStudio/{self.project}/{self.provider}/{self.name}"


class SecretReader(Protocol):
    def read(self, address: SecretAddress) -> bytearray: ...


class WindowsCredentialStore:
    """Local Windows account storage with no plaintext file fallback."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RunError(ErrorCode.UNSUPPORTED, "Credential Manager requires Windows")

    def write(self, address: SecretAddress, value: bytes | bytearray) -> None:
        if not isinstance(value, (bytes, bytearray)) or not 1 <= len(value) <= MAX_SECRET_BYTES:
            raise ValueError("Credential size must be 1–2560 bytes")
        from ._credential_win32 import write

        write(address.target, value)

    def read(self, address: SecretAddress) -> bytearray:
        from ._credential_win32 import read

        return read(address.target)

    def delete(self, address: SecretAddress) -> bool:
        from ._credential_win32 import delete

        return delete(address.target)

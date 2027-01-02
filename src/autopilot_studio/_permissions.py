"""Run-bound permissions and a value-free permission audit."""

import math
from collections import deque
from collections.abc import Callable
from enum import StrEnum
from threading import Lock
from time import monotonic

from ._secrets import SecretAddress, SecretReader, WindowsCredentialStore
from .contracts import ErrorCode, InstanceId, ProjectId, RunError
from .ipc import JsonObject


class TrustMode(StrEnum):
    RESTRICTED = "restricted"
    USER = "user"
    TRUSTED = "trusted"


def authorize_launch(
    mode: TrustMode | str | None, confirmed: bool, *, allow_restricted: bool = False
) -> TrustMode:
    selected = TrustMode.TRUSTED if mode is None else TrustMode(mode)
    if selected is TrustMode.RESTRICTED:
        if not allow_restricted:
            raise RunError(
                ErrorCode.UNSUPPORTED, "Restricted execution requires verified Windows isolation"
            )
        return selected
    if confirmed is not True:
        raise RunError(ErrorCode.ACCESS_DENIED, "Explicit script authorization is required")
    return selected


def grant_lifetime(value: float | None) -> float | None:
    if value is not None and (
        type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 86400
    ):
        raise ValueError("Permission lifetime must be greater than zero and at most 86400 seconds")
    return value


class PermissionLease:
    def __init__(
        self,
        instance: InstanceId,
        project: ProjectId,
        mode: TrustMode,
        deadline: float | None,
        secrets: tuple[SecretAddress, ...],
        clock: Callable[[], float],
    ) -> None:
        self.instance = instance
        self.project = project
        self.mode = mode
        self.deadline = deadline
        self.secrets = frozenset(secrets)
        self._clock = clock
        self._state = "active"
        self._lock = Lock()
        self._audit: deque[JsonObject] = deque(maxlen=64)
        self._record("issued", "run")

    def _record(self, event: str, operation: str) -> None:
        self._audit.append({"event": event, "operation": operation, "at": self._clock()})

    def _expire(self) -> bool:
        if self._state == "active" and self.deadline is not None and self._clock() >= self.deadline:
            self._state = "expired"
            self._record("expired", "run")
            return True
        return False

    def expire(self) -> bool:
        with self._lock:
            self._expire()
            return self._state == "expired"

    def revoke(self) -> bool:
        with self._lock:
            self._expire()
            if self._state != "active":
                return False
            self._state = "revoked"
            self._record("revoked", "run")
            return True

    def check(self, operation: str, *, allowed: bool = True) -> None:
        with self._lock:
            self._expire()
            if self._state != "active" or not allowed:
                self._record("denied", operation)
                raise RunError(
                    ErrorCode.ACCESS_DENIED, "Operation is outside active run permissions"
                )

    def record(self, operation: str, *, ok: bool) -> None:
        with self._lock:
            self._record("allowed" if ok else "denied", operation)

    def status(self) -> JsonObject:
        with self._lock:
            self._expire()
            return {
                "instance_id": str(self.instance),
                "mode": self.mode.value,
                "state": self._state,
                "seconds_remaining": (
                    max(0.0, self.deadline - self._clock()) if self.deadline is not None else None
                ),
                "audit": [dict(row) for row in self._audit],
            }


class PermissionBroker:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = monotonic,
        store: SecretReader | None = None,
    ) -> None:
        self._clock = clock
        self._store = store

    def issue(
        self,
        instance: InstanceId,
        project: ProjectId,
        mode: TrustMode,
        *,
        deadline: float | None = None,
        secrets: tuple[SecretAddress, ...] = (),
    ) -> PermissionLease:
        if len(secrets) > 16 or any(address.project != project for address in secrets):
            raise ValueError("Credential permissions must belong to this project")
        return PermissionLease(instance, project, mode, deadline, secrets, self._clock)

    def use_secret(
        self,
        lease: PermissionLease,
        address: SecretAddress,
        adapter: Callable[[memoryview], object],
    ) -> None:
        """Only for built-in adapters in the dispatcher. No worker IPC returns credentials."""
        lease.check("secret", allowed=address.project == lease.project and address in lease.secrets)
        try:
            store = self._store if self._store is not None else WindowsCredentialStore()
            value = store.read(address)
        except RunError:
            lease.record("secret", ok=False)
            raise
        try:
            lease.check("secret")
            try:
                with memoryview(value).toreadonly() as view:
                    adapter(view)
            except Exception:
                lease.record("secret", ok=False)
                raise RunError(ErrorCode.TARGET_UNAVAILABLE, "Credential adapter failed") from None
            lease.record("secret", ok=True)
        finally:
            value[:] = bytes(len(value))

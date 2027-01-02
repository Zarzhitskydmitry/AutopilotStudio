"""Install and manage local snapshots of isolated plugins."""

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import monotonic
from uuid import uuid4

from ._permissions import PermissionBroker, PermissionLease, TrustMode, grant_lifetime
from ._plugin_sources import PluginSource, read_source
from ._project_files import is_link
from .contracts import ErrorCode, InstanceId, ProjectId, RunError
from .ipc import JsonObject
from .plugin_sdk import PluginManifest, parse_manifest
from .plugins import PluginRegistry

_MAX_INSTALLED = 32


def _unavailable(message: str) -> RunError:
    return RunError(ErrorCode.TARGET_UNAVAILABLE, message)


def _version_key(version: str) -> tuple[tuple[int, str], ...]:
    return tuple((len(part), part) for part in version.split("."))


@dataclass(frozen=True, slots=True)
class PluginPackage:
    manifest: PluginManifest
    source: PluginSource
    raw: bytes
    payload: bytes

    @property
    def digest(self) -> str:
        return sha256(len(self.raw).to_bytes(4, "big") + self.raw + self.payload).hexdigest()


@dataclass(frozen=True, slots=True)
class InstalledPlugin:
    manifest: PluginManifest
    source: PluginSource
    digest: str
    enabled: bool
    revision: str


@dataclass(frozen=True, slots=True)
class PluginScope:
    plugin: str
    project: ProjectId
    operation: str
    resource: str


@dataclass(frozen=True, slots=True)
class PluginGrant:
    scope: PluginScope
    revision: str
    lease: PermissionLease

    def revoke(self) -> bool:
        return self.lease.revoke()


class PluginManager:
    def __init__(
        self,
        path: Path | None = None,
        *,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AutoPilotStudio"
        self.path = (
            path or Path(os.environ.get("AUTOPILOT_STUDIO_STATE_DIR", str(base))) / "plugins.db"
        )
        self._active: dict[str, PluginRegistry] = {}
        self._lock = Lock()
        self._clock = clock
        self._broker = PermissionBroker(clock=clock)

    @contextmanager
    def _database(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            path = self.path.absolute()
            if any(is_link(part) for part in (path, *path.parents)):
                raise _unavailable("Plugin database cannot use links or junctions")
            path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS plugins (
                        id TEXT PRIMARY KEY, raw BLOB NOT NULL, payload BLOB NOT NULL,
                        kind TEXT NOT NULL, location TEXT NOT NULL, digest TEXT NOT NULL,
                        enabled INTEGER NOT NULL, revision TEXT NOT NULL
                    )
                """)
                if write:
                    db.execute("PRAGMA secure_delete=ON")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        except OSError, sqlite3.Error:
            raise _unavailable("Cannot access the installed plugin database") from None

    @staticmethod
    def _installed(db: sqlite3.Connection) -> dict[str, InstalledPlugin]:
        rows = db.execute("SELECT id, raw, kind, location, digest, enabled, revision FROM plugins")
        return {
            identifier: InstalledPlugin(
                parse_manifest(raw), PluginSource(kind, location), digest, bool(enabled), revision
            )
            for identifier, raw, kind, location, digest, enabled, revision in rows
        }

    def installed(self) -> dict[str, InstalledPlugin]:
        with self._database() as db:
            return self._installed(db)

    @staticmethod
    def inspect(source: PluginSource, *, allow_network: bool = False) -> PluginPackage:
        manifest, raw, payload = read_source(source, allow_network=allow_network)
        if source.kind in ("folder", "archive"):
            source = PluginSource(source.kind, str(Path(source.location).absolute()))
        return PluginPackage(manifest, source, raw, payload)

    @staticmethod
    def _selected(items: dict[str, InstalledPlugin], identifier: str) -> InstalledPlugin:
        if identifier not in items:
            raise _unavailable("Plugin is not installed")
        return items[identifier]

    @staticmethod
    def _requirements(
        items: dict[str, InstalledPlugin],
        manifest: PluginManifest,
        *,
        enabled: bool,
    ) -> dict[str, str]:
        checked: dict[str, str] = {}
        visiting = {manifest.id}

        def visit(current: PluginManifest) -> None:
            for identifier, version in current.dependencies:
                if identifier in visiting:
                    raise RunError(ErrorCode.UNSUPPORTED, "Plugin dependencies form a cycle")
                dependency = items.get(identifier)
                if dependency is None or dependency.manifest.version != version:
                    raise _unavailable(f"Install dependency {identifier} {version}")
                if enabled and not dependency.enabled:
                    raise RunError(ErrorCode.ACCESS_DENIED, f"Enable dependency {identifier}")
                if identifier not in checked:
                    visiting.add(identifier)
                    visit(dependency.manifest)
                    visiting.remove(identifier)
                    checked[identifier] = dependency.revision

        visit(manifest)
        return checked

    def install(
        self,
        package: PluginPackage,
        *,
        update: InstalledPlugin | None = None,
    ) -> InstalledPlugin:
        # Revalidate public inputs before writing to the store.
        manifest = parse_manifest(package.raw)
        PluginRegistry().register_snapshot(manifest, package.payload)
        with self._lock, self._database(write=True) as db:
            items = self._installed(db)
            existing = items.get(manifest.id)
            if update is None:
                if existing is not None or len(items) >= _MAX_INSTALLED:
                    raise RunError(
                        ErrorCode.INVALID_REQUEST, "Plugin already installed or capacity reached"
                    )
            else:
                if existing != update:
                    raise RunError(
                        ErrorCode.INVALID_REQUEST, "Update must match the selected installed plugin"
                    )
                if _version_key(manifest.version) <= _version_key(update.manifest.version):
                    raise RunError(
                        ErrorCode.INVALID_REQUEST, "Update requires a newer plugin version"
                    )
            self._requirements(items, manifest, enabled=False)
            revision = uuid4().hex
            digest = package.digest
            db.execute(
                "INSERT OR REPLACE INTO plugins VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
                (
                    manifest.id,
                    package.raw,
                    package.payload,
                    package.source.kind,
                    package.source.location,
                    digest,
                    revision,
                ),
            )
            if update is not None:
                self._cancel(manifest.id, items)
        return InstalledPlugin(manifest, package.source, digest, False, revision)

    def _cancel(self, identifier: str, items: dict[str, InstalledPlugin]) -> None:
        affected = {identifier}
        while True:
            dependents = {
                item.manifest.id
                for item in items.values()
                if any(target in affected for target, _ in item.manifest.dependencies)
            }
            if dependents <= affected:
                break
            affected.update(dependents)
        for plugin in affected & self._active.keys():
            self._active[plugin].disable(plugin)

    def set_enabled(self, identifier: str, enabled: bool, *, digest: str | None = None) -> None:
        with self._lock, self._database(write=True) as db:
            items = self._installed(db)
            item = self._selected(items, identifier)
            if enabled:
                if digest != item.digest:
                    raise RunError(
                        ErrorCode.ACCESS_DENIED, "Approve the current plugin snapshot first"
                    )
                self._requirements(items, item.manifest, enabled=True)
            if enabled != item.enabled:
                db.execute(
                    "UPDATE plugins SET enabled=?, revision=? WHERE id=?",
                    (enabled, uuid4().hex, identifier),
                )
            if not enabled:
                self._cancel(identifier, items)

    def remove(self, item: InstalledPlugin) -> None:
        identifier = item.manifest.id
        with self._lock, self._database(write=True) as db:
            items = self._installed(db)
            if self._selected(items, identifier) != item:
                raise _unavailable("The selected plugin changed")
            if any(
                target == identifier
                for other in items.values()
                for target, _ in other.manifest.dependencies
            ):
                raise RunError(ErrorCode.ACCESS_DENIED, "Remove dependent plugins first")
            db.execute("DELETE FROM plugins WHERE id=?", (identifier,))
            self._cancel(identifier, items)

    def invoke(
        self,
        identifier: str,
        operation: str,
        payload: JsonObject,
        *,
        timeout: float = 10,
    ) -> JsonObject:
        return self._invoke(identifier, operation, payload, timeout)

    def _invoke(
        self,
        identifier: str,
        operation: str,
        payload: JsonObject,
        timeout: float,
        grant: PluginGrant | None = None,
    ) -> JsonObject:
        with self._lock, self._database() as db:
            items = self._installed(db)
            item = self._selected(items, identifier)
            if grant is not None:
                self._check_grant(grant.scope, grant, item)
            if not item.enabled:
                raise RunError(ErrorCode.ACCESS_DENIED, "Installed plugin is disabled")
            dependencies = self._requirements(items, item.manifest, enabled=True)
            if identifier in self._active:
                raise RunError(ErrorCode.QUEUE_FULL, "Plugin invocation is already running")
            raw, artifact = db.execute(
                "SELECT raw, payload FROM plugins WHERE id=?", (identifier,)
            ).fetchone()
            if PluginPackage(item.manifest, item.source, raw, artifact).digest != item.digest:
                raise RunError(ErrorCode.ACCESS_DENIED, "Installed plugin snapshot changed")
            registry = PluginRegistry()
            registry.enable(identifier, registry.register_snapshot(item.manifest, artifact))
            self._active[identifier] = registry
        try:
            result = registry.invoke(identifier, operation, payload, timeout=timeout)
            with self._lock:
                current = self.installed()
                if current.get(identifier) != item or any(
                    dependency not in current or current[dependency].revision != revision
                    for dependency, revision in dependencies.items()
                ):
                    raise RunError(
                        ErrorCode.CANCELLED, "Plugin or dependency changed during the call"
                    )
                return result
        finally:
            with self._lock:
                self._active.pop(identifier)

    def grant(
        self,
        scope: PluginScope,
        *,
        seconds: float,
        confirmed: bool,
        digest: str,
    ) -> PluginGrant:
        """Issue temporary permission for one operation of the trusted host."""
        lifetime = grant_lifetime(seconds)
        if lifetime is None:
            raise ValueError("Host operation permissions require an expiration")
        with self._database() as db:
            items = self._installed(db)
            item = self._selected(items, scope.plugin)
            if (
                confirmed is not True
                or not item.enabled
                or item.digest != digest
                or not scope.resource
                or scope.operation not in {operation.id for operation in item.manifest.operations}
            ):
                raise RunError(ErrorCode.ACCESS_DENIED, "Approve the exact plugin host operation")
            self._requirements(items, item.manifest, enabled=True)
            lease = self._broker.issue(
                InstanceId(uuid4()),
                scope.project,
                TrustMode.RESTRICTED,
                deadline=self._clock() + lifetime,
            )
        return PluginGrant(scope, item.revision, lease)

    @staticmethod
    def _check_grant(scope: PluginScope, grant: PluginGrant, item: InstalledPlugin) -> None:
        grant.lease.check(
            scope.operation,
            allowed=(grant.scope == scope and item.enabled and grant.revision == item.revision),
        )

    def invoke_host(
        self,
        scope: PluginScope,
        grant: PluginGrant | None,
        read: Callable[[], JsonObject],
        apply: Callable[[JsonObject], None],
    ) -> JsonObject:
        """Only for built-in host adapters. Read and apply must be short, synchronous operations."""
        if grant is None:
            raise RunError(ErrorCode.ACCESS_DENIED, "Plugin host operation requires a grant")
        with self._database(write=True) as db:
            items = self._installed(db)
            item = self._selected(items, scope.plugin)
            self._check_grant(scope, grant, item)
            requirements = self._requirements(items, item.manifest, enabled=True)
            payload = read()
        result = self._invoke(scope.plugin, scope.operation, payload, 10, grant)
        with self._database(write=True) as db:
            items = self._installed(db)
            item = self._selected(items, scope.plugin)
            self._check_grant(scope, grant, item)
            if self._requirements(items, item.manifest, enabled=True) != requirements:
                raise RunError(
                    ErrorCode.CANCELLED, "Plugin dependency changed before host operation"
                )
            apply(result)
            grant.lease.record(scope.operation, ok=True)
        return result

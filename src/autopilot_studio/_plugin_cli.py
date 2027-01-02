"""Local development interface for the plugin SDK."""

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from ._plugin_sources import PluginSource
from .contracts import ErrorCode, RunError
from .plugin_manager import InstalledPlugin, PluginManager
from .plugin_sdk import NATIVE_ABI_VERSION, PLUGIN_API_VERSION, json_object, read_manifest
from .plugins import PluginRegistry


def _describe(item: InstalledPlugin) -> dict[str, object]:
    return {
        **asdict(item.manifest),
        "api": PLUGIN_API_VERSION,
        "abi": NATIVE_ABI_VERSION if item.manifest.runtime == "rust" else None,
        "permissions": [],
        "sha256": item.digest,
        "enabled": item.enabled,
    }


def _manage(args: argparse.Namespace) -> object:
    manager = PluginManager(args.store)
    if args.command == "list":
        return [_describe(item) for item in manager.installed().values()]
    if args.command in ("install", "update"):
        previous = None
        if args.command == "update":
            previous = manager.installed().get(args.id)
            if previous is None:
                raise RunError(ErrorCode.TARGET_UNAVAILABLE, "Plugin is not installed")
        if args.source:
            source = PluginSource(*args.source)
        else:
            assert previous is not None
            source = previous.source
        package = manager.inspect(source, allow_network=args.allow_network)
        if args.approve is None:
            return _describe(InstalledPlugin(package.manifest, source, package.digest, False, ""))
        if args.approve != package.digest:
            raise RunError(ErrorCode.ACCESS_DENIED, "Package changed after review")
        return _describe(manager.install(package, update=previous))
    if args.command == "run":
        return manager.invoke(
            args.id, args.operation, json_object(args.payload.encode()), timeout=args.timeout
        )
    if args.command == "remove":
        item = manager.installed().get(args.id)
        if item is None:
            raise RunError(ErrorCode.TARGET_UNAVAILABLE, "Plugin is not installed")
        manager.remove(item)
    else:
        manager.set_enabled(
            args.id, args.command == "enable", digest=getattr(args, "approve", None)
        )
    return {"id": args.id, "action": args.command}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AutoPilot Studio plugins")
    parser.add_argument("--store", type=Path, help="override the local plugin database")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "help", "call"):
        command = commands.add_parser(name)
        command.add_argument("manifest", type=Path)
        if name == "call":
            command.add_argument("operation")
            command.add_argument(
                "--enable",
                action="store_true",
                required=True,
                help="authorize isolated execution of this local snapshot",
            )
            command.add_argument("--payload", default="{}")
            command.add_argument("--timeout", type=float, default=10)
    commands.add_parser("list")
    for name in ("install", "update", "enable", "disable", "remove", "run"):
        command = commands.add_parser(name)
        if name != "install":
            command.add_argument("id")
        if name in ("install", "update"):
            command.add_argument(
                "--source",
                nargs=2,
                metavar=("KIND", "LOCATION"),
                required=name == "install",
                help="folder, archive or git",
            )
            command.add_argument("--allow-network", action="store_true")
        if name in ("install", "update", "enable"):
            command.add_argument("--approve", metavar="SHA256", required=name == "enable")
        if name == "run":
            command.add_argument("operation")
            command.add_argument("--payload", default="{}")
            command.add_argument("--timeout", type=float, default=10)
    args = parser.parse_args(argv)
    try:
        result: object
        if args.command == "help":
            result = dict(read_manifest(args.manifest).documentation())
        elif args.command in ("check", "call"):
            plugins = PluginRegistry()
            manifest, digest = plugins.register(args.manifest)
            if args.command == "check":
                result = {
                    **asdict(manifest),
                    "api": PLUGIN_API_VERSION,
                    "sha256": digest,
                    "enabled": False,
                }
                if manifest.runtime == "rust":
                    result["abi"] = NATIVE_ABI_VERSION
            else:
                payload = json_object(args.payload.encode("utf-8"))
                plugins.enable(manifest.id, digest)
                result = plugins.invoke(manifest.id, args.operation, payload, timeout=args.timeout)
        else:
            result = _manage(args)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, RecursionError, RunError) as error:
        report = (
            {"error": error.code.value, "message": str(error)}
            if isinstance(error, RunError)
            else {
                "error": "invalid_request",
                "message": "Cannot read or validate the plugin input",
            }
        )
        print(json.dumps(report), file=sys.stderr)
        return 1

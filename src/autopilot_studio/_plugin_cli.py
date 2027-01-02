"""Local development interface for the plugin SDK."""

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .contracts import RunError
from .plugin_sdk import NATIVE_ABI_VERSION, PLUGIN_API_VERSION, json_object, read_manifest
from .plugins import PluginRegistry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AutoPilot Studio plugin development")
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
    args = parser.parse_args(argv)
    try:
        result: object
        if args.command == "help":
            result = dict(read_manifest(args.manifest).documentation())
        else:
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

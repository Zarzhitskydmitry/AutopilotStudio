"""Operator commands for provisioning Windows credentials without printing their values."""

import argparse
import sys
import warnings
from getpass import GetPassWarning, getpass
from uuid import UUID

from ._secrets import SecretAddress, WindowsCredentialStore
from .contracts import ProjectId, RunError


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="autopilot security")
    commands = parser.add_subparsers(dest="command", required=True)
    for action in ("secret-set", "secret-remove"):
        command = commands.add_parser(action)
        command.add_argument("--project", type=UUID, required=True)
        command.add_argument("--provider", required=True)
        command.add_argument("--name", required=True)
        if action == "secret-remove":
            command.add_argument("--confirm", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        address = SecretAddress(ProjectId(args.project), args.provider, args.name)
        vault = WindowsCredentialStore()
        if args.command == "secret-set":
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", GetPassWarning)
                    value = bytearray(getpass("Credential value: "), "utf-8")
            except GetPassWarning, EOFError, KeyboardInterrupt:
                print("Credential entry cancelled or hidden input is unavailable", file=sys.stderr)
                return 1
            except UnicodeError:
                print("Credential text cannot be encoded", file=sys.stderr)
                return 1
            try:
                vault.write(address, value)
            finally:
                value[:] = bytes(len(value))
            print("Credential saved")
        else:
            print("Credential removed" if vault.delete(address) else "Credential was absent")
        return 0
    except (ValueError, RunError) as error:
        print(str(error), file=sys.stderr)
        return 1

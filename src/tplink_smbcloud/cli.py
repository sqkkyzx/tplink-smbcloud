"""One JSON object per invocation, with diagnostics isolated on stderr."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict
from importlib.metadata import PackageNotFoundError, version
from typing import Any, NoReturn

from ._validation import require_id
from .client import SMBCloud, plan_repower
from .discovery import Device
from .errors import AuthenticationError, SMBCloudError, WriteOutcomeUnknown
from .ports import Port


class UsageError(ValueError):
    """Invalid CLI syntax."""


class _Parser(argparse.ArgumentParser):
    def __init__(self, **kwargs: Any) -> None:
        # argparse doesn't propagate allow_abbrev to child parsers.
        super().__init__(allow_abbrev=False, **kwargs)

    def error(self, message: str) -> NoReturn:
        # Unknown arguments can include credentials. Never echo their values.
        if not (
            message.startswith("the following arguments are required")
            or message.endswith((": expected one argument", ": Expected a positive port number"))
        ):
            message = "Invalid command or arguments. See --help for supported options."
        raise UsageError(message)


class _Once(argparse.Action):
    """Reject ambiguous targets instead of silently taking the last one."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        if getattr(namespace, self.dest) is not None:
            raise UsageError(f"Specify {option_string} only once")
        setattr(namespace, self.dest, values)


def _port(value: str) -> int:
    if value.isascii() and value.isdecimal():
        try:
            number = int(value)
        except ValueError:
            pass
        else:
            if number > 0:
                return number
    raise argparse.ArgumentTypeError("Expected a positive port number")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="tplink-smbcloud",
        description="TP-Link 商云 JSON CLI. Set TPLINK_USERNAME and TPLINK_PASSWORD for live calls.",
        epilog="Optional TPLINK_ACCOUNT_TYPE is 0 or 1. Use demo for an offline example.",
    )
    try:
        release = version("tplink-smbcloud")
    except PackageNotFoundError:
        release = "source"
    parser.add_argument("--version", action="version", version=f"%(prog)s {release}")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="Show sample port data and a repower preview offline")
    commands.add_parser("enterprises", help="List accessible enterprises")
    projects = commands.add_parser("projects", help="List projects")
    devices = commands.add_parser("devices", help="List devices in a project")
    status = commands.add_parser("status", help="Check one device's cloud status")
    ports = commands.add_parser("ports", help="Read switch ports or one port's PoE state")
    repower = commands.add_parser("repower", help="Preview a PoE power cycle offline or execute it")
    for command in (projects, devices):
        command.add_argument("--enterprise-id", action=_Once, metavar="ID")
    for command in (devices, ports, repower):
        command.add_argument("--project-id", action=_Once, metavar="ID", required=True)
    for command in (status, ports, repower):
        command.add_argument("--device-id", action=_Once, metavar="ID", required=True)
    ports.add_argument("--port", action=_Once, type=_port, metavar="N")
    repower.add_argument(
        "--port",
        action="append",
        type=_port,
        metavar="N",
        required=True,
        help="Repeat for each port",
    )
    repower.add_argument(
        "--execute",
        action="store_true",
        help="Interrupt PoE power on the selected ports. Default: offline preview only.",
    )
    return parser


def _device(device: Device) -> dict[str, Any]:
    return {**asdict(device), "online": device.online}


def _preview(project_id: str, device_id: str, ports: list[int]) -> dict[str, Any]:
    return {**asdict(plan_repower(project_id, device_id, ports)), "execute": False}


def _run(args: argparse.Namespace) -> object:
    if args.command == "demo":
        port = Port(3, True, "up", "on", 6.4, 30.0, "1000M")
        return {
            "demo": True,
            "port": asdict(port),
            "repower": _preview("demo-project", "demo-switch", [port.port_id]),
        }
    for field in ("enterprise_id", "project_id", "device_id"):
        value = getattr(args, field, None)
        if value is not None:
            require_id(value, field)
    if args.command == "repower" and not args.execute:
        return _preview(args.project_id, args.device_id, args.port)

    with SMBCloud.from_env() as cloud:
        if args.command == "enterprises":
            return [asdict(e) for e in cloud.get_enterprises()]
        if args.command == "projects":
            return [asdict(p) for p in cloud.get_projects(enterprise_id=args.enterprise_id)]
        if args.command == "devices":
            devices = cloud.get_devices(args.project_id, enterprise_id=args.enterprise_id)
            return [_device(d) for d in devices]
        if args.command == "status":
            return _device(cloud.device(args.device_id))
        switch = cloud.switch(args.project_id, args.device_id)
        if args.command == "ports":
            if args.port is not None:
                return asdict(switch.get_poe_status(args.port))
            return [asdict(p) for p in switch.get_ports()]
        if args.command == "repower" and args.execute:
            return {**asdict(switch.repower(args.port)), "execute": True}
        raise UsageError("Unsupported command")


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI. Help and version use argparse's standard text output."""
    try:
        args = _parser().parse_args(argv)
        data = _run(args)
    except (ValueError, SMBCloudError) as exc:
        error = {
            "type": type(exc).__name__,
            "message": str(exc),
            "code": exc.code if isinstance(exc, SMBCloudError) else None,
        }
        print(json.dumps({"ok": False, "error": error}), file=sys.stderr)
        if isinstance(exc, ValueError):
            return 2
        if isinstance(exc, AuthenticationError):
            return 3
        if isinstance(exc, WriteOutcomeUnknown):
            return 5
        return 4
    result = {"ok": True, "command": args.command, "data": data}
    # Preserve Chinese names on UTF-8 terminals and escape them for other encodings.
    print(json.dumps(result, ensure_ascii=sys.stdout.encoding != "utf-8"))
    return 0

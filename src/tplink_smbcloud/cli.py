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
from .telemetry import HISTORY_MODES, summarize_poe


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
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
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

    def project_read(name: str, help_text: str, *, switch: bool = False) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--project-id", required=True, action=_Once, metavar="ID")
        if switch:
            command.add_argument("--device-id", required=True, action=_Once, metavar="ID")
        return command

    project_read("project", "Read a project's details and counts")
    project_read("regions", "List root regions and device counts")
    overview = project_read("overview", "Read project device counts by type")
    overview.add_argument("--enterprise-id", action=_Once, metavar="ID")
    find = commands.add_parser(
        "find", help="Search inventories, or list all devices across projects"
    )
    for flag in ("enterprise-id", "project-id", "device-id", "name", "ip", "mac"):
        find.add_argument("--" + flag, action=_Once)
    state = find.add_mutually_exclusive_group()
    state.add_argument(
        "--offline", action="store_true", help="Include only confirmed offline devices"
    )
    state.add_argument(
        "--online", action="store_true", help="Include only confirmed online devices"
    )
    alerts = commands.add_parser("alarms", help="Read one alarm page without marking it read")
    count = commands.add_parser("unread-count", help="Get the enterprise unread message count")
    for command in (alerts, count):
        command.add_argument("--enterprise-id", required=True, action=_Once, metavar="ID")
    alerts.add_argument("--device-id", action=_Once, metavar="ID")
    alerts.add_argument("--unread", action="store_true")
    alerts.add_argument("--start", action=_Once, type=int, help="Zero-based offset (default 0)")
    alerts.add_argument("--limit", action=_Once, type=int, help="Page size (default 10)")
    for name, description in (
        ("details", "Read device details and management features"),
        ("capabilities", "Read switch module capabilities"),
        ("check-update", "Check firmware availability without installing"),
        ("poe-summary", "Summarize measured PoE output and missing readings"),
        ("vlan-mode", "Read the active VLAN mode"),
        ("lags", "Read link aggregation groups"),
        ("lag-capacity", "Read the maximum number of aggregation groups"),
        ("dhcp-snooping", "Read DHCP snooping and trust settings"),
        ("loop-detection", "Read the loop detection setting"),
        ("interfaces", "Read the management interface"),
    ):
        project_read(name, description, switch=True)
    vlans = project_read("vlans", "Read stored 802.1Q VLANs or select one", switch=True)
    vlans.add_argument("--vid", action=_Once, type=int)
    ports.add_argument("--detailed", action="store_true", help="Join panel, speeds and comments")
    history = project_read("port-history", "Read one port's historical speeds in KB/s", switch=True)
    history.add_argument("--port", action=_Once, type=_port, required=True, metavar="N")
    for name, description in (
        ("poe-switches", "List PoE switches and cloud power readings"),
        ("poe-count", "Read online/offline PoE switch counts"),
        ("poe-power-history", "Read project or group PoE power in watts"),
        ("poe-count-history", "Read normal and high-power switch counts"),
    ):
        stats = project_read(name, description)
        stats.add_argument("--group-id", action=_Once, metavar="ID")
        if name.endswith("-history"):
            stats.add_argument("--mode", action=_Once, choices=HISTORY_MODES)
    history.add_argument("--mode", action=_Once, choices=HISTORY_MODES)
    return parser


def _device(device: Device) -> dict[str, Any]:
    return {**asdict(device), "online": device.online}


def _preview(project_id: str, device_id: str, ports: list[int]) -> dict[str, Any]:
    return {**asdict(plan_repower(project_id, device_id, ports)), "execute": False}


def _run(args: argparse.Namespace) -> object:
    if args.command == "demo":
        port = Port(
            3,
            True,
            "up",
            "on",
            6.4,
            30.0,
            "1000M",
            pvid=10,
            power_alert_w=30.0,
            comment="Demo AP",
            connected_device_type="AP",
            up_mbps=1.2,
            down_mbps=3.5,
            is_uplink=False,
            poe_abnormal=False,
        )
        return {
            "demo": True,
            "port": asdict(port),
            "poe_summary": asdict(summarize_poe([port])),
            "repower": _preview("demo-project", "demo-switch", [port.port_id]),
        }
    for field in ("enterprise_id", "project_id", "device_id", "group_id"):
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
        if args.command == "find":
            matches = cloud.find_devices(
                project_id=args.project_id,
                enterprise_id=args.enterprise_id,
                name=args.name,
                device_id=args.device_id,
                ip=args.ip,
                mac=args.mac,
                online=True if args.online else False if args.offline else None,
            )
            return [_device(d) for d in matches]
        if args.command == "project":
            return cloud.get_project_details(args.project_id)
        if args.command == "regions":
            return cloud.get_regions(args.project_id)
        if args.command == "overview":
            return cloud.get_device_overview(args.project_id, enterprise_id=args.enterprise_id)
        if args.command == "alarms":
            return cloud.get_alarms(
                args.enterprise_id,
                device_id=args.device_id,
                unread_only=args.unread,
                start=0 if args.start is None else args.start,
                limit=10 if args.limit is None else args.limit,
            )
        if args.command == "unread-count":
            return cloud.get_unread_count(args.enterprise_id)
        if args.command == "poe-switches":
            return cloud.get_poe_switches(args.project_id, group_id=args.group_id)
        if args.command == "poe-count":
            return cloud.get_poe_switch_count(args.project_id, group_id=args.group_id)
        if args.command == "poe-power-history":
            return cloud.get_poe_power_history(
                args.project_id, args.mode or "day", group_id=args.group_id
            )
        if args.command == "poe-count-history":
            return cloud.get_poe_count_history(
                args.project_id, args.mode or "day", group_id=args.group_id
            )
        switch = cloud.switch(args.project_id, args.device_id)
        if args.command == "details":
            return switch.get_details()
        if args.command == "capabilities":
            return switch.get_capabilities()
        if args.command == "check-update":
            return switch.check_update()
        if args.command == "poe-summary":
            return asdict(switch.get_poe_summary())
        if args.command == "port-history":
            return asdict(switch.get_port_history(args.port, args.mode or "day"))
        if args.command == "vlan-mode":
            return asdict(switch.get_vlan_mode())
        if args.command == "vlans":
            if args.vid is not None:
                return asdict(switch.get_vlan(args.vid))
            return [asdict(v) for v in switch.get_vlans()]
        if args.command == "lags":
            return [asdict(group) for group in switch.get_lags()]
        if args.command == "lag-capacity":
            return asdict(switch.get_lag_capacity())
        if args.command == "dhcp-snooping":
            return asdict(switch.get_dhcp_snooping())
        if args.command == "loop-detection":
            return asdict(switch.get_loop_detection())
        if args.command == "interfaces":
            return [asdict(interface) for interface in switch.get_interfaces()]
        if args.command == "ports":
            options = {"detailed": True} if args.detailed else {}
            if args.port is not None:
                return asdict(switch.get_poe_status(args.port, **options))
            return [asdict(p) for p in switch.get_ports(**options)]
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
    output = json.dumps(result, ensure_ascii=sys.stdout.encoding != "utf-8", allow_nan=False)
    print(output.encode("utf-8", errors="backslashreplace").decode("utf-8"))
    return 0

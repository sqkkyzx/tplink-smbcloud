"""One JSON object per invocation, with diagnostics isolated on stderr."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from importlib.metadata import PackageNotFoundError, version
from typing import Any, NoReturn, Protocol

from ._validation import require_id, validate_min_power_w
from .changes import plan_change
from .client import SMBCloud, Switch, plan_repower
from .discovery import Device
from .errors import AuthenticationError, SMBCloudError, WriteOutcomeUnknown
from .ports import Port
from .telemetry import HISTORY_MODES, summarize_poe

_CONFIG = {
    "vlan-mode": "Read the active VLAN mode",
    "lags": "Read link aggregation groups",
    "lag-capacity": "Read the maximum number of aggregation groups",
    "dhcp-snooping": "Read DHCP snooping and trust settings",
    "loop-detection": "Read the loop detection setting",
    "interfaces": "Read the management interface",
    "vlans": "Read stored 802.1Q VLANs or select one",
}
_DASHBOARD = {
    "poe-switches": "List PoE switches and cloud power readings",
    "poe-count": "Read online/offline PoE switch counts",
    "poe-power-history": "Read project or group PoE power in watts",
    "poe-count-history": "Read normal and high-power switch counts",
}
_CHANGES = {
    "set-poe": "Turn PoE power on or off for one port",
    "set-port-enabled": "Enable or disable one physical port",
    "set-rate-limit": "Set the ingress or egress rate limit, or both, in Mb/s",
    "clear-rate-limit": "Remove both rate limits from one port",
    "set-port-comment": "Set or clear one port's comment",
    "rename-device": "Rename the selected device",
}


class UsageError(ValueError):
    """Invalid CLI syntax."""


class _Commands(Protocol):
    def add_parser(self, name: str, /, *, help: str) -> argparse.ArgumentParser: ...


class _Parser(argparse.ArgumentParser):
    def __init__(self, **kwargs: Any) -> None:
        # argparse doesn't propagate allow_abbrev to child parsers.
        super().__init__(allow_abbrev=False, **kwargs)

    def error(self, message: str) -> NoReturn:
        # Unknown arguments can include credentials. Never echo their values.
        if not (
            message.startswith("the following arguments are required")
            or message.endswith(
                (
                    ": expected one argument",
                    ": Expected a port number from 1 to 65535",
                    ": Invalid power threshold",
                )
            )
        ):
            message = "Invalid command or arguments. See --help for supported options."
        raise UsageError(message)


class _Once(argparse.Action):
    """Reject ambiguous targets instead of silently taking the last one."""

    def __call__(
        self,
        _parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        if getattr(namespace, self.dest) is not None:
            raise UsageError(f"Specify {option_string} only once")
        setattr(namespace, self.dest, True if self.nargs == 0 else values)


def _port(value: str) -> int:
    if value.isascii() and value.isdecimal():
        try:
            number = int(value)
        except ValueError:
            pass
        else:
            if 1 <= number <= 65535:
                return number
    raise argparse.ArgumentTypeError("Expected a port number from 1 to 65535")


def _power_w(value: str) -> float:
    try:
        watts = validate_min_power_w(float(value))
        # Reject decimal input that would silently lower or round the threshold.
        if Decimal(value) != Decimal(str(watts)):
            raise ValueError
    except (ValueError, InvalidOperation):
        raise argparse.ArgumentTypeError("Invalid power threshold") from None
    return watts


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
    _add_basics(commands)
    _add_poe(commands)
    _add_project_reads(commands)
    _add_switch_reads(commands)
    _add_dashboard(commands)
    _add_changes(commands)
    return parser


def _add_basics(commands: _Commands) -> None:
    commands.add_parser("demo", help="Show sample port data and a repower preview offline")
    commands.add_parser("enterprises", help="List accessible enterprises")
    projects = commands.add_parser("projects", help="List projects")
    devices = commands.add_parser("devices", help="List devices in a project")
    status = commands.add_parser("status", help="Check one device's cloud status")
    ports = commands.add_parser("ports", help="Read switch ports or one port's PoE state")
    for command in (projects, devices):
        command.add_argument("--enterprise-id", action=_Once, metavar="ID")
    for command in (devices, ports):
        command.add_argument("--project-id", action=_Once, metavar="ID", required=True)
    for command in (status, ports):
        command.add_argument("--device-id", action=_Once, metavar="ID", required=True)
    ports.add_argument("--port", action=_Once, type=_port, metavar="N")
    ports.add_argument("--detailed", action="store_true", help="Join panel, speeds and comments")


def _add_poe(commands: _Commands) -> None:
    repower = _project_command(
        commands, "repower", "Preview a PoE power cycle offline or execute it", switch=True
    )
    recover = _project_command(
        commands, "recover-poe", "Recover PoE on one port based on its current state", switch=True
    )
    recover.description = (
        "Enable disabled PoE or cycle enabled PoE at or above the power threshold. "
        "A skipped port exits 0 with action=skipped and a reason of unsupported, "
        "unknown, missing_power or below_threshold. Check data.action before reporting a change."
    )
    repower.add_argument(
        "--port",
        action="append",
        type=_port,
        metavar="N",
        required=True,
        help="Repeat for each port",
    )
    recover.add_argument("--port", action=_Once, type=_port, metavar="N", required=True)
    for command, default in ((repower, "0.0 W"), (recover, "1.0 W")):
        command.add_argument(
            "--min-power-w",
            action=_Once,
            type=_power_w,
            metavar="W",
            help=f"Minimum measured power for a power cycle in watts (default: {default})",
        )
        command.add_argument(
            "--execute",
            action=_Once,
            nargs=0,
            help="Apply the operation. PoE power may be interrupted. Default: offline preview only.",
        )


def _project_command(
    commands: _Commands, name: str, description: str, *, switch: bool = False
) -> argparse.ArgumentParser:
    command = commands.add_parser(name, help=description)
    command.add_argument("--project-id", required=True, action=_Once, metavar="ID")
    if switch:
        command.add_argument("--device-id", required=True, action=_Once, metavar="ID")
    return command


def _add_project_reads(commands: _Commands) -> None:
    _project_command(commands, "project", "Read a project's details and counts")
    _project_command(commands, "regions", "List root regions and device counts")
    overview = _project_command(commands, "overview", "Read project device counts by type")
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


def _add_switch_reads(commands: _Commands) -> None:
    for name, description in (
        ("details", "Read device details and management features"),
        ("capabilities", "Read switch module capabilities"),
        ("check-update", "Check firmware availability without installing"),
        ("poe-summary", "Summarize measured PoE output and missing readings"),
        *_CONFIG.items(),
    ):
        command = _project_command(commands, name, description, switch=True)
        if name == "vlans":
            command.add_argument("--vid", action=_Once, type=int)
    history = _project_command(
        commands, "port-history", "Read one port's historical speeds in KB/s", switch=True
    )
    history.add_argument("--port", action=_Once, type=_port, required=True, metavar="N")
    history.add_argument("--mode", action=_Once, choices=HISTORY_MODES)


def _add_dashboard(commands: _Commands) -> None:
    for name, description in _DASHBOARD.items():
        stats = _project_command(commands, name, description)
        stats.add_argument("--group-id", action=_Once, metavar="ID")
        if name.endswith("-history"):
            stats.add_argument("--mode", action=_Once, choices=HISTORY_MODES)


def _add_changes(commands: _Commands) -> None:
    for name, description in _CHANGES.items():
        change = _project_command(commands, name, description, switch=True)
        change.description = description
        if name != "rename-device":
            change.add_argument("--port", action=_Once, type=_port, required=True, metavar="N")
        if name in ("set-poe", "set-port-enabled"):
            change.add_argument("--state", action=_Once, choices=("on", "off"), required=True)
        elif name == "set-rate-limit":
            change.add_argument("--ingress-mbps", action=_Once, metavar="X")
            change.add_argument("--egress-mbps", action=_Once, metavar="X")
            change.epilog = (
                "Specify at least one direction in Mb/s with up to three decimal places. "
                "Use 0 to remove the limit for that direction."
            )
        elif name == "set-port-comment":
            comment = change.add_mutually_exclusive_group(required=True)
            comment.add_argument("--comment", action=_Once, metavar="TEXT")
            comment.add_argument("--clear", action=_Once, nargs=0, help="Remove the comment")
        elif name == "rename-device":
            change.add_argument("--name", action=_Once, required=True, metavar="TEXT")
        change.add_argument(
            "--execute",
            action=_Once,
            nargs=0,
            help="Apply the change to the device. Default: offline preview only.",
        )


def _device(device: Device) -> dict[str, Any]:
    return {**asdict(device), "online": device.online}


def _preview(project_id: str, device_id: str, ports: list[int]) -> dict[str, Any]:
    return {**asdict(plan_repower(project_id, device_id, ports)), "execute": False}


def _repower(args: argparse.Namespace) -> dict[str, Any]:
    options = {}
    if args.min_power_w is not None:
        options["min_power_w"] = args.min_power_w
    if not args.execute:
        return {**_preview(args.project_id, args.device_id, args.port), **options}
    with SMBCloud.from_env() as cloud:
        switch = cloud.switch(args.project_id, args.device_id)
        return {**asdict(switch.repower(args.port, **options)), "execute": True}


def _recover_poe(args: argparse.Namespace) -> dict[str, Any]:
    minimum = 1.0 if args.min_power_w is None else args.min_power_w
    if not args.execute:
        return {
            "project_id": args.project_id,
            "device_id": args.device_id,
            "port_id": args.port,
            "min_power_w": minimum,
            "execute": False,
        }
    with SMBCloud.from_env() as cloud:
        switch = cloud.switch(args.project_id, args.device_id)
        return {**asdict(switch.recover_poe(args.port, min_power_w=minimum)), "execute": True}


def _change(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "set-rate-limit" and args.ingress_mbps is None and args.egress_mbps is None:
        raise UsageError("Specify --ingress-mbps or --egress-mbps, or both")
    if args.command == "set-port-comment" and not args.clear and not args.comment.strip():
        raise UsageError("Use --clear to remove the comment")
    state = getattr(args, "state", None)
    plan = plan_change(
        args.project_id,
        args.device_id,
        args.command,
        port_id=getattr(args, "port", None),
        enabled=None if state is None else state == "on",
        ingress_mbps=getattr(args, "ingress_mbps", None),
        egress_mbps=getattr(args, "egress_mbps", None),
        comment="" if getattr(args, "clear", False) else getattr(args, "comment", None),
        name=getattr(args, "name", None),
    )
    if not args.execute:
        return {**plan.to_dict(), "execute": False}
    with SMBCloud.from_env() as cloud:
        result = cloud.switch(plan.project_id, plan.device_id).apply(plan)
        return {**asdict(result), "execute": True}


def _demo() -> dict[str, Any]:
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


def _inventory(cloud: SMBCloud, args: argparse.Namespace) -> object:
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
    raise UsageError("Unsupported command")


def _alarms(cloud: SMBCloud, args: argparse.Namespace) -> object:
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
    raise UsageError("Unsupported command")


def _dashboard(cloud: SMBCloud, args: argparse.Namespace) -> object:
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
    raise UsageError("Unsupported command")


def _configuration(switch: Switch, args: argparse.Namespace) -> object:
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
    raise UsageError("Unsupported command")


def _switch_read(switch: Switch, args: argparse.Namespace) -> object:
    if args.command in _CONFIG:
        return _configuration(switch, args)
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
    if args.command == "ports":
        options = {"detailed": True} if args.detailed else {}
        if args.port is not None:
            return asdict(switch.get_poe_status(args.port, **options))
        return [asdict(p) for p in switch.get_ports(**options)]
    raise UsageError("Unsupported command")


def _run(args: argparse.Namespace) -> object:
    if args.command == "demo":
        return _demo()
    for field in ("enterprise_id", "project_id", "device_id", "group_id"):
        value = getattr(args, field, None)
        if value is not None:
            require_id(value, field)
    if args.command == "repower":
        return _repower(args)
    if args.command == "recover-poe":
        return _recover_poe(args)
    if args.command in _CHANGES:
        return _change(args)

    with SMBCloud.from_env() as cloud:
        if args.command in ("alarms", "unread-count"):
            return _alarms(cloud, args)
        if args.command in _DASHBOARD:
            return _dashboard(cloud, args)
        if args.command in (
            "enterprises",
            "projects",
            "devices",
            "status",
            "find",
            "project",
            "regions",
            "overview",
        ):
            return _inventory(cloud, args)
        switch = cloud.switch(args.project_id, args.device_id)
        return _switch_read(switch, args)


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

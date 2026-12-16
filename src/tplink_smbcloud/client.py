"""Synchronous public SDK for TP-Link 商云."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from types import TracebackType
from typing import Any
from urllib.parse import quote, unquote

import httpx

from . import _apply, alarms, discovery, inventory, poe, switch_config, telemetry
from ._session import WebSession
from ._validation import parse_json, require_id, validate_min_power_w
from .changes import ChangePlan, ChangeResult, PoeRecoveryResult, plan_change
from .discovery import Device, Enterprise, Project
from .errors import DeviceError, ProtocolError, WriteOutcomeUnknown
from .ports import Port, normalize_ports, parse_port_table

_PASSTHROUGH = "/tums/devConfig/v1/passthrough"
_TIMED = _PASSTHROUGH + "WithTimeout"


@dataclass(frozen=True)
class RepowerPlan:
    project_id: str
    device_id: str
    ports: tuple[int, ...]


@dataclass(frozen=True)
class RepowerResult(RepowerPlan):
    """Acceptance by the cloud and switch, not proof of downstream recovery."""

    accepted: bool


def plan_repower(project_id: str, device_id: str, ports: int | Iterable[int]) -> RepowerPlan:
    """Validate a selection locally without credentials or network calls."""
    return RepowerPlan(
        require_id(project_id, "project_id"),
        require_id(device_id, "device_id"),
        normalize_ports(ports),
    )


def _strings(obj: Any, transform: Callable[[str], str]) -> Any:
    if isinstance(obj, str):
        return transform(obj)
    if isinstance(obj, list):
        return [_strings(item, transform) for item in obj]
    if isinstance(obj, dict):
        return {k: _strings(v, transform) for k, v in obj.items()}
    return obj


def _check_port_echo(reply: dict[str, Any], ports: tuple[int, ...]) -> None:
    """Check any selection echoed in a targeted read or write receipt."""
    if "portId" in reply and (len(ports) != 1 or str(reply["portId"]) != str(ports[0])):
        raise ProtocolError("Switch response for a different port")
    if "portIdList" in reply:
        echoed = reply["portIdList"]
        if not isinstance(echoed, list) or sorted(map(str, echoed)) != sorted(map(str, ports)):
            raise ProtocolError("Switch response for a different port selection")


def _decode_device(device: Any) -> dict[str, Any]:
    try:
        if isinstance(device, str):
            device = parse_json(device)
        device = _strings(device, unquote)
    except (ValueError, RecursionError):
        raise ProtocolError("Invalid switch response") from None
    if not isinstance(device, dict) or type(device.get("error_code")) is not int:
        raise ProtocolError("Missing or invalid switch error code")
    return device


def _device_result(
    result: object, project_id: str, device_id: str, ports: tuple[int, ...] = ()
) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise ProtocolError("Missing switch response")
    device = _decode_device(result.get("responseData"))
    for layer in (result, device):
        inventory.validate_target(layer, project_id, device_id)
        if ports:
            _check_port_echo(layer, ports)
    for field in ("code", "error_code"):
        if field in result and (type(result[field]) is not int or result[field] != 0):
            raise ProtocolError("Conflicting passthrough error codes")
    code = device["error_code"]
    if "code" in device and (type(device["code"]) is not int or device["code"] != code):
        raise ProtocolError("Conflicting switch error codes")
    if code:
        message = {
            -57603: "Cannot configure an aggregation member",
            -57623: "Aggregation members must use the same administrative state",
            -57631: "Rate limit conflict",
            -57634: "Ingress rate outside the allowed range",
            -57635: "Egress rate outside the allowed range",
            -57629: "PoE is disabled",
            -93699: "PoE is disabled",
            -57630: "PoE power cycle failed",
        }.get(code, "Switch rejected the request")
        raise DeviceError(message, code=code)
    if any(layer.get("success", True) is not True for layer in (result, device)):
        raise ProtocolError("Contradictory switch success flag")
    return device


@dataclass(frozen=True)
class Switch:
    """A switch bound to one client and one target. No I/O until a method is called."""

    _session: WebSession
    project_id: str
    device_id: str

    def __post_init__(self) -> None:
        require_id(self.project_id, "project_id")
        require_id(self.device_id, "device_id")

    def _read(
        self, param: dict[str, Any], *, timed: bool = True, expected_ports: tuple[int, ...] = ()
    ) -> dict[str, Any]:
        if param.get("method") != "get":
            raise ValueError("Expected a read-only switch request")
        body = self._body(param, timed=timed)
        result = self._session.read(_TIMED if timed else _PASSTHROUGH, body)
        return _device_result(result, self.project_id, self.device_id, expected_ports)

    def _set_port(self, port_id: int, fields: dict[str, str]) -> None:
        """Only the supported fields on one physical port may be sent."""
        normalize_ports([port_id])
        if not fields or not (
            fields.keys() in ({"enable"}, {"poe_state"})
            or fields.keys() <= {"ingress_bandwidth", "egress_bandwidth"}
        ):
            raise ValueError("Unsupported port configuration")
        self._write_ports(
            (port_id,),
            {
                "method": "set",
                "port": {"table": "pl", "filter": [{"id": str(port_id)}], "para": fields},
            },
        )

    def _body(self, param: dict[str, Any], *, timed: bool) -> dict[str, Any]:
        # The web console applies encodeURIComponent to values, not keys.
        body: dict[str, Any] = {
            "projectId": self.project_id,
            "devId": self.device_id,
            "param": param,
        }
        if timed:
            body["timeout"] = 10_000
        encoded: dict[str, Any] = _strings(body, lambda value: quote(value, safe="-_.!~*'()"))
        return encoded

    def _write_ports(self, ports: tuple[int, ...], param: dict[str, Any]) -> None:
        result = self._session.write(_TIMED, self._body(param, timed=True))
        try:
            _device_result(result, self.project_id, self.device_id, ports)
        except ProtocolError:
            raise WriteOutcomeUnknown(
                "Missing switch acknowledgement. Check the device before any further action"
            ) from None

    def _port_page(
        self, start: int, end: int, *, expected_ports: tuple[int, ...] = ()
    ) -> tuple[int, list[Port]]:
        data = self._read(
            {"method": "get", "port": {"table": "pl", "para": {"start": start, "end": end}}},
            expected_ports=expected_ports,
        )
        return parse_port_table(data)

    def _single_port(self, port_id: int) -> tuple[int, Port]:
        """Read a zero-based window and identify the port by its physical ID."""
        normalize_ports([port_id])
        total, page = self._port_page(port_id - 1, port_id, expected_ports=(port_id,))
        if port_id > total:
            raise DeviceError(f"Port {port_id} is outside the reported switch port range")
        for port in page:
            if port.port_id == port_id:
                return total, port
        raise ProtocolError("Missing requested port in the switch response")

    def get_ports(
        self,
        *,
        detailed: bool = False,
        overview: bool = False,
        traffic: bool = False,
        comments: bool = False,
    ) -> list[Port]:
        """Read all ports. Opt into individual supplemental sources or all with detailed=True."""
        total: int | None = None
        ports: dict[int, Port] = {}
        while total is None or len(ports) < total:
            start = len(ports)
            end = start + 10 if total is None else min(start + 10, total)
            count, page = self._port_page(start, end)
            if total is not None and total != count:
                raise ProtocolError("Port count changed during pagination")
            total = count
            if (not page and start < total) or start + len(page) > total:
                raise ProtocolError("Incomplete or inconsistent switch port table")
            for port in page:
                if port.port_id in ports:
                    raise ProtocolError("Repeated switch port across pages")
                ports[port.port_id] = port
        ordered = [ports[i] for i in sorted(ports)]
        if not ordered or not (detailed or overview or traffic or comments):
            return ordered
        panel = (
            self._read({"method": "get", "port": {"table": "pv"}}) if detailed or overview else None
        )
        rates = (
            self._read(
                {
                    "method": "get",
                    "port": {"table": "ps", "para": {"start": 0, "end": len(ordered)}},
                }
            )
            if detailed or traffic
            else None
        )
        metadata = None
        if detailed or comments:
            metadata = self._session.read(
                "/tums/devConfig/v2/getPortInfoList",
                {
                    "projectId": self.project_id,
                    "deviceIndex": self.device_id,
                    "portIdList": [str(port.port_id) for port in ordered],
                },
            )
            if isinstance(metadata, dict):
                inventory.validate_target(metadata, self.project_id, self.device_id)
                metadata = metadata.get("list")
            if metadata is None:
                raise ProtocolError("Missing port information list")
        return telemetry.enrich_ports(ordered, overview=panel, traffic=rates, comments=metadata)

    def get_poe_status(self, port_id: int, *, detailed: bool = False) -> Port:
        """Read a single port. Detailed mode joins the full telemetry tables."""
        if not detailed:
            return self._single_port(port_id)[1]
        normalize_ports([port_id])
        for port in self.get_ports(detailed=True):
            if port.port_id == port_id:
                return port
        raise DeviceError(f"Port {port_id} is missing from this switch")

    def get_poe_summary(self) -> telemetry.PoeSummary:
        """Sum measured port power. The switch's own consumption is excluded."""
        return telemetry.summarize_poe(self.get_ports())

    def get_port_history(self, port_id: int, mode: str = "day") -> telemetry.PortHistory:
        """Fetch a single port's speed curve without querying the current port table."""
        normalize_ports([port_id])
        if mode not in telemetry.HISTORY_MODES:
            raise ValueError("mode must be hour, halfday, day or week")
        result = self._session.read(
            "/tums/stats/v1/getDeviceInterfaceSpeedSequence",
            {
                "projectId": self.project_id,
                "devId": self.device_id,
                "mode": mode,
                "ifName": str(port_id),
            },
        )
        if isinstance(result, dict):
            inventory.validate_target(result, self.project_id, self.device_id)
        return telemetry.parse_history(result, port_id, mode)

    def get_vlan_mode(self) -> switch_config.VLANMode:
        return switch_config.get_vlan_mode(self._read)

    def get_vlans(self) -> list[switch_config.VLAN]:
        return switch_config.get_vlans(self._read)

    def get_vlan(self, vid: int) -> switch_config.VLAN:
        if type(vid) is not int or not 1 <= vid <= 4094:
            raise ValueError("VLAN ID must be an integer between 1 and 4094")
        for vlan in self.get_vlans():
            if vlan.vid == vid:
                return vlan
        raise DeviceError(f"VLAN {vid} is missing from this switch")

    def get_lags(self) -> list[switch_config.LAG]:
        return switch_config.get_lags(self._read)

    def get_lag_capacity(self) -> switch_config.LAGCapacity:
        return switch_config.get_lag_capacity(self._read)

    def get_dhcp_snooping(self) -> switch_config.DHCPSnooping:
        return switch_config.get_dhcp_snooping(self._read)

    def get_loop_detection(self) -> switch_config.LoopDetection:
        return switch_config.get_loop_detection(self._read)

    def get_interfaces(self) -> list[switch_config.NetworkInterface]:
        return switch_config.get_interfaces(self._read)

    def get_details(self) -> dict[str, Any]:
        return inventory.get_device_details(self._session.read, self.project_id, self.device_id)

    def get_capabilities(self) -> dict[str, Any]:
        return inventory.get_capabilities(self._session.read, self.project_id, self.device_id)

    def check_update(self) -> dict[str, Any]:
        return inventory.check_update(self._session.read, self.project_id, self.device_id)

    def apply(self, plan: ChangePlan) -> ChangeResult:
        """Perform one previously planned change, including fresh checks and readback."""
        return _apply.apply_change(self, plan)

    def set_poe(self, port_id: int, enabled: bool) -> ChangeResult:
        """Change a port's persistent PoE setting. Disabling it interrupts power."""
        return self.apply(
            plan_change(
                self.project_id, self.device_id, "set-poe", port_id=port_id, enabled=enabled
            )
        )

    def set_port_enabled(self, port_id: int, enabled: bool) -> ChangeResult:
        """Enable or disable the physical port administratively."""
        return self.apply(
            plan_change(
                self.project_id,
                self.device_id,
                "set-port-enabled",
                port_id=port_id,
                enabled=enabled,
            )
        )

    def set_rate_limit(
        self,
        port_id: int,
        *,
        ingress_mbps: float | str | None = None,
        egress_mbps: float | str | None = None,
    ) -> ChangeResult:
        """Set one or both directions. Zero clears a limit. None leaves it unchanged."""
        return self.apply(
            plan_change(
                self.project_id,
                self.device_id,
                "set-rate-limit",
                port_id=port_id,
                ingress_mbps=ingress_mbps,
                egress_mbps=egress_mbps,
            )
        )

    def clear_rate_limit(self, port_id: int) -> ChangeResult:
        """Remove both rate limits from one port."""
        return self.apply(
            plan_change(self.project_id, self.device_id, "clear-rate-limit", port_id=port_id)
        )

    def set_port_comment(self, port_id: int, comment: str) -> ChangeResult:
        """Change the cloud comment, retaining the connected device type. Empty clears it."""
        return self.apply(
            plan_change(
                self.project_id,
                self.device_id,
                "set-port-comment",
                port_id=port_id,
                comment=comment,
            )
        )

    def rename(self, name: str) -> ChangeResult:
        """Rename the device in its current project and group."""
        return self.apply(plan_change(self.project_id, self.device_id, "rename-device", name=name))

    def repower(self, ports: int | Iterable[int], *, min_power_w: float = 0.0) -> RepowerResult:
        """Interrupt PoE only if every port has a valid reading at or above the minimum."""
        plan = plan_repower(self.project_id, self.device_id, ports)
        minimum = validate_min_power_w(min_power_w)
        with self._session.serialized():
            _apply.repower(self, plan.ports, minimum)
        return RepowerResult(self.project_id, self.device_id, plan.ports, accepted=True)

    def recover_poe(self, port_id: int, *, min_power_w: float = 1.0) -> PoeRecoveryResult:
        """Enable disabled PoE or cycle a measured load, with at most one write.

        Inspect reason on skipped results, including unsupported and unknown PoE.
        Protocol, preflight and write failures still raise SMBCloudError subclasses.
        """
        minimum = validate_min_power_w(min_power_w)
        with self._session.serialized():
            return _apply.recover_poe(self, port_id, minimum)


class SMBCloud:
    """One in-memory web session. The first cloud operation logs in lazily."""

    def __init__(
        self,
        username: str,
        password: str,
        *,
        account_type: int | None = None,
        timeout: float = 60.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._session = WebSession(
            username, password, account_type=account_type, timeout=timeout, transport=transport
        )

    @classmethod
    def from_env(
        cls, *, timeout: float = 60.0, transport: httpx.BaseTransport | None = None
    ) -> SMBCloud:
        """Read TPLINK_USERNAME, TPLINK_PASSWORD and optionally TPLINK_ACCOUNT_TYPE."""
        kind = os.getenv("TPLINK_ACCOUNT_TYPE", "")
        if kind not in ("", "0", "1"):
            raise ValueError("TPLINK_ACCOUNT_TYPE must be 0 or 1")
        return cls(
            os.getenv("TPLINK_USERNAME", ""),
            os.getenv("TPLINK_PASSWORD", ""),
            account_type=int(kind) if kind else None,
            timeout=timeout,
            transport=transport,
        )

    def __enter__(self) -> SMBCloud:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Discard local cookies and close the connection pool."""
        self._session.close()

    def login(self) -> None:
        """Explicitly establish a fresh session. Normally called automatically."""
        self._session.login()

    def get_enterprises(self) -> list[Enterprise]:
        return discovery.get_enterprises(self._session.read)

    def get_projects(self, enterprise_id: str | None = None) -> list[Project]:
        return discovery.get_projects(self._session.read, enterprise_id)

    def get_devices(self, project_id: str, enterprise_id: str | None = None) -> list[Device]:
        return discovery.get_devices(self._session.read, project_id, enterprise_id)

    def get_all_devices(self, enterprise_id: str | None = None) -> list[Device]:
        """Enumerate projects, then read their complete inventories."""
        return discovery.get_all_devices(self._session.read, enterprise_id)

    def find_devices(
        self,
        *,
        project_id: str | None = None,
        enterprise_id: str | None = None,
        name: str | None = None,
        ip: str | None = None,
        mac: str | None = None,
        device_id: str | None = None,
        online: bool | None = None,
    ) -> list[Device]:
        """Find all matches without guessing a target when names are ambiguous."""
        return discovery.find_devices(
            self._session.read,
            project_id=project_id,
            enterprise_id=enterprise_id,
            name=name,
            ip=ip,
            mac=mac,
            device_id=device_id,
            online=online,
        )

    def get_offline_devices(
        self, project_id: str | None = None, enterprise_id: str | None = None
    ) -> list[Device]:
        """Exclude all unknown and transitional states."""
        return self.find_devices(project_id=project_id, enterprise_id=enterprise_id, online=False)

    def get_device_details(self, project_id: str, device_id: str) -> dict[str, Any]:
        return inventory.get_device_details(self._session.read, project_id, device_id)

    def rename_device(self, project_id: str, device_id: str, name: str) -> ChangeResult:
        """Change a device's name and verify it by reading back the metadata."""
        return self.switch(project_id, device_id).rename(name)

    def get_capabilities(self, project_id: str, device_id: str) -> dict[str, Any]:
        return inventory.get_capabilities(self._session.read, project_id, device_id)

    def check_update(self, project_id: str, device_id: str) -> dict[str, Any]:
        """Check availability without starting a firmware update."""
        return inventory.check_update(self._session.read, project_id, device_id)

    def get_device_overview(
        self, project_id: str, enterprise_id: str | None = None
    ) -> dict[str, Any]:
        return inventory.get_device_overview(self._session.read, project_id, enterprise_id)

    def get_project_details(self, project_id: str) -> dict[str, Any]:
        return inventory.get_project_details(self._session.read, project_id)

    def get_regions(self, project_id: str) -> list[dict[str, Any]]:
        return inventory.get_regions(self._session.read, project_id)

    def get_alarms(
        self,
        enterprise_id: str,
        *,
        device_id: str | None = None,
        unread_only: bool = False,
        start: int = 0,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Return one page and its server-reported total. No read receipts are sent."""
        return alarms.get_alarms(
            self._session.read,
            enterprise_id,
            device_id=device_id,
            unread_only=unread_only,
            start=start,
            limit=limit,
        )

    def get_unread_alarms(
        self,
        enterprise_id: str,
        *,
        device_id: str | None = None,
        start: int = 0,
        limit: int = 10,
    ) -> dict[str, Any]:
        return self.get_alarms(
            enterprise_id, device_id=device_id, unread_only=True, start=start, limit=limit
        )

    def get_unread_count(self, enterprise_id: str) -> int:
        return alarms.get_unread_count(self._session.read, enterprise_id)

    def get_poe_switches(
        self, project_id: str, group_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Read the project's PoE dashboard, optionally scoped to a group."""
        return poe.get_poe_switches(self._session.read, project_id, group_id)

    def get_poe_switch_count(self, project_id: str, group_id: str | None = None) -> dict[str, int]:
        return poe.get_poe_switch_count(self._session.read, project_id, group_id)

    def get_poe_power_history(
        self, project_id: str, mode: str = "day", *, group_id: str | None = None
    ) -> dict[str, Any]:
        return poe.history(self._session.read, project_id, group_id, mode, counts=False)

    def get_poe_count_history(
        self, project_id: str, mode: str = "day", *, group_id: str | None = None
    ) -> dict[str, Any]:
        return poe.history(self._session.read, project_id, group_id, mode, counts=True)

    def device(self, device_id: str) -> Device:
        """Fetch a fresh status snapshot with only the cloud device ID."""
        return discovery.get_device_status(self._session.read, device_id)

    def switch(self, project_id: str, device_id: str) -> Switch:
        """Bind a switch to this session without making a network request."""
        return Switch(self._session, project_id, device_id)

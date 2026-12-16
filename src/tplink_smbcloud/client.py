"""Synchronous public SDK for TP-Link 商云."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from types import TracebackType
from typing import Any
from urllib.parse import quote, unquote

import httpx

from . import discovery
from ._session import WebSession
from ._validation import parse_json, require_id
from .discovery import Device, Enterprise, Project
from .errors import DeviceError, ProtocolError, WriteOutcomeUnknown
from .ports import Port, format_ports, normalize_ports, parse_port_table

_PASSTHROUGH = "/tums/devConfig/v1/passthroughWithTimeout"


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


def _device_result(result: object) -> dict[str, Any]:
    device = result.get("responseData") if isinstance(result, dict) else None
    try:
        if isinstance(device, str):
            device = parse_json(device)
        device = _strings(device, unquote)
    except (ValueError, RecursionError):
        raise ProtocolError("Invalid switch response") from None
    if not isinstance(device, dict) or type(device.get("error_code")) is not int:
        raise ProtocolError("Missing or invalid switch error code")
    code = device["error_code"]
    if code:
        message = {
            -57629: "PoE is disabled",
            -93699: "PoE is disabled",
            -57630: "PoE power cycle failed",
        }.get(code, "Switch rejected the request")
        raise DeviceError(message, code=code)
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

    def _request(self, param: dict[str, Any]) -> dict[str, Any]:
        # The web console applies encodeURIComponent to values, not keys.
        body = {
            "projectId": self.project_id,
            "devId": self.device_id,
            "param": param,
            "timeout": 10_000,
        }
        encoded = _strings(body, lambda value: quote(value, safe="-_.!~*'()"))
        if param["method"] == "get":
            return _device_result(self._session.read(_PASSTHROUGH, encoded))
        result = self._session.write(_PASSTHROUGH, encoded)
        try:
            return _device_result(result)
        except ProtocolError:
            raise WriteOutcomeUnknown(
                "Missing switch acknowledgement. Check the device before any further action"
            ) from None

    def get_ports(self) -> list[Port]:
        """Read the full port table. Reject partial pages and duplicate port IDs."""
        total: int | None = None
        ports: dict[int, Port] = {}
        while total is None or len(ports) < total:
            start = len(ports)
            end = start + 10 if total is None else min(start + 10, total)
            data = self._request(
                {
                    "method": "get",
                    "port": {"table": "pl", "para": {"start": start, "end": end}},
                }
            )
            count, page = parse_port_table(data)
            if total is not None and total != count:
                raise ProtocolError("Port count changed during pagination")
            total = count
            if (not page and start < total) or start + len(page) > total:
                raise ProtocolError("Incomplete or inconsistent switch port table")
            for port in page:
                if port.port_id in ports:
                    raise ProtocolError("Repeated switch port across pages")
                ports[port.port_id] = port
        return [ports[i] for i in sorted(ports)]

    def get_poe_status(self, port_id: int) -> Port:
        """Return one port's current measurements and PoE configuration."""
        normalize_ports([port_id])
        for port in self.get_ports():
            if port.port_id == port_id:
                return port
        raise DeviceError(f"Port {port_id} is missing from this switch")

    def repower(self, ports: int | Iterable[int]) -> RepowerResult:
        """Interrupt PoE on the selected ports. No automatic retry after dispatch."""
        plan = plan_repower(self.project_id, self.device_id, ports)
        current = {p.port_id: p for p in self.get_ports()}
        for port_id in plan.ports:
            if port_id not in current:
                raise DeviceError(f"Port {port_id} is missing from this switch")
            if current[port_id].poe_state != "on":
                raise DeviceError(f"PoE is not confirmed on for port {port_id}")
        self._request(
            {
                "method": "do",
                "port": {"port_poe_reload": {"id": format_ports(plan.ports)}},
            }
        )
        return RepowerResult(self.project_id, self.device_id, plan.ports, accepted=True)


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

    def device(self, device_id: str) -> Device:
        """Fetch a fresh status snapshot with only the cloud device ID."""
        return discovery.get_device_status(self._session.read, device_id)

    def switch(self, project_id: str, device_id: str) -> Switch:
        """Bind a switch to this session without making a network request."""
        return Switch(self._session, project_id, device_id)

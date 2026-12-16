"""Read managed switch settings through the domestic web console's GET commands."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
from typing import Any, Protocol

from .errors import ProtocolError

# Bound work for untrusted decimal input even on Python builds without a digit limit.
_MAX_PORT_MASK = (1 << 4096) - 1
_MAX_DIGITS = 1234  # Decimal digits in a 4096-bit mask.


class _Send(Protocol):
    def __call__(self, param: dict[str, Any], *, timed: bool = True) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class VLANMode:
    mode: str


@dataclass(frozen=True, slots=True)
class VLAN:
    """An 802.1Q VLAN, with physical port numbers starting at one."""

    vid: int
    name: str
    tagged_ports: tuple[int, ...]
    untagged_ports: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class LAG:
    lag_id: int
    ports: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class LAGCapacity:
    max_lag_num: int


@dataclass(frozen=True, slots=True)
class DHCPSnooping:
    """Configured trust lists remain visible when snooping is disabled globally."""

    enabled: bool
    trusted_ports: tuple[int, ...]
    untrusted_ports: tuple[int, ...]
    trusted_lags: tuple[int, ...]
    untrusted_lags: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class LoopDetection:
    enabled: bool


@dataclass(frozen=True, slots=True)
class NetworkInterface:
    """The management interface's IPv4 configuration."""

    state: str
    ip_address: str | None
    subnet_mask: str | None
    default_gateway: str | None
    manager_vlan: int | None


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProtocolError("Missing or malformed switch configuration")
    return value


def _number(value: object, maximum: int, *, minimum: int = 0) -> int:
    if (
        isinstance(value, str)
        and len(value) <= _MAX_DIGITS
        and value.isascii()
        and value.isdecimal()
    ):
        try:
            value = int(value)
        except ValueError:
            pass
    if type(value) is not int or not minimum <= value <= maximum:
        raise ProtocolError("Invalid numeric field in switch configuration")
    return value


def _named(send: _Send, module: str, name: str) -> dict[str, Any]:
    data = send({"method": "get", module: {"name": name}}, timed=module != "network")
    return _object(_object(data.get(module)).get(name))


def _rows(send: _Send, module: str, table: str, max_id: int) -> Iterator[tuple[int, str]]:
    """Advance by populated rows. Empty slots and sparse IDs do not advance the offset."""
    total: int | None = None
    seen: set[int] = set()
    while total is None or len(seen) < total:
        start = len(seen)
        query = {"table": table, "para": {"start": start, "end": start + 10}}
        data = send({"method": "get", module: query}, timed=module == "vlan")
        page = _object(data.get(module))
        count = _number(_object(page.get("count")).get(table), max_id)
        if total is not None and count != total:
            raise ProtocolError("Switch table size changed during pagination")
        total = count
        for row_id, value in _entries(page.get(table), table, max_id):
            if row_id in seen or len(seen) >= total:
                raise ProtocolError("Inconsistent or duplicate switch configuration entry")
            seen.add(row_id)
            yield row_id, value
        if len(seen) == start and start < total:
            raise ProtocolError("Incomplete switch configuration table")


def _entries(rows: object, table: str, max_id: int) -> Iterator[tuple[int, str]]:
    if not isinstance(rows, list):
        raise ProtocolError("Missing switch configuration table")
    for row in rows:
        if not isinstance(row, dict) or not row:
            raise ProtocolError("Malformed switch configuration row")
        for key, value in row.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ProtocolError("Malformed switch configuration entry")
            if value == "":
                continue
            row_id = _number(key.removeprefix(f"{table}_"), max_id, minimum=1)
            if key != f"{table}_{row_id}":
                raise ProtocolError("Inconsistent switch configuration key")
            yield row_id, value


def _mask(value: str) -> tuple[int, ...]:
    # The least significant bit is port 1. Keep the integer exact above 32/53 bits.
    bits = _number(value, _MAX_PORT_MASK)
    return tuple(i for i, bit in enumerate(reversed(f"{bits:b}"), 1) if bit == "1")


def get_vlan_mode(send: _Send) -> VLANMode:
    """Read the active VLAN mode separately from the stored 802.1Q table."""
    mode = _named(send, "vlan", "vlan_mode").get("mode")
    if mode not in ("802.1q_vlan", "port_vlan", "mtu_vlan"):
        raise ProtocolError("Unsupported switch VLAN mode")
    return VLANMode(mode)


def get_vlans(send: _Send) -> list[VLAN]:
    """Read the 802.1Q table, regardless of which VLAN mode is selected."""
    vlans = []
    for vid, row in _rows(send, "vlan", "q", 4094):
        # q_<vid> stores name, VID, untagged mask, tagged mask, in this order.
        fields = row.split(";")
        if len(fields) != 4 or _number(fields[1], 4094, minimum=1) != vid:
            raise ProtocolError("Malformed or mismatched VLAN entry")
        untagged = _mask(fields[2])
        tagged = _mask(fields[3])
        if not set(untagged).isdisjoint(tagged):
            raise ProtocolError("A VLAN port cannot be both tagged and untagged")
        vlans.append(VLAN(vid, fields[0], tagged, untagged))
    return sorted(vlans, key=lambda vlan: vlan.vid)


def get_lags(send: _Send) -> list[LAG]:
    """Read link aggregation groups, including empty slots with a zero member mask."""
    groups = []
    for lag_id, row in _rows(send, "lag", "lag", 65535):
        fields = row.split(";")
        if len(fields) != 2 or _number(fields[0], 65535, minimum=1) != lag_id:
            raise ProtocolError("Malformed or mismatched link aggregation entry")
        groups.append(LAG(lag_id, _mask(fields[1])))
    return sorted(groups, key=lambda group: group.lag_id)


def get_lag_capacity(send: _Send) -> LAGCapacity:
    """Read the switch's maximum number of aggregation groups."""
    ability = _named(send, "lag", "lag_ability")
    return LAGCapacity(_number(ability.get("max_lag_num"), 65535))


def _enabled(send: _Send, name: str) -> bool:
    state = _named(send, "network", name).get("enable")
    if not isinstance(state, str) or state not in ("on", "off"):
        raise ProtocolError("Missing or invalid switch feature state")
    return state == "on"


def _selection(value: object) -> tuple[int, ...]:
    """Expand the console's comma-separated numbers and inclusive ranges."""
    if not isinstance(value, str):
        raise ProtocolError("Invalid DHCP snooping selection")
    if value == "":
        return ()
    selected: set[int] = set()
    for part in value.split(","):
        left, dash, right = part.partition("-")
        start = _number(left.strip(), 65535, minimum=1)
        end = _number(right.strip(), 65535, minimum=start) if dash else start
        for port_id in range(start, end + 1):
            if port_id in selected:
                raise ProtocolError("Repeated DHCP snooping selection")
            selected.add(port_id)
    return tuple(sorted(selected))


def get_dhcp_snooping(send: _Send) -> DHCPSnooping:
    """Read the global setting and the independently configured trust lists."""
    enabled = _enabled(send, "dhcp_snooping_global")
    settings = _named(send, "network", "dhcp_snooping")
    ports = _selection(settings.get("port_enable"))
    untrusted_ports = _selection(settings.get("port_disable"))
    lags = _selection(settings.get("lag_enable", ""))
    untrusted_lags = _selection(settings.get("lag_disable", ""))
    if not set(ports).isdisjoint(untrusted_ports) or not set(lags).isdisjoint(untrusted_lags):
        raise ProtocolError("Conflicting DHCP snooping trust lists")
    return DHCPSnooping(enabled, ports, untrusted_ports, lags, untrusted_lags)


def get_loop_detection(send: _Send) -> LoopDetection:
    """Read the global loop detection setting."""
    return LoopDetection(_enabled(send, "loopback_global"))


def _address(value: object) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        try:
            return str(IPv4Address(value))
        except ValueError:
            pass
    raise ProtocolError("Invalid management interface IPv4 address")


def get_interfaces(send: _Send) -> list[NetworkInterface]:
    """Read the single management interface reported by switch network.if_info."""
    info = _named(send, "network", "if_info")
    state = info.get("state")
    if state not in ("dhcp", "static"):
        raise ProtocolError("Invalid management interface address mode")
    mask = _address(info.get("subnet_mask"))
    if mask:
        try:
            if str(IPv4Network((0, mask)).netmask) != mask:
                raise ValueError
        except ValueError:
            raise ProtocolError("Invalid management interface subnet mask") from None
    vlan = info.get("manager_vlan")
    return [
        NetworkInterface(
            state=state,
            ip_address=_address(info.get("ip_address")),
            subnet_mask=mask,
            default_gateway=_address(info.get("default_gateway")),
            manager_vlan=None if vlan in (None, "") else _number(vlan, 4094, minimum=1),
        )
    ]

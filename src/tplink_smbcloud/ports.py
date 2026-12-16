"""Decode the switch's port list (pl) and format numeric PoE port selections."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from string import hexdigits

from .errors import ProtocolError


@dataclass(frozen=True, slots=True)
class Port:
    """One physical port. None means unavailable, including optional telemetry.

    Zero LAG and bandwidth indicate no aggregation and no rate limit respectively.
    power_limit_w retains the original name for the power alert threshold.
    """

    port_id: int
    enabled: bool
    link: str
    poe_state: str
    power_w: float | None
    power_limit_w: float | None
    speed: str | None
    pvid: int | None = None
    lag_id: int | None = None
    ingress_limit_mbps: float | None = None
    egress_limit_mbps: float | None = None
    max_speed: str | None = None
    duplex: str | None = None
    negotiation: str | None = None
    media: str | None = None
    loop_enabled: bool | None = None
    loop_blocked: bool | None = None
    permanent_poe: bool | None = None
    fast_poe: bool | None = None
    terminal_detection: str | None = None
    power_alert_w: float | None = None
    power_alert_max_w: float | None = None
    comment: str | None = None
    connected_device_type: str | None = None
    is_uplink: bool | None = None
    poe_abnormal: bool | None = None
    up_mbps: float | None = None
    down_mbps: float | None = None
    port_type: str | None = None


_SPEEDS = {1: "10M", 2: "100M", 3: "1000M", 4: "2500M", 5: "5000M", 6: "10G"}
_POE_STATES = ("unsupported", "unknown", "off", "on")
_LINK_STATES = ("down", "down", "up", "blocked")
_NEGOTIATION = {0: "auto"} | {
    code * 2 - 1 + full: speed + ("F" if full else "H")
    for code, speed in _SPEEDS.items()
    for full in (0, 1)
}


def _number(value: object, field: str) -> int:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            return int(value)
        except ValueError:
            pass
    if type(value) is int and value >= 0:
        return value
    raise ProtocolError(f"Invalid numeric {field} in switch port table")


def _watts(value: str) -> float | None:
    if value in ("", "-1"):
        return None
    try:
        return _number(value, "power") / 10
    except OverflowError as exc:
        raise ProtocolError("Invalid power in switch port table") from exc


def _hex_number(value: str) -> int:
    digits = value[2:] if value.startswith(("0x", "0X")) else value
    if not digits or any(c not in hexdigits for c in digits):
        raise ProtocolError("Invalid hexadecimal switch port value")
    return int(digits, 16)


def _mbps(value: str) -> float | None:
    if value in ("", "-1"):
        return None
    try:
        return _hex_number(value) / 1000
    except OverflowError:
        raise ProtocolError("Invalid switch port rate") from None


def _slot_id(key: str) -> int:
    port_id = _number(key.removeprefix("pl_"), "port ID")
    if port_id == 0 or key != f"pl_{port_id}":
        raise ProtocolError("Malformed switch port key")
    return port_id


def _decode_row(port_id: int, row: str) -> Port:
    # Older tables end after the status word. New firmware appends capability fields.
    fields = row.split(";")
    if len(fields) < 8:
        raise ProtocolError("Truncated switch port entry")
    if _number(fields[0], "port ID") != port_id:
        raise ProtocolError("Switch port key and physical port ID do not match")
    status = _number(fields[7], "status")
    if status >= 1 << 19:
        raise ProtocolError("Unsupported switch port status width")
    # The pl word is 19 bits. The pv overview uses a different layout.
    poe_state = _POE_STATES[(status >> 14) & 3]
    supports_poe = poe_state != "unsupported"
    # Validate both required fields even when an unsupported port reports placeholders.
    alert, power = _watts(fields[3]), _watts(fields[4])
    speed = _SPEEDS.get((status >> 8) & 7)
    media = "SFP" if status & 2 else "RJ45"
    permanent = fast = detection = max_alert = None
    # Optional extension words can contain placeholders on other firmware.
    if len(fields) >= 9 and fields[8].isascii() and fields[8].isdecimal():
        features = _number(fields[8], "port features")
        if features < 64:
            detection = {0: "off", 1: "on", 2: "auto"}.get(features >> 4)
            if supports_poe:
                permanent = {2: False, 3: True}.get((features >> 2) & 3)
                fast = {2: False, 3: True}.get(features & 3)
    if len(fields) >= 11:
        if fields[9] not in ("", "-1") and _hex_number(fields[9]) > 2:
            media = "SFP+"
        if supports_poe:
            max_alert = _watts(fields[10])
    return Port(
        port_id=port_id,
        enabled=bool(status & (1 << 18)),
        link=_LINK_STATES[(status >> 16) & 3],
        poe_state=poe_state,
        power_w=power if supports_poe else None,
        power_limit_w=alert if supports_poe else None,
        speed=speed,
        pvid=None if fields[1] in ("", "-1") else _number(fields[1], "PVID"),
        lag_id=None if fields[2] in ("", "-1") else _number(fields[2], "LAG"),
        ingress_limit_mbps=_mbps(fields[5]),
        egress_limit_mbps=_mbps(fields[6]),
        max_speed=_SPEEDS.get((status >> 11) & 7),
        duplex=("full" if status & 128 else "half") if speed else None,
        negotiation=_NEGOTIATION.get((status >> 3) & 15),
        media=media,
        loop_enabled=bool(status & 1),
        loop_blocked=bool(status & (1 << 16)),
        permanent_poe=permanent,
        fast_poe=fast,
        terminal_detection=detection,
        power_alert_w=alert if supports_poe else None,
        power_alert_max_w=max_alert,
        port_type=fields[11] if len(fields) == 12 and fields[11] not in ("", "-1") else None,
    )


def parse_port_table(device: Mapping[str, object]) -> tuple[int, list[Port]]:
    """Return the reported table size and just the populated ports on this page."""
    port = device.get("port")
    if not isinstance(port, dict) or not isinstance(port.get("count"), dict):
        raise ProtocolError("Missing switch port count")
    total = _number(port["count"].get("pl"), "port count")
    rows = port.get("pl")
    if not isinstance(rows, list):
        raise ProtocolError("Expected a switch port list")

    seen: set[int] = set()
    found: dict[int, Port] = {}
    for row in rows:
        if not isinstance(row, dict) or not row:
            raise ProtocolError("Malformed switch port entry")
        for key, value in row.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ProtocolError("Malformed switch port data")
            port_id = _slot_id(key)
            if port_id in seen:
                raise ProtocolError("Duplicate port ID on one page")
            seen.add(port_id)
            if value == "":
                # The controller can return a slot for every port on each page.
                continue
            found[port_id] = _decode_row(port_id, value)
    if len(found) > total:
        raise ProtocolError("Switch returned more ports than its reported count")
    return total, [found[key] for key in sorted(found)]


def normalize_ports(ports: int | Iterable[int]) -> tuple[int, ...]:
    """Validate physical port numbers, sort them, and remove duplicates."""
    if isinstance(ports, int):
        ports = (ports,)
    elif isinstance(ports, (str, bytes, bytearray, memoryview, Mapping)) or not isinstance(
        ports, Iterable
    ):
        raise ValueError("Expected a port number or an iterable of port numbers")
    selected: set[int] = set()
    for port_id in ports:
        if type(port_id) is not int or not 1 <= port_id <= 65535:
            raise ValueError("Each port number must be an integer from 1 to 65535")
        selected.add(port_id)
    if not selected:
        raise ValueError("Select at least one port")
    return tuple(sorted(selected))


def format_ports(ports: int | Iterable[int]) -> str:
    """Compress consecutive IDs into the unescaped selection used by port_poe_reload."""
    ids = normalize_ports(ports)
    ranges: list[str] = []
    start = last = ids[0]
    for current in ids[1:]:
        if current != last + 1:
            ranges.append(str(start) if start == last else f"{start}-{last}")
            start = current
        last = current
    ranges.append(str(start) if start == last else f"{start}-{last}")
    return ",".join(ranges)

"""Decode the switch's port list (pl) and format numeric PoE port selections."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .errors import ProtocolError


@dataclass(frozen=True, slots=True)
class Port:
    """One physical switch port. A missing measurement differs from zero watts."""

    port_id: int
    enabled: bool
    link: str
    poe_state: str
    power_w: float | None
    power_limit_w: float | None
    speed: str | None


_SPEEDS = {1: "10M", 2: "100M", 3: "1000M", 4: "2500M", 5: "5000M", 6: "10G"}
_POE_STATES = ("unsupported", "unknown", "off", "on")
_LINK_STATES = ("down", "down", "up", "blocked")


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


def _decode_row(key: str, row: str) -> Port:
    # Older tables end after the status word. New firmware appends capability fields.
    fields = row.split(";")
    if len(fields) < 8:
        raise ProtocolError("Truncated switch port entry")
    port_id = _number(fields[0], "port ID")
    if port_id == 0 or key != f"pl_{port_id}":
        raise ProtocolError("Switch port key and physical port ID do not match")
    status = _number(fields[7], "status")
    if status >= 1 << 19:
        raise ProtocolError("Unsupported switch port status width")
    # The pl word is 19 bits. The pv overview uses a different layout.
    poe_state = _POE_STATES[(status >> 14) & 3]
    supports_poe = poe_state != "unsupported"
    return Port(
        port_id=port_id,
        enabled=bool(status & (1 << 18)),
        link=_LINK_STATES[(status >> 16) & 3],
        poe_state=poe_state,
        power_w=_watts(fields[4]) if supports_poe else None,
        power_limit_w=_watts(fields[3]) if supports_poe else None,
        speed=_SPEEDS.get((status >> 8) & 7),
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

    found: dict[int, Port] = {}
    for row in rows:
        if not isinstance(row, dict) or not row:
            raise ProtocolError("Malformed switch port entry")
        for key, value in row.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ProtocolError("Malformed switch port data")
            if value == "":
                # The controller can return a slot for every port on each page.
                continue
            parsed = _decode_row(key, value)
            if parsed.port_id in found:
                raise ProtocolError("Duplicate port ID on one page")
            found[parsed.port_id] = parsed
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
        if type(port_id) is not int or port_id <= 0:
            raise ValueError("Each port number must be a positive integer")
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
